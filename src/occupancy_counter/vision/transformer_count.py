"""Runtime adapter for the Colab-trained PIROPO vision-transformer counter."""

from __future__ import annotations

import time
from dataclasses import dataclass
from pathlib import Path

import numpy as np
import torch
from PIL import Image

from occupancy_counter.training.architecture_comparison import (
    TransformerCountRegressor,
    image_transform,
)


@dataclass(frozen=True)
class CountPrediction:
    """One direct room-count prediction."""

    count: int
    raw_count: float
    inference_ms: float


class TransformerPeopleCounter:
    """Load a transformer state dict and predict a count from one BGR frame."""

    def __init__(self, checkpoint: Path | str, device: str = "auto", image_size: int = 128):
        self.device = self._select_device(device)
        self.image_size = image_size
        self.transform = image_transform(image_size)
        self.model = TransformerCountRegressor(image_size=image_size)
        state_dict = torch.load(Path(checkpoint), map_location="cpu", weights_only=True)
        self.model.load_state_dict(state_dict, strict=True)
        self.model.to(self.device).eval()

    @staticmethod
    def _select_device(requested: str) -> torch.device:
        if requested == "cpu":
            return torch.device("cpu")
        if requested == "mps":
            if not torch.backends.mps.is_available():
                raise RuntimeError(
                    "Apple GPU was selected, but MPS is unavailable. Choose Auto or CPU."
                )
            return torch.device("mps")
        if requested != "auto":
            raise ValueError("Device must be auto, cpu, or mps.")
        return torch.device("mps" if torch.backends.mps.is_available() else "cpu")

    def predict(self, bgr_frame: np.ndarray) -> CountPrediction:
        """Return the rounded count and unrounded estimate for an OpenCV frame."""

        if bgr_frame.ndim != 3 or bgr_frame.shape[2] != 3:
            raise ValueError("The transformer expects a three-channel colour frame.")
        rgb = bgr_frame[:, :, ::-1].copy()
        tensor = self.transform(Image.fromarray(rgb)).unsqueeze(0).to(self.device)
        started = time.perf_counter()
        with torch.inference_mode():
            log_prediction = self.model(tensor)
            raw_count = torch.expm1(log_prediction).clamp(min=0).item()
        if self.device.type == "mps":
            torch.mps.synchronize()
        elapsed_ms = (time.perf_counter() - started) * 1000
        return CountPrediction(
            count=max(0, int(round(raw_count))),
            raw_count=float(raw_count),
            inference_ms=elapsed_ms,
        )
