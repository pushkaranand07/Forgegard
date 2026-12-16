"""
TruFor image-forgery detector (Guillaro et al., CVPR 2023), used as published.

Model code: core/third_party/trufor (GRIP-UNINA, nonprofit licence, see its
LICENSE.txt). Weights: the authors' release, hash-checked against
core/model_manifest.json and loaded with weights_only=True.

TruFor fuses the RGB image with Noiseprint++, a learned camera-noise fingerprint,
and outputs a whole-image integrity score (P(manipulated)), a per-pixel
localisation map and a reliability map. It works on any image format.

It runs at native resolution, which is what the noise fingerprint needs. On CPU
the cost grows faster than the pixel count (about 200 s for 3.6 MP here), so
images above FORGEGUARD_TRUFOR_MAX_MP are downscaled first and the result says
so (`resized`). Downscaling weakens the noise traces; docs/eval.md measures how much.
"""

from __future__ import annotations

import logging
import math
import os
import threading
import time
from dataclasses import dataclass

import numpy as np
import torch
from django.conf import settings
from PIL import Image

from core import model_registry
from core.model_registry import CheckpointMismatchError, ModelUnavailableError

logger = logging.getLogger("forgeguard.trufor")

WEIGHTS_FILE = "trufor.pth.tar"
MODEL_NAME = "TruFor (Guillaro et al., CVPR 2023)"
MAP_SIZE = 256  # longest side of the returned localisation map

_LOCK = threading.Lock()
_CACHE: dict[tuple[str, str], torch.nn.Module] = {}


class _Cfg(dict):
    """The attribute-and-`in` access the upstream builder expects from its yacs config."""

    __getattr__ = dict.__getitem__


def _config() -> _Cfg:
    # The published inference configuration (upstream test_docker/src/trufor.yaml)
    extra = _Cfg(BACKBONE="mit_b2", DECODER="MLPDecoder", DECODER_EMBED_DIM=512, PREPRC="imagenet",
                 BN_EPS=0.001, BN_MOMENTUM=0.1, DETECTION="confpool", CONF=True)
    return _Cfg(MODEL=_Cfg(NAME="detconfcmx", MODS=("RGB", "NP++"), PRETRAINED="", EXTRA=extra),
                DATASET=_Cfg(NUM_CLASSES=2))


def weights_path() -> str:
    return os.path.abspath(os.path.join(settings.FORGEGUARD_WEIGHTS_DIR, WEIGHTS_FILE))


def _safe_globals() -> list:
    """The upstream checkpoint stores optimiser metadata as NumPy scalars; allow exactly those."""
    from numpy._core.multiarray import scalar

    return [(scalar, "numpy.core.multiarray.scalar"), np.dtype, np.dtypes.Float64DType, np.dtypes.Float32DType]


def load_model(path: str | None = None, device: torch.device | None = None) -> torch.nn.Module:
    """Load (once per path and device) and return TruFor in eval mode.

    Raises FileNotFoundError when the file is absent and ModelUnavailableError when
    it fails verification or does not match the architecture.
    """
    from core.third_party.trufor.cmx.builder_np_conf import myEncoderDecoder

    path = os.path.abspath(path or weights_path())
    device = device or torch.device("cpu")
    key = (path, device.type)
    with _LOCK:
        if key in _CACHE:
            return _CACHE[key]
        if not os.path.isfile(path):
            raise FileNotFoundError(f"Model weights not found: {path}")
        try:
            model_registry.verify_weights(path)
            try:
                with torch.serialization.safe_globals(_safe_globals()):
                    checkpoint = torch.load(path, map_location=device, weights_only=True)
                state = checkpoint["state_dict"]
            except Exception as exc:
                raise ModelUnavailableError(f"{WEIGHTS_FILE} is not a loadable TruFor checkpoint "
                                            f"({type(exc).__name__}).") from exc
            model = myEncoderDecoder(cfg=_config())
            try:
                model.load_state_dict(state, strict=True)
            except RuntimeError as exc:
                raise CheckpointMismatchError(f"{WEIGHTS_FILE} does not match the TruFor architecture: {exc}") from exc
        except ModelUnavailableError as exc:
            model_registry.record_failed(path, exc)
            raise
        model.to(device).eval()
        _CACHE[key] = model
        model_registry.record_loaded(path)
        logger.info("[TruFor] loaded %s on %s", path, device.type)
        return model


def is_model_loaded(path: str | None = None) -> bool:
    path = os.path.abspath(path or weights_path())
    return any(p == path for p, _ in _CACHE)


@dataclass
class TruForResult:
    score: float  # whole-image P(manipulated)
    localization: np.ndarray  # uint8 heat map, longest side <= MAP_SIZE (255 = manipulated)
    reliability: float  # mean of the reliability map, 0-1 (low: the map is error-prone here)
    analysed_size: tuple[int, int]  # (width, height) actually analysed
    resized: bool
    seconds: float


def _fit(img: Image.Image, max_pixels: int) -> tuple[Image.Image, bool]:
    w, h = img.size
    if w * h <= max_pixels:
        return img, False
    f = math.sqrt(max_pixels / (w * h))
    return img.resize((max(1, int(w * f)), max(1, int(h * f))), Image.Resampling.LANCZOS), True


def analyse(img: Image.Image, path: str | None = None, device: torch.device | None = None,
            max_pixels: int | None = None) -> TruForResult:
    """Run TruFor on one RGB image exactly as the authors' inference script does."""
    model = load_model(path, device)
    max_pixels = max_pixels or int(settings.FORGEGUARD_TRUFOR_MAX_MP * 1_000_000)
    img, resized = _fit(img.convert("RGB"), max_pixels)
    x = torch.from_numpy(np.asarray(img).transpose(2, 0, 1).copy()).float()[None] / 256.0  # upstream scaling
    x = x.to(device or torch.device("cpu"))
    t = time.perf_counter()
    with torch.no_grad():
        pred, conf, det, _ = model(x)
    score = float(torch.sigmoid(det).item())
    heat = torch.softmax(pred[0], dim=0)[1].float().cpu().numpy()
    reliability = float(torch.sigmoid(conf[0, 0]).mean().item()) if conf is not None else float("nan")
    heat_img = Image.fromarray(np.uint8(np.clip(heat, 0, 1) * 255))
    heat_img.thumbnail((MAP_SIZE, MAP_SIZE))
    return TruForResult(score=score, localization=np.asarray(heat_img), reliability=reliability,
                        analysed_size=img.size, resized=resized, seconds=time.perf_counter() - t)
