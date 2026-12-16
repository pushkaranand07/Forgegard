"""
Fetch the Celeb-DF v2 test frames (518 videos) for the video-model benchmark.

    python scripts/fetch_celebdf_test.py --out eval/data/celebdf-test [--list]

Source: the DeepfakeBench-preprocessed Celeb-DF v2 in the Hugging Face dataset
ej2/df (an unofficial mirror; Celeb-DF itself is released by its authors on
request, for non-commercial research). Its test split has the size of the official
test list: 178 real and 340 fake videos, 32 evenly spaced frames each, stored as
lossless PNG.

Only the test members are read, via HTTP range requests, instead of the whole 12.4 GB
archive; each file is checked against the CRC-32 the archive stores for it (zipfile
does this on read). The archive's overall SHA-256 cannot be checked without
downloading all of it.

Writes <out>/<video_id>/<frame>.png and <out>/labels.csv (video,label,n_frames; 1 = fake).
"""

from __future__ import annotations

import argparse
import csv
import io
import json
import sys
import threading
import urllib.request
import zipfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path, PureWindowsPath

BASE = "https://huggingface.co/datasets/ej2/df/resolve/main"
ZIP_URL = f"{BASE}/data/Celeb-DF-v2.zip"
JSON_URL = f"{BASE}/json/Celeb-DF-v2.json"
EXPECTED = {0: 178, 1: 340}
USER_AGENT = "forgeguard-eval/1.0"


class HttpRangeFile(io.RawIOBase):
    """A read-only, seekable file over HTTP range requests (enough for zipfile)."""

    def __init__(self, url: str) -> None:
        req = urllib.request.Request(url, method="HEAD", headers={"User-Agent": USER_AGENT})
        with urllib.request.urlopen(req, timeout=60) as r:
            self.url = r.geturl()  # follow the CDN redirect once
            self.size = int(r.headers["Content-Length"])
        self.pos = 0

    def seekable(self) -> bool:
        return True

    def readable(self) -> bool:
        return True

    def tell(self) -> int:
        return self.pos

    def seek(self, offset: int, whence: int = io.SEEK_SET) -> int:
        self.pos = {io.SEEK_SET: offset, io.SEEK_CUR: self.pos + offset, io.SEEK_END: self.size + offset}[whence]
        return self.pos

    def read(self, n: int = -1) -> bytes:
        if n is None or n < 0:
            n = self.size - self.pos
        if n == 0 or self.pos >= self.size:
            return b""
        end = min(self.pos + n, self.size) - 1
        req = urllib.request.Request(self.url, headers={"Range": f"bytes={self.pos}-{end}", "User-Agent": USER_AGENT})
        for attempt in range(5):
            try:
                with urllib.request.urlopen(req, timeout=120) as r:
                    data = r.read()
                break
            except OSError:
                if attempt == 4:
                    raise
        self.pos += len(data)
        return data

    def readinto(self, b) -> int:
        data = self.read(len(b))
        b[: len(data)] = data
        return len(data)


def _key(path: str) -> str:
    """Index paths look like Celeb-DF-v2/YouTube-real/frames/00170/000.png (with backslashes); the archive omits the first part."""
    return PureWindowsPath(path).as_posix().removeprefix("Celeb-DF-v2/")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.strip().splitlines()[0])
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--list", action="store_true", help="only list archive entries that are not frames")
    parser.add_argument("--workers", type=int, default=8)
    args = parser.parse_args()

    with urllib.request.urlopen(urllib.request.Request(JSON_URL, headers={"User-Agent": USER_AGENT}), timeout=120) as r:
        index = json.load(r)["Celeb-DF-v2"]
    videos = []  # (video key, label, frame paths)
    for cls, label in (("CelebDFv2_real", 0), ("CelebDFv2_fake", 1)):
        for vid, entry in index[cls]["test"].items():
            frames = [_key(f) for f in entry["frames"]]
            folder = Path(frames[0]).parts[0]  # Celeb-real, YouTube-real or Celeb-synthesis
            videos.append((f"{folder}_{vid}", label, frames))
    counts = {lab: sum(1 for _, x, _ in videos if x == lab) for lab in (0, 1)}
    if counts != EXPECTED:
        print(f"Unexpected test split {counts}, expected {EXPECTED}", file=sys.stderr)
        return 1

    remote = HttpRangeFile(ZIP_URL)
    archive = zipfile.ZipFile(io.BufferedReader(remote, buffer_size=1 << 20))
    names = {_key(n): n for n in archive.namelist()}
    print(f"archive: {remote.size / 1e9:.2f} GB, {len(names)} entries")
    if args.list:
        for n in sorted(names):
            if not n.lower().endswith((".png", ".jpg", ".npy", "/")):
                print(" ", n)
        return 0

    # The archive ships the authors' official test list ("1 = real, 0 = fake  <folder>/<id>.mp4").
    # The mirror's split must be exactly that list, or the benchmark is not Celeb-DF's.
    official_name = next(n for k, n in names.items() if k.endswith("List_of_testing_videos.txt"))
    tokens = archive.read(official_name).decode().split()
    official = {(int(tokens[i]) == 0, tokens[i + 1]) for i in range(0, len(tokens), 2)}
    ours = {(label == 1, f"{Path(frames[0]).parts[0]}/{Path(frames[0]).parts[2]}.mp4") for _, label, frames in videos}
    if official != ours:
        print(f"Test split differs from List_of_testing_videos.txt: {len(official ^ ours)} entries", file=sys.stderr)
        return 1
    print(f"test split identical to the official List_of_testing_videos.txt ({len(official)} videos)")

    missing = [f for _, _, fr in videos for f in fr if f not in names]
    if missing:
        print(f"{len(missing)} test frames are not in the archive, e.g. {missing[:3]}", file=sys.stderr)
        return 1

    args.out.mkdir(parents=True, exist_ok=True)
    jobs = [(args.out / vkey / Path(f).name, names[f]) for vkey, _, frames in videos for f in frames]

    infos = {i.filename: i for i in archive.infolist()}
    local = threading.local()

    def fetch(job):
        dest, member = job
        if dest.exists():
            return 0
        if not hasattr(local, "zf"):  # one connection per worker; reuse the parsed directory
            local.zf = zipfile.ZipFile(io.BufferedReader(HttpRangeFile(ZIP_URL), buffer_size=1 << 16))
        data = local.zf.read(infos[member])  # raises BadZipFile on a CRC-32 mismatch
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(data)
        return len(data)

    done = total = 0
    with ThreadPoolExecutor(args.workers) as pool:
        for n in pool.map(fetch, jobs):
            done += 1
            total += n
            if done % 500 == 0:
                print(f"  {done}/{len(jobs)} frames, {total / 1e6:.0f} MB", flush=True)

    with (args.out / "labels.csv").open("w", newline="", encoding="utf-8") as f:
        w = csv.writer(f, lineterminator="\n")
        w.writerow(["video", "label", "n_frames"])
        for vkey, label, frames in sorted(videos):
            w.writerow([vkey, label, len(frames)])
    print(f"Wrote {len(videos)} videos ({counts[0]} real, {counts[1]} fake), {len(jobs)} frames, "
          f"{total / 1e6:.0f} MB to {args.out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
