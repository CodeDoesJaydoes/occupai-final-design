"""Shared experiment metadata and result helpers."""

from __future__ import annotations

import csv
import hashlib
import importlib.metadata
import json
import os
import platform
import shutil
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping

from .dataset import DatasetError, load_yaml, sha256_file


def utc_now() -> str:
    """Return an ISO-8601 UTC timestamp."""

    return datetime.now(timezone.utc).isoformat()


def json_value(value: Any) -> Any:
    """Convert common ML scalar/container types into JSON-safe values."""

    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, Path):
        return str(value)
    if isinstance(value, Mapping):
        return {str(key): json_value(item) for key, item in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [json_value(item) for item in value]
    if hasattr(value, "item"):
        try:
            return json_value(value.item())
        except (TypeError, ValueError):
            pass
    return str(value)


def write_json(path: Path, payload: Mapping[str, Any]) -> None:
    """Write indented, stable JSON and create the parent directory."""

    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(json_value(payload), indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )


def package_version(package_name: str) -> str | None:
    """Return an installed package version without importing the package."""

    try:
        return importlib.metadata.version(package_name)
    except importlib.metadata.PackageNotFoundError:
        return None


def _git_value(project_root: Path, *arguments: str) -> str | None:
    try:
        result = subprocess.run(
            ["git", *arguments],
            cwd=project_root,
            check=True,
            capture_output=True,
            text=True,
            timeout=10,
        )
    except (FileNotFoundError, subprocess.SubprocessError):
        return None
    value = result.stdout.strip()
    return value or None


def capture_environment(project_root: Path) -> dict[str, Any]:
    """Capture the environment needed to interpret or reproduce a run."""

    packages = {
        name: package_version(name)
        for name in (
            "ultralytics",
            "torch",
            "torchvision",
            "numpy",
            "opencv-python",
            "onnx",
            "onnxruntime",
            "onnxslim",
            "ncnn",
            "pnnx",
            "roboflow",
            "PyYAML",
            "Pillow",
        )
    }
    resolved_distributions = sorted(
        {
            f"{distribution.metadata.get('Name', 'unknown')}=={distribution.version}"
            for distribution in importlib.metadata.distributions()
        },
        key=str.casefold,
    )
    device: dict[str, Any] = {}
    try:
        import torch

        device = {
            "cuda_available": torch.cuda.is_available(),
            "cuda_version": torch.version.cuda,
            "cudnn_version": torch.backends.cudnn.version() if torch.cuda.is_available() else None,
            "cuda_device_count": torch.cuda.device_count(),
            "cuda_devices": [
                torch.cuda.get_device_name(index) for index in range(torch.cuda.device_count())
            ],
            "mps_available": bool(
                hasattr(torch.backends, "mps") and torch.backends.mps.is_available()
            ),
        }
    except (ImportError, RuntimeError):
        device = {"torch_device_probe": "unavailable"}

    return {
        "captured_at_utc": utc_now(),
        "python": {
            "version": sys.version,
            "executable": sys.executable,
            "implementation": platform.python_implementation(),
        },
        "platform": {
            "system": platform.system(),
            "release": platform.release(),
            "machine": platform.machine(),
            "processor": platform.processor(),
        },
        "packages": packages,
        "resolved_distributions": resolved_distributions,
        "device": device,
        "git": {
            "commit": _git_value(project_root, "rev-parse", "HEAD"),
            "branch": _git_value(project_root, "branch", "--show-current"),
            "status_porcelain": _git_value(project_root, "status", "--porcelain"),
        },
        "colab": {
            "detected": "COLAB_RELEASE_TAG" in os.environ,
            "release_tag": os.environ.get("COLAB_RELEASE_TAG"),
        },
        "project_source": {
            "archive": os.environ.get("PROJECT_SOURCE_ARCHIVE"),
            "archive_sha256": os.environ.get("PROJECT_SOURCE_ARCHIVE_SHA256"),
        },
    }


def resolve_project_path(project_root: Path, raw_path: str | Path) -> Path:
    """Resolve a repository-relative path."""

    path = Path(raw_path).expanduser()
    return path if path.is_absolute() else (project_root / path).resolve()


def resolve_model_reference(project_root: Path, model_reference: str) -> str:
    """Resolve a local model while leaving registry/download names untouched."""

    candidate = Path(model_reference).expanduser()
    if candidate.is_absolute():
        return str(candidate)
    project_candidate = (project_root / candidate).resolve()
    if project_candidate.exists() or "/" in model_reference or "\\" in model_reference:
        return str(project_candidate)
    return model_reference


def load_run_config(path: Path) -> dict[str, Any]:
    """Load and minimally validate a training or validation configuration."""

    config = load_yaml(path)
    for required in ("experiment", "model", "data"):
        if required not in config:
            raise DatasetError(f"Run configuration is missing '{required}': {path}")
    if not isinstance(config["experiment"], dict) or not config["experiment"].get("name"):
        raise DatasetError(f"Run configuration has no experiment name: {path}")
    return config


def model_file_size(path: Path) -> int:
    """Return total stored bytes for a file or exported model directory."""

    if path.is_file():
        return path.stat().st_size
    if path.is_dir():
        return sum(candidate.stat().st_size for candidate in path.rglob("*") if candidate.is_file())
    return 0


def sha256_artifact(path: Path) -> str:
    """Hash a file or a complete directory deterministically."""

    if path.is_file():
        return sha256_file(path)
    if not path.is_dir():
        raise FileNotFoundError(path)
    digest = hashlib.sha256()
    for candidate in sorted(item for item in path.rglob("*") if item.is_file()):
        digest.update(str(candidate.relative_to(path)).encode("utf-8"))
        digest.update(b"\0")
        digest.update(bytes.fromhex(sha256_file(candidate)))
    return digest.hexdigest()


def _verified_manifest_rows(manifest_path: Path, dataset_root: Path) -> list[dict[str, str]]:
    if not manifest_path.exists():
        raise DatasetError(f"Prepared-data manifest is missing: {manifest_path}")
    with manifest_path.open("r", encoding="utf-8", newline="") as handle:
        rows = list(csv.DictReader(handle))
    required = {
        "split",
        "prepared_image",
        "image_sha256",
        "prepared_label",
        "label_sha256",
        "source_id",
        "person_targets",
    }
    if not rows:
        raise DatasetError(f"Prepared-data manifest is empty: {manifest_path}")
    missing = required - set(rows[0])
    if missing:
        raise DatasetError(f"Prepared-data manifest is missing columns {sorted(missing)}")

    resolved_root = dataset_root.resolve()
    for row_number, row in enumerate(rows, start=2):
        if row["split"] not in {"train", "val", "test"}:
            raise DatasetError(f"{manifest_path}:{row_number}: invalid split {row['split']!r}")
        for path_key, hash_key in (
            ("prepared_image", "image_sha256"),
            ("prepared_label", "label_sha256"),
        ):
            artifact = (resolved_root / row[path_key]).resolve()
            try:
                artifact.relative_to(resolved_root)
            except ValueError as exc:
                raise DatasetError(
                    f"{manifest_path}:{row_number}: path escapes prepared dataset: {artifact}"
                ) from exc
            if not artifact.is_file():
                raise DatasetError(f"Prepared dataset artifact is missing: {artifact}")
            observed_hash = sha256_file(artifact)
            if observed_hash != row[hash_key]:
                raise DatasetError(
                    f"Prepared dataset integrity failure for {artifact}: "
                    f"expected {row[hash_key]}, observed {observed_hash}"
                )
    return rows


def test_manifest_summary(dataset_yaml: Path) -> dict[str, Any]:
    """Verify the complete prepared dataset and summarize its frozen test subset."""

    dataset_root = dataset_yaml.parent.resolve()
    prepared_manifest = dataset_root / "prepared_files_manifest.csv"
    prepared_rows = _verified_manifest_rows(prepared_manifest, dataset_root)
    manifest_path = dataset_root / "frozen_test_manifest.csv"
    test_rows = _verified_manifest_rows(manifest_path, dataset_root)
    if any(row["split"] != "test" for row in test_rows):
        raise DatasetError("Frozen test manifest contains a non-test row")

    prepared_by_image = {row["prepared_image"]: row for row in prepared_rows}
    for row in test_rows:
        prepared_row = prepared_by_image.get(row["prepared_image"])
        if prepared_row is None or any(
            prepared_row[key] != row[key]
            for key in ("image_sha256", "prepared_label", "label_sha256", "person_targets")
        ):
            raise DatasetError(
                "Frozen test manifest is not an exact subset of prepared_files_manifest.csv"
            )

    sources: dict[str, int] = {}
    for row in test_rows:
        source = row["source_id"]
        sources[source] = sources.get(source, 0) + 1
    split_counts = {
        split: sum(1 for row in prepared_rows if row["split"] == split)
        for split in ("train", "val", "test")
    }
    return {
        "path": str(manifest_path),
        "sha256": sha256_file(manifest_path),
        "images": len(test_rows),
        "person_targets": sum(int(row["person_targets"]) for row in test_rows),
        "source_image_counts": sources,
        "prepared_dataset": {
            "manifest_path": str(prepared_manifest),
            "manifest_sha256": sha256_file(prepared_manifest),
            "verified_files": len(prepared_rows) * 2,
            "split_image_counts": split_counts,
        },
    }


def evaluation_protocol(validation_args: Mapping[str, Any]) -> dict[str, Any]:
    """Return and fingerprint the effective accuracy-comparison settings."""

    defaults = {
        "split": "val",
        "imgsz": 640,
        "batch": 16,
        "device": None,
        "workers": 8,
        "classes": None,
        "conf": 0.001,
        "iou": 0.7,
        "max_det": 300,
        "half": False,
        "rect": True,
    }
    effective = {
        key: json_value(validation_args.get(key, default))
        for key, default in defaults.items()
    }
    encoded = json.dumps(effective, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return {
        "effective": effective,
        "sha256": hashlib.sha256(encoded).hexdigest(),
    }


def extract_detection_metrics(metrics: Any) -> dict[str, Any]:
    """Extract stable detector metrics from an Ultralytics validation result."""

    box = getattr(metrics, "box", None)
    results_dict = getattr(metrics, "results_dict", {}) or {}
    speed = getattr(metrics, "speed", {}) or {}
    return {
        "precision": getattr(box, "mp", None),
        "recall": getattr(box, "mr", None),
        "map50": getattr(box, "map50", None),
        "map50_95": getattr(box, "map", None),
        "map75": getattr(box, "map75", None),
        "fitness": getattr(metrics, "fitness", None),
        "speed_ms_per_image": speed,
        "ultralytics_results_dict": results_dict,
    }


def copy_dataset_evidence(dataset_yaml: Path, run_dir: Path) -> list[str]:
    """Copy the small immutable dataset evidence needed to interpret a run."""

    copied: list[str] = []
    for name in (
        "dataset.yaml",
        "dataset_portable.yaml",
        "dataset_manifest.json",
        "prepared_files_manifest.csv",
        "frozen_test_manifest.csv",
        "source_manifest.yaml",
        "label_mapping.yaml",
        "DATASET_LICENCES.md",
    ):
        source = dataset_yaml.parent / name
        if source.exists():
            destination = run_dir / f"evidence_{name}"
            shutil.copy2(source, destination)
            copied.append(str(destination))
    return copied
