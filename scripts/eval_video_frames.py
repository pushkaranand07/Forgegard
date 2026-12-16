"""
Benchmark the video model on a set of pre-extracted frames per video (Celeb-DF v2).

    python scripts/eval_video_frames.py --data eval/data/celebdf-test

The data directory holds one folder of frames per video plus labels.csv
(video,label,n_frames; 1 = fake), as written by scripts/fetch_celebdf_test.py.
Each video's frames run through exactly what the service runs on decoded frames
(core.pipeline.video_processor.detect_video_frames, after the same long-side cap
as video decoding). The only difference from an uploaded video is which frames are
used: DeepfakeBench's 32 evenly spaced frames instead of the service's own 32.

Every per-face score is saved, so the result file can be re-scored with
`scripts/eval_video.py --rescore`. Interrupted runs resume (finished videos are
kept in the output file).

Pass criterion, fixed before the first run: the aggregated score's AUC 95%
interval lies above 0.5, AND under the consensus rule at most 10% of real videos
are called FAKE (wrongly accusing a real person is the costliest error).
"""

from __future__ import annotations

import argparse
import csv
import datetime as dt
import hashlib
import json
import os
import sys
import time
from pathlib import Path

import numpy as np
from PIL import Image

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")

from scripts.eval_video import score_rules  # noqa: E402

MAX_FALSE_FAKE_RATE = 0.10


def verdict(results: dict, n_real: int) -> dict:
    lo = (results.get("auc_95ci") or [0.0])[0]
    false_fake = results["consensus_rule"]["real_clips_called_fake"] / n_real if n_real else 1.0
    return {
        "rule": "AUC 95% CI lower bound > 0.5 AND consensus-rule real-called-fake rate <= 10%",
        "auc_lower_bound": lo,
        "real_called_fake_rate": false_fake,
        "passes": bool(lo > 0.5 and false_fake <= MAX_FALSE_FAKE_RATE),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.strip().splitlines()[0])
    parser.add_argument("--data", type=Path, required=True)
    parser.add_argument("--weights", type=Path, default=ROOT / "weights" / "deepfake_detector_b7.pth")
    parser.add_argument("--out", type=Path, default=ROOT / "eval" / "results")
    args = parser.parse_args()

    import django

    django.setup()
    from core.pipeline import video_processor as vp

    with (args.data / "labels.csv").open(encoding="utf-8") as f:
        rows = list(csv.DictReader(f))
    out_file = args.out / f"{args.weights.stem}-{args.data.name}.json"
    done: dict[str, dict] = {}
    if out_file.exists():
        done = {c["file"]: c for c in json.loads(out_file.read_text(encoding="utf-8"))["clips"]}

    weights_sha = hashlib.sha256(args.weights.read_bytes()).hexdigest()
    args.out.mkdir(parents=True, exist_ok=True)

    def save(clips):
        n_fake = sum(c["label"] for c in clips)
        results = {"dataset": args.data.name, "n_clips": len(clips), "n_fake": n_fake,
                   "weights": args.weights.name, "weights_sha256": weights_sha,
                   "date": dt.date.today().isoformat(),
                   "frames": "DeepfakeBench 32 evenly spaced frames per video (lossless PNG)",
                   "clips": clips}
        if len({c["label"] for c in clips if c["faces"]}) == 2:
            results.update(score_rules(clips))
            results["pass_criterion"] = verdict(results, len(clips) - n_fake)
        out_file.write_text(json.dumps(results, indent=2) + "\n", encoding="utf-8")
        return results

    clips = list(done.values())
    t0 = time.time()
    for i, row in enumerate(rows):
        if row["video"] in done:
            continue
        folder = args.data / row["video"]
        frames = [vp._fit_long_side(np.asarray(Image.open(p).convert("RGB")), vp.MAX_FRAME_SIDE)
                  for p in sorted(folder.glob("*.png"))]
        r = vp.detect_video_frames(frames, str(args.weights), device="cpu")
        clips.append({"file": row["video"], "label": int(row["label"]), "service_label": r.label,
                      "faces": len(r.frame_predictions),
                      "face_scores": [round(float(x), 5) for x in r.frame_predictions], "notes": list(r.notes)})
        if len(clips) % 10 == 0:
            save(clips)
            rate = (time.time() - t0) / max(1, len(clips) - len(done))
            print(f"{len(clips)}/{len(rows)} videos, {rate:.1f} s/video, "
                  f"~{rate * (len(rows) - len(clips)) / 60:.0f} min left", flush=True)

    results = save(clips)
    print(f"\n## {results['weights']} on {results['dataset']} ({results['n_clips']} videos, {results['n_fake']} fake)\n")
    for name, key in (("Consensus (current)", "consensus_rule"), ("Score >= 0.5 (old)", "old_threshold_rule")):
        r = results[key]
        acc = f"{r['accuracy_when_decided']:.3f}" if r["accuracy_when_decided"] is not None else "n/a"
        print(f"{name}: decided {r['decided']}, unsure {r['unsure']}, no face {r['no_face']}, "
              f"accuracy when decided {acc}, real called fake {r['real_clips_called_fake']}, "
              f"fake called real {r['fake_clips_called_real']}")
    lo, hi = results["auc_95ci"]
    print(f"AUC of the aggregated score: {results['auc_aggregated_score']:.3f} ({lo:.3f}-{hi:.3f})")
    print(f"Pass criterion: {results['pass_criterion']}")
    print(f"Written to {out_file.relative_to(ROOT)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
