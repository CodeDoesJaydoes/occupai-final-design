"""Controlled lightweight CNN, transformer and recurrent count baselines."""

from __future__ import annotations

import csv
import math
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

import torch
from PIL import Image
from torch import Tensor, nn
from torch.utils.data import Dataset
from torchvision import transforms


def image_transform(image_size: int) -> transforms.Compose:
    return transforms.Compose(
        [
            transforms.Resize((image_size, image_size), antialias=True),
            transforms.ToTensor(),
            transforms.Normalize((0.485, 0.456, 0.406), (0.229, 0.224, 0.225)),
        ]
    )


def load_manifest_rows(dataset_root: Path, split: str) -> list[dict[str, str]]:
    manifest = dataset_root / "prepared_files_manifest.csv"
    with manifest.open("r", encoding="utf-8", newline="") as handle:
        rows = [row for row in csv.DictReader(handle) if row["split"] == split]
    if not rows:
        raise ValueError(f"No {split} rows found in {manifest}")
    return rows


class CountDataset(Dataset[tuple[Tensor, Tensor]]):
    """Load individual frames and their visible-person count."""

    def __init__(
        self,
        dataset_root: Path,
        split: str,
        image_size: int,
        temporal_eligible_only: bool = False,
    ) -> None:
        self.dataset_root = dataset_root.resolve()
        self.rows = load_manifest_rows(self.dataset_root, split)
        if temporal_eligible_only:
            self.rows = [row for row in self.rows if row.get("temporal_window_eligible") == "1"]
        if not self.rows:
            raise ValueError(f"No eligible {split} rows found in the prepared manifest")
        self.transform = image_transform(image_size)
        self.cache: dict[str, Tensor] = {}

    def __len__(self) -> int:
        return len(self.rows)

    def __getitem__(self, index: int) -> tuple[Tensor, Tensor]:
        row = self.rows[index]
        tensor = self.load_frame(row)
        target = torch.tensor(float(row["person_targets"]), dtype=torch.float32)
        return tensor, target

    def load_frame(self, row: dict[str, str]) -> Tensor:
        key = row["prepared_image"]
        cached = self.cache.get(key)
        if cached is not None:
            return cached
        image_path = (self.dataset_root / row["prepared_image"]).resolve()
        image_path.relative_to(self.dataset_root)
        with Image.open(image_path) as image:
            tensor = self.transform(image.convert("RGB"))
        self.cache[key] = tensor
        return tensor

    def warm_cache(self) -> None:
        for row in self.rows:
            self.load_frame(row)


class TemporalCountDataset(Dataset[tuple[Tensor, Tensor]]):
    """Load chronological frame windows without allowing sequence boundaries to cross."""

    def __init__(self, dataset_root: Path, split: str, image_size: int, sequence_length: int) -> None:
        if sequence_length < 2:
            raise ValueError("sequence_length must be at least two")
        self.dataset_root = dataset_root.resolve()
        rows = load_manifest_rows(self.dataset_root, split)
        required = {"sequence", "sequence_position", "temporal_window_eligible"}
        if not required.issubset(rows[0]):
            raise ValueError("Temporal comparison requires sequence metadata in the manifest")
        grouped: dict[str, list[dict[str, str]]] = {}
        for row in rows:
            grouped.setdefault(row["sequence"], []).append(row)
        self.windows: list[list[dict[str, str]]] = []
        for sequence_rows in grouped.values():
            sequence_rows.sort(key=lambda row: int(row["sequence_position"]))
            positions = [int(row["sequence_position"]) for row in sequence_rows]
            if positions != list(range(len(sequence_rows))):
                raise ValueError("Prepared sequence positions must be contiguous")
            for end in range(sequence_length - 1, len(sequence_rows)):
                self.windows.append(sequence_rows[end - sequence_length + 1 : end + 1])
        if not self.windows:
            raise ValueError(f"No temporal windows found for {split}")
        self.transform = image_transform(image_size)
        self.cache: dict[str, Tensor] = {}

    def __len__(self) -> int:
        return len(self.windows)

    def __getitem__(self, index: int) -> tuple[Tensor, Tensor]:
        window = self.windows[index]
        frames = [self.load_frame(row) for row in window]
        target = torch.tensor(float(window[-1]["person_targets"]), dtype=torch.float32)
        return torch.stack(frames), target

    def load_frame(self, row: dict[str, str]) -> Tensor:
        key = row["prepared_image"]
        cached = self.cache.get(key)
        if cached is not None:
            return cached
        image_path = (self.dataset_root / key).resolve()
        image_path.relative_to(self.dataset_root)
        with Image.open(image_path) as image:
            tensor = self.transform(image.convert("RGB"))
        self.cache[key] = tensor
        return tensor

    def warm_cache(self) -> None:
        seen: set[str] = set()
        for window in self.windows:
            for row in window:
                key = row["prepared_image"]
                if key not in seen:
                    self.load_frame(row)
                    seen.add(key)


class CnnCountRegressor(nn.Module):
    """Convolutional baseline with local receptive fields and weight sharing."""

    def __init__(self) -> None:
        super().__init__()
        channels = (3, 24, 48, 96, 128)
        layers: list[nn.Module] = []
        for input_channels, output_channels in zip(channels[:-1], channels[1:], strict=True):
            layers.extend(
                [
                    nn.Conv2d(input_channels, output_channels, 3, stride=2, padding=1),
                    nn.BatchNorm2d(output_channels),
                    nn.SiLU(),
                ]
            )
        self.features = nn.Sequential(*layers)
        self.head = nn.Sequential(nn.AdaptiveAvgPool2d(1), nn.Flatten(), nn.Linear(128, 1))

    def forward(self, images: Tensor) -> Tensor:
        return self.head(self.features(images)).squeeze(1)


class TransformerCountRegressor(nn.Module):
    """Small vision transformer trained from scratch on fixed image patches."""

    def __init__(self, image_size: int = 128, patch_size: int = 16, embedding: int = 96) -> None:
        super().__init__()
        if image_size % patch_size:
            raise ValueError("image_size must be divisible by patch_size")
        patch_count = (image_size // patch_size) ** 2
        self.patch_embed = nn.Conv2d(3, embedding, patch_size, stride=patch_size)
        self.class_token = nn.Parameter(torch.zeros(1, 1, embedding))
        self.position = nn.Parameter(torch.zeros(1, patch_count + 1, embedding))
        encoder_layer = nn.TransformerEncoderLayer(
            d_model=embedding,
            nhead=4,
            dim_feedforward=embedding * 2,
            dropout=0.1,
            activation="gelu",
            batch_first=True,
            norm_first=True,
        )
        self.encoder = nn.TransformerEncoder(encoder_layer, num_layers=2)
        self.norm = nn.LayerNorm(embedding)
        self.head = nn.Linear(embedding, 1)
        nn.init.trunc_normal_(self.class_token, std=0.02)
        nn.init.trunc_normal_(self.position, std=0.02)

    def forward(self, images: Tensor) -> Tensor:
        patches = self.patch_embed(images).flatten(2).transpose(1, 2)
        class_tokens = self.class_token.expand(images.shape[0], -1, -1)
        encoded = self.encoder(torch.cat((class_tokens, patches), dim=1) + self.position)
        return self.head(self.norm(encoded[:, 0])).squeeze(1)


class TemporalGruCountRegressor(nn.Module):
    """CNN frame encoder followed by a GRU over chronological video frames."""

    def __init__(self, embedding: int = 96, hidden_size: int = 128) -> None:
        super().__init__()
        self.frame_encoder = nn.Sequential(
            nn.Conv2d(3, 24, 3, stride=2, padding=1),
            nn.BatchNorm2d(24),
            nn.SiLU(),
            nn.Conv2d(24, 48, 3, stride=2, padding=1),
            nn.BatchNorm2d(48),
            nn.SiLU(),
            nn.Conv2d(48, embedding, 3, stride=2, padding=1),
            nn.BatchNorm2d(embedding),
            nn.SiLU(),
            nn.AdaptiveAvgPool2d(1),
            nn.Flatten(),
        )
        self.gru = nn.GRU(
            input_size=embedding,
            hidden_size=hidden_size,
            num_layers=2,
            dropout=0.1,
            batch_first=True,
        )
        self.head = nn.Sequential(nn.LayerNorm(hidden_size), nn.Linear(hidden_size, 1))

    def forward(self, images: Tensor) -> Tensor:
        if images.ndim != 5:
            raise ValueError("Temporal GRU expects [batch, time, channels, height, width]")
        batch, time, channels, height, width = images.shape
        encoded = self.frame_encoder(images.reshape(batch * time, channels, height, width))
        encoded = encoded.reshape(batch, time, -1)
        _, hidden = self.gru(encoded)
        return self.head(hidden[-1]).squeeze(1)


MODEL_FACTORIES: dict[str, Callable[[int], nn.Module]] = {
    "cnn": lambda image_size: CnnCountRegressor(),
    "transformer": lambda image_size: TransformerCountRegressor(image_size=image_size),
    "rnn": lambda image_size: TemporalGruCountRegressor(),
}


@dataclass(frozen=True)
class CountMetrics:
    mae: float
    rmse: float
    exact_accuracy: float
    within_one_accuracy: float
    mean_bias: float
    samples: int


def count_metrics(predictions: Tensor, targets: Tensor) -> CountMetrics:
    """Calculate rounded-count metrics used by the family comparison."""

    predicted_counts = torch.clamp(torch.round(predictions), min=0)
    errors = predicted_counts - targets
    absolute = torch.abs(errors)
    return CountMetrics(
        mae=float(absolute.mean()),
        rmse=float(torch.sqrt(torch.mean(errors**2))),
        exact_accuracy=float(torch.mean((absolute == 0).float())),
        within_one_accuracy=float(torch.mean((absolute <= 1).float())),
        mean_bias=float(errors.mean()),
        samples=int(targets.numel()),
    )


def predictions_from_log_output(outputs: Tensor) -> Tensor:
    """Convert the training target domain back to non-negative people counts."""

    return torch.clamp(torch.expm1(outputs), min=0.0)


def log_count_loss(outputs: Tensor, targets: Tensor) -> Tensor:
    """Use robust regression while reducing domination by high-count scenes."""

    return nn.functional.smooth_l1_loss(outputs, torch.log1p(targets))


def parameter_count(model: nn.Module) -> int:
    return sum(parameter.numel() for parameter in model.parameters())


def rmse_from_sums(squared_error: float, samples: int) -> float:
    return math.sqrt(squared_error / samples) if samples else float("nan")
