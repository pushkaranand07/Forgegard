"""
Build the Columbia uncompressed image-splicing set for evaluation.

    python scripts/prepare_columbia.py --src eval/data/casia2-src --out eval/data/columbia

Source: the Columbia-{auth,manip}-0000.tar shards of the Hugging Face dataset
ductai199x/image-manipulation-dataset-compilation (check them against their LFS
SHA-256 first; nothing here downloads). Images are the original uncompressed
TIFFs re-saved losslessly as PNG: 183 authentic and 180 spliced, the same files
TruFor lists as its Columbia test set (so it is held out for TruFor, which was
not trained on it).

Writes <out>/images/*.png and <out>/labels.csv (file,label; 1 = spliced).
"""

from __future__ import annotations

import argparse
import csv
import sys
import tarfile
from pathlib import Path

EXPECTED = {0: 183, 1: 180}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.strip().splitlines()[0])
    parser.add_argument("--src", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()

    images = args.out / "images"
    images.mkdir(parents=True, exist_ok=True)
    rows = []
    for label, shard in ((0, "Columbia-auth-0000.tar"), (1, "Columbia-manip-0000.tar")):
        with tarfile.open(args.src / shard) as tar:
            for member in tar:
                name = Path(member.name).name  # basename only: never trust archive paths
                if not member.isfile() or not name.endswith(".tif.png") or name.endswith(".mask.png"):
                    continue
                data = tar.extractfile(member)
                assert data is not None
                (images / name).write_bytes(data.read())
                rows.append((f"images/{name}", label))

    counts = {lab: sum(1 for _, x in rows if x == lab) for lab in (0, 1)}
    if counts != EXPECTED:
        print(f"Unexpected counts {counts}, expected {EXPECTED}", file=sys.stderr)
        return 1
    rows.sort()
    with (args.out / "labels.csv").open("w", newline="", encoding="utf-8") as f:
        writer = csv.writer(f, lineterminator="\n")
        writer.writerow(["file", "label"])
        writer.writerows(rows)
    print(f"Wrote {len(rows)} images ({counts[0]} authentic, {counts[1]} spliced) to {args.out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
