"""YOLO dataset preparation with provenance and split-leakage checks."""

from __future__ import annotations

import csv
import hashlib
import json
import math
import shutil
import tempfile
from dataclasses import asdict, dataclass
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

try:
    import yaml
except ModuleNotFoundError:  # Allows dependency-light unit tests of pure functions.
    yaml = None


IMAGE_SUFFIXES = {".bmp", ".jpeg", ".jpg", ".png", ".tif", ".tiff", ".webp"}
SPLIT_ALIASES = {
    "train": ("train",),
    "val": ("val", "valid", "validation"),
    "test": ("test",),
}


class DatasetError(RuntimeError):
    """Raised when preparation would create an unreliable dataset."""


def _json_default(value: Any) -> str:
    """Serialize YAML-native dates and paths in reproducibility manifests."""

    if isinstance(value, (date, datetime)):
        return value.isoformat()
    if isinstance(value, Path):
        return str(value)
    raise TypeError(f"Object of type {type(value).__name__} is not JSON serializable")


@dataclass(frozen=True)
class YoloBox:
    """A normalized YOLO detection box."""

    class_id: int
    x_center: float
    y_center: float
    width: float
    height: float

    def canonical_line(self, class_id: int = 0) -> str:
        values = (
            self.x_center,
            self.y_center,
            self.width,
            self.height,
        )
        return f"{class_id} " + " ".join(f"{value:.8f}".rstrip("0").rstrip(".") for value in values)


@dataclass
class RemapStats:
    """Counts produced while converting one annotation file."""

    source_boxes: int = 0
    mapped_boxes: int = 0
    ignored_boxes: int = 0
    duplicate_mapped_boxes: int = 0
    invalid_boxes_removed: int = 0

    def add(self, other: "RemapStats") -> None:
        self.source_boxes += other.source_boxes
        self.mapped_boxes += other.mapped_boxes
        self.ignored_boxes += other.ignored_boxes
        self.duplicate_mapped_boxes += other.duplicate_mapped_boxes
        self.invalid_boxes_removed += other.invalid_boxes_removed


@dataclass(frozen=True)
class ImageRecord:
    """An image selected for one prepared split."""

    source_id: str
    split: str
    source_image: Path
    source_label: Path
    sha256: str
    perceptual_dhash: int | None


def require_yaml() -> Any:
    """Return PyYAML or raise an actionable dependency error."""

    if yaml is None:
        raise DatasetError(
            "PyYAML is required for dataset preparation. "
            "Install requirements-training.txt in the Colab runtime."
        )
    return yaml


def load_yaml(path: Path) -> dict[str, Any]:
    """Load a YAML mapping."""

    parser = require_yaml()
    try:
        payload = parser.safe_load(path.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise DatasetError(f"YAML file does not exist: {path}") from exc
    except parser.YAMLError as exc:
        raise DatasetError(f"Invalid YAML in {path}: {exc}") from exc
    if not isinstance(payload, dict):
        raise DatasetError(f"Expected a YAML mapping in {path}")
    return payload


def parse_yolo_line(line: str, *, source: str = "<annotation>", line_number: int = 1) -> YoloBox:
    """Parse and strictly validate one YOLO detection label line."""

    fields = line.strip().split()
    if len(fields) != 5:
        raise DatasetError(
            f"{source}:{line_number}: expected 5 fields, found {len(fields)}"
        )
    try:
        raw_class = float(fields[0])
        values = [float(value) for value in fields[1:]]
    except ValueError as exc:
        raise DatasetError(f"{source}:{line_number}: non-numeric YOLO label") from exc
    if not raw_class.is_integer() or raw_class < 0:
        raise DatasetError(f"{source}:{line_number}: class id must be a non-negative integer")
    if not all(math.isfinite(value) for value in values):
        raise DatasetError(f"{source}:{line_number}: box contains a non-finite value")

    x_center, y_center, width, height = values
    if not (0.0 <= x_center <= 1.0 and 0.0 <= y_center <= 1.0):
        raise DatasetError(f"{source}:{line_number}: box centre is outside [0, 1]")
    if not (0.0 < width <= 1.0 and 0.0 < height <= 1.0):
        raise DatasetError(f"{source}:{line_number}: box width/height must be in (0, 1]")

    x_min = x_center - width / 2
    y_min = y_center - height / 2
    x_max = x_center + width / 2
    y_max = y_center + height / 2
    tolerance = 1e-6
    if (
        x_min < -tolerance
        or y_min < -tolerance
        or x_max > 1.0 + tolerance
        or y_max > 1.0 + tolerance
    ):
        raise DatasetError(f"{source}:{line_number}: box extends beyond normalized image bounds")

    return YoloBox(int(raw_class), x_center, y_center, width, height)


def parse_yolo_detection_or_polygon_line(
    line: str,
    *,
    source: str = "<annotation>",
    line_number: int = 1,
) -> YoloBox:
    """Parse a YOLO detection box or convert a segmentation polygon to its box."""

    fields = line.strip().split()
    if len(fields) == 5:
        return parse_yolo_line(line, source=source, line_number=line_number)
    if len(fields) < 7 or len(fields) % 2 == 0:
        raise DatasetError(
            f"{source}:{line_number}: expected 5 detection fields or a class plus "
            "at least 3 polygon points"
        )
    try:
        raw_class = float(fields[0])
        coordinates = [float(value) for value in fields[1:]]
    except ValueError as exc:
        raise DatasetError(f"{source}:{line_number}: non-numeric YOLO label") from exc
    if not raw_class.is_integer() or raw_class < 0:
        raise DatasetError(f"{source}:{line_number}: class id must be a non-negative integer")
    if not all(math.isfinite(value) and 0.0 <= value <= 1.0 for value in coordinates):
        raise DatasetError(f"{source}:{line_number}: polygon coordinates must be within [0, 1]")
    xs = coordinates[0::2]
    ys = coordinates[1::2]
    width = max(xs) - min(xs)
    height = max(ys) - min(ys)
    if width <= 0.0 or height <= 0.0:
        raise DatasetError(f"{source}:{line_number}: polygon has zero-area bounds")
    return YoloBox(
        int(raw_class),
        (min(xs) + max(xs)) / 2,
        (min(ys) + max(ys)) / 2,
        width,
        height,
    )


def _corners(box: YoloBox) -> tuple[float, float, float, float]:
    return (
        box.x_center - box.width / 2,
        box.y_center - box.height / 2,
        box.x_center + box.width / 2,
        box.y_center + box.height / 2,
    )


def box_iou(first: YoloBox, second: YoloBox) -> float:
    """Calculate IoU for normalized centre-width-height boxes."""

    first_x1, first_y1, first_x2, first_y2 = _corners(first)
    second_x1, second_y1, second_x2, second_y2 = _corners(second)
    intersection_width = max(0.0, min(first_x2, second_x2) - max(first_x1, second_x1))
    intersection_height = max(0.0, min(first_y2, second_y2) - max(first_y1, second_y1))
    intersection = intersection_width * intersection_height
    union = first.width * first.height + second.width * second.height - intersection
    return intersection / union if union > 0 else 0.0


def remap_annotation_lines(
    lines: Iterable[str],
    class_names: Mapping[int, str],
    accepted_names: set[str],
    *,
    source: str = "<annotation>",
    duplicate_iou: float = 0.98,
    skip_invalid: bool = False,
) -> tuple[list[str], RemapStats]:
    """Map selected human labels to class zero and remove near-duplicate boxes."""

    normalized_names = {name.strip().casefold() for name in accepted_names}
    kept: list[YoloBox] = []
    stats = RemapStats()

    for line_number, raw_line in enumerate(lines, start=1):
        if not raw_line.strip():
            continue
        try:
            box = parse_yolo_detection_or_polygon_line(
                raw_line,
                source=source,
                line_number=line_number,
            )
        except DatasetError:
            if not skip_invalid:
                raise
            stats.invalid_boxes_removed += 1
            continue
        stats.source_boxes += 1
        if box.class_id not in class_names:
            raise DatasetError(
                f"{source}:{line_number}: class id {box.class_id} is missing from dataset names"
            )
        source_name = class_names[box.class_id].strip().casefold()
        if source_name not in normalized_names:
            stats.ignored_boxes += 1
            continue
        if any(box_iou(box, existing) >= duplicate_iou for existing in kept):
            stats.duplicate_mapped_boxes += 1
            continue
        kept.append(box)
        stats.mapped_boxes += 1

    return [box.canonical_line(class_id=0) for box in kept], stats


def sha256_file(path: Path, *, chunk_size: int = 1024 * 1024) -> str:
    """Hash a file without loading it fully into memory."""

    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(chunk_size), b""):
            digest.update(chunk)
    return digest.hexdigest()


def perceptual_dhash(path: Path) -> int | None:
    """Return a 64-bit difference hash, or None when an image is unreadable."""

    try:
        from PIL import Image
    except ModuleNotFoundError as exc:
        raise DatasetError("Pillow is required for near-duplicate image checks") from exc
    try:
        with Image.open(path) as image:
            pixels = list(image.convert("L").resize((9, 8)).getdata())
    except (OSError, ValueError):
        return None
    value = 0
    for row in range(8):
        offset = row * 9
        for column in range(8):
            value = (value << 1) | int(pixels[offset + column] > pixels[offset + column + 1])
    return value


def hash_hamming_distance(first: int, second: int) -> int:
    """Return differing bits between two 64-bit perceptual hashes."""

    return (first ^ second).bit_count()


def normalize_class_names(raw_names: Any, *, source: Path) -> dict[int, str]:
    """Normalize Ultralytics list/dict class-name forms."""

    if isinstance(raw_names, list):
        return {index: str(name) for index, name in enumerate(raw_names)}
    if isinstance(raw_names, dict):
        try:
            return {int(index): str(name) for index, name in raw_names.items()}
        except (TypeError, ValueError) as exc:
            raise DatasetError(f"Invalid class-name keys in {source}") from exc
    raise DatasetError(f"Dataset YAML must define names as a list or mapping: {source}")


def infer_label_path(image_path: Path) -> Path:
    """Infer the corresponding YOLO label path from an image path."""

    parts = list(image_path.parts)
    image_indexes = [index for index, part in enumerate(parts) if part.casefold() == "images"]
    if image_indexes:
        parts[image_indexes[-1]] = "labels"
        return Path(*parts).with_suffix(".txt")
    return image_path.parent.parent / "labels" / image_path.with_suffix(".txt").name


def _resolve_split_value(dataset: Mapping[str, Any], split: str) -> Any:
    for alias in SPLIT_ALIASES[split]:
        if alias in dataset:
            return dataset[alias]
    return None


def _resolve_entry(entry: str, *, dataset_base: Path, yaml_parent: Path) -> Path:
    path = Path(entry).expanduser()
    if path.is_absolute():
        return path
    first_candidate = (dataset_base / path).resolve()
    if first_candidate.exists():
        return first_candidate
    yaml_candidate = (yaml_parent / path).resolve()
    if yaml_candidate.exists():
        return yaml_candidate

    # Roboflow ZIP exports commonly place data.yaml beside train/valid/test while
    # writing split values such as "../train/images". Preserve the provider YAML
    # for provenance, but recognize that self-contained archive layout when the
    # literal parent-relative path does not exist.
    parts = list(path.parts)
    while parts and parts[0] == "..":
        parts.pop(0)
    if parts:
        archive_candidate = yaml_parent.joinpath(*parts).resolve()
        if archive_candidate.exists():
            return archive_candidate
    return yaml_candidate


def _images_from_path(path: Path) -> list[Path]:
    if path.is_dir():
        return sorted(
            candidate
            for candidate in path.rglob("*")
            if candidate.is_file() and candidate.suffix.casefold() in IMAGE_SUFFIXES
        )
    if path.is_file() and path.suffix.casefold() == ".txt":
        images: list[Path] = []
        for line in path.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            candidate = Path(line.strip())
            if not candidate.is_absolute():
                candidate = (path.parent / candidate).resolve()
            images.append(candidate)
        return images
    if path.is_file() and path.suffix.casefold() in IMAGE_SUFFIXES:
        return [path]
    raise DatasetError(f"Dataset split path is missing or unsupported: {path}")


def collect_split_images(dataset_yaml: Path, dataset: Mapping[str, Any], split: str) -> list[Path]:
    """Resolve all images for one Ultralytics dataset split."""

    raw_value = _resolve_split_value(dataset, split)
    if raw_value is None:
        return []
    yaml_parent = dataset_yaml.parent.resolve()
    raw_root = Path(str(dataset.get("path", "."))).expanduser()
    dataset_base = raw_root if raw_root.is_absolute() else (yaml_parent / raw_root).resolve()
    entries: Sequence[Any] = raw_value if isinstance(raw_value, list) else [raw_value]
    images: list[Path] = []
    for entry in entries:
        resolved = _resolve_entry(str(entry), dataset_base=dataset_base, yaml_parent=yaml_parent)
        images.extend(_images_from_path(resolved))
    return sorted(set(images))


def _verify_image(path: Path) -> None:
    try:
        from PIL import Image
    except ModuleNotFoundError as exc:
        raise DatasetError("Pillow is required to verify dataset images") from exc
    try:
        with Image.open(path) as image:
            image.verify()
    except (OSError, ValueError) as exc:
        raise DatasetError(f"Corrupt or unsupported image: {path}") from exc


def _resolve_project_path(raw_path: str, *, project_root: Path) -> Path:
    path = Path(raw_path).expanduser()
    return path if path.is_absolute() else (project_root / path).resolve()


def _source_dataset_yaml(source: Mapping[str, Any], *, project_root: Path) -> Path:
    root = _resolve_project_path(str(source["root"]), project_root=project_root)
    raw_yaml = Path(str(source.get("dataset_yaml", "data.yaml")))
    return raw_yaml if raw_yaml.is_absolute() else (root / raw_yaml).resolve()


def _validate_source_manifest(source: Mapping[str, Any], *, allow_unaudited: bool) -> None:
    required = ("id", "root", "dataset_yaml", "version", "source_url", "licence", "person_labels")
    missing = [key for key in required if not source.get(key)]
    if missing:
        raise DatasetError(f"Dataset source is missing required values {missing}: {source.get('id')}")
    audit = source.get("representative_sample_audit", {})
    if not isinstance(audit, dict) or not audit.get("completed"):
        if not allow_unaudited:
            raise DatasetError(
                f"{source['id']}: representative sample audit is incomplete. "
                "Review the downloaded annotations, record the reviewer/date, then rerun. "
                "Use --allow-unaudited only for a non-evidence pipeline smoke test."
            )
    if not allow_unaudited and (
        audit.get("outcome") != "pass" or int(audit.get("issues_found", -1)) != 0
    ):
        raise DatasetError(
            f"{source['id']}: audit outcome is not a zero-issue pass. "
            "Correct or explicitly exclude affected raw annotations, regenerate contact "
            "sheets, and repeat the audit before evidence preparation."
        )


def _scan_records(
    sources: Sequence[Mapping[str, Any]],
    *,
    project_root: Path,
    allow_unaudited: bool,
    allow_cross_split_duplicates: bool,
    allow_cross_split_near_duplicates: bool,
    near_duplicate_hamming_threshold: int,
) -> tuple[list[ImageRecord], dict[str, dict[int, str]], list[dict[str, Any]]]:
    records: list[ImageRecord] = []
    source_names: dict[str, dict[int, str]] = {}
    source_summaries: list[dict[str, Any]] = []
    hashes: dict[str, ImageRecord] = {}
    perceptual_buckets: dict[tuple[int, int], list[ImageRecord]] = {}

    for source in sources:
        _validate_source_manifest(source, allow_unaudited=allow_unaudited)
        source_id = str(source["id"])
        dataset_yaml = _source_dataset_yaml(source, project_root=project_root)
        dataset = load_yaml(dataset_yaml)
        class_names = normalize_class_names(dataset.get("names"), source=dataset_yaml)
        source_names[source_id] = class_names
        expected_names = {str(name).strip().casefold() for name in source["person_labels"]}
        available_names = {name.strip().casefold() for name in class_names.values()}
        absent = sorted(expected_names - available_names)
        if absent:
            raise DatasetError(
                f"{source_id}: configured person labels are absent from {dataset_yaml}: {absent}"
            )

        counts: dict[str, int] = {}
        for split in ("train", "val", "test"):
            split_images = collect_split_images(dataset_yaml, dataset, split)
            counts[split] = len(split_images)
            for image_path in split_images:
                if not image_path.exists():
                    raise DatasetError(f"Dataset image is missing: {image_path}")
                digest = sha256_file(image_path)
                difference_hash = perceptual_dhash(image_path)
                record = ImageRecord(
                    source_id=source_id,
                    split=split,
                    source_image=image_path,
                    source_label=infer_label_path(image_path),
                    sha256=digest,
                    perceptual_dhash=difference_hash,
                )
                previous = hashes.get(digest)
                if previous is not None:
                    if previous.split != split and not allow_cross_split_duplicates:
                        raise DatasetError(
                            "Identical-image split leakage detected: "
                            f"{previous.source_image} ({previous.split}) and "
                            f"{image_path} ({split}), sha256={digest}"
                        )
                    continue
                if difference_hash is not None:
                    possible_near_duplicates: dict[Path, ImageRecord] = {}
                    for segment_index in range(4):
                        segment = (difference_hash >> (segment_index * 16)) & 0xFFFF
                        for candidate in perceptual_buckets.get((segment_index, segment), []):
                            possible_near_duplicates[candidate.source_image] = candidate
                    for candidate in possible_near_duplicates.values():
                        if (
                            candidate.split != split
                            and candidate.perceptual_dhash is not None
                            and hash_hamming_distance(
                                difference_hash,
                                candidate.perceptual_dhash,
                            )
                            <= near_duplicate_hamming_threshold
                            and not allow_cross_split_near_duplicates
                        ):
                            raise DatasetError(
                                "Perceptual near-duplicate split leakage detected: "
                                f"{candidate.source_image} ({candidate.split}) and "
                                f"{image_path} ({split}); dHash distance "
                                f"<= {near_duplicate_hamming_threshold}"
                            )
                hashes[digest] = record
                records.append(record)
                if difference_hash is not None:
                    for segment_index in range(4):
                        segment = (difference_hash >> (segment_index * 16)) & 0xFFFF
                        perceptual_buckets.setdefault((segment_index, segment), []).append(record)

        source_summaries.append(
            {
                "id": source_id,
                "version": source["version"],
                "source_url": source["source_url"],
                "licence": source["licence"],
                "citation": source.get("citation"),
                "person_labels": list(source["person_labels"]),
                "representative_sample_audit": source.get("representative_sample_audit"),
                "provider_split_image_counts": counts,
                "dataset_yaml": str(dataset_yaml),
            }
        )

    return records, source_names, source_summaries


def _write_dataset_yaml(storage_root: Path, final_output_root: Path) -> Path:
    parser = require_yaml()
    dataset_yaml = storage_root / "dataset.yaml"
    payload = {
        "path": str(final_output_root.resolve()),
        "train": "images/train",
        "val": "images/val",
        "test": "images/test",
        "names": {0: "person"},
    }
    dataset_yaml.write_text(parser.safe_dump(payload, sort_keys=False), encoding="utf-8")
    portable_payload = {
        **payload,
        "path": ".",
    }
    (storage_root / "dataset_portable.yaml").write_text(
        "# Evidence copy. Regenerate dataset.yaml before training in a new location.\n"
        + parser.safe_dump(portable_payload, sort_keys=False),
        encoding="utf-8",
    )
    return dataset_yaml


def _copy_records(
    records: Sequence[ImageRecord],
    source_names: Mapping[str, Mapping[int, str]],
    source_configs: Mapping[str, Mapping[str, Any]],
    *,
    output_root: Path,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    split_stats: dict[str, dict[str, int]] = {
        split: {
            "images": 0,
            "negative_images": 0,
            "mapped_boxes": 0,
            "ignored_boxes": 0,
            "duplicate_mapped_boxes": 0,
            "invalid_boxes_removed": 0,
            "corrupt_images_removed": 0,
            "missing_source_label_files_removed": 0,
        }
        for split in ("train", "val", "test")
    }
    prepared_rows: list[dict[str, Any]] = []

    for record in records:
        try:
            _verify_image(record.source_image)
        except DatasetError:
            split_stats[record.split]["corrupt_images_removed"] += 1
            continue
        source_config = source_configs[record.source_id]
        accepted_names = {str(name) for name in source_config["person_labels"]}
        if record.source_label.exists():
            raw_lines = record.source_label.read_text(encoding="utf-8").splitlines()
        else:
            split_stats[record.split]["missing_source_label_files_removed"] += 1
            continue
        remapped_lines, remap_stats = remap_annotation_lines(
            raw_lines,
            source_names[record.source_id],
            accepted_names,
            source=str(record.source_label),
            skip_invalid=True,
        )

        safe_source_id = "".join(
            character if character.isalnum() or character in "-_" else "_"
            for character in record.source_id
        )
        destination_stem = f"{safe_source_id}__{record.sha256[:16]}"
        destination_image = (
            output_root / "images" / record.split / f"{destination_stem}{record.source_image.suffix.lower()}"
        )
        destination_label = output_root / "labels" / record.split / f"{destination_stem}.txt"
        destination_image.parent.mkdir(parents=True, exist_ok=True)
        destination_label.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(record.source_image, destination_image)
        label_text = "\n".join(remapped_lines)
        destination_label.write_text(f"{label_text}\n" if label_text else "", encoding="utf-8")

        stats = split_stats[record.split]
        stats["images"] += 1
        stats["mapped_boxes"] += remap_stats.mapped_boxes
        stats["ignored_boxes"] += remap_stats.ignored_boxes
        stats["duplicate_mapped_boxes"] += remap_stats.duplicate_mapped_boxes
        stats["invalid_boxes_removed"] += remap_stats.invalid_boxes_removed
        if not remapped_lines:
            stats["negative_images"] += 1

        prepared_rows.append(
            {
                "split": record.split,
                "prepared_image": str(destination_image.relative_to(output_root)),
                "image_sha256": record.sha256,
                "perceptual_dhash": (
                    f"{record.perceptual_dhash:016x}"
                    if record.perceptual_dhash is not None
                    else ""
                ),
                "prepared_label": str(destination_label.relative_to(output_root)),
                "label_sha256": sha256_file(destination_label),
                "source_id": record.source_id,
                "source_image": str(record.source_image),
                "person_targets": remap_stats.mapped_boxes,
            }
        )

    return split_stats, prepared_rows


def _write_file_manifest(
    output_root: Path,
    rows: Sequence[Mapping[str, Any]],
    *,
    filename: str,
) -> Path:
    path = output_root / filename
    fieldnames = (
        "split",
        "prepared_image",
        "image_sha256",
        "perceptual_dhash",
        "prepared_label",
        "label_sha256",
        "source_id",
        "source_image",
        "person_targets",
    )
    with path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(rows)
    return path


def prepare_person_dataset(
    manifest_path: Path,
    output_root: Path,
    *,
    project_root: Path,
    allow_unaudited: bool = False,
    allow_cross_split_duplicates: bool = False,
    allow_cross_split_near_duplicates: bool = False,
    near_duplicate_hamming_threshold: int = 2,
) -> dict[str, Any]:
    """Prepare a one-class public person dataset and freeze its test manifest."""

    manifest_path = manifest_path.resolve()
    output_root = output_root.resolve()
    project_root = project_root.resolve()
    manifest = load_yaml(manifest_path)
    if manifest.get("schema_version") != 1:
        raise DatasetError("Unsupported dataset manifest schema_version")
    if str(manifest.get("target_class", "")).casefold() != "person":
        raise DatasetError("The first prototype manifest must target only the person class")
    sources = manifest.get("sources")
    if not isinstance(sources, list) or not sources:
        raise DatasetError("Dataset manifest must contain at least one source")
    label_mapping_path = project_root / "config/label_mapping.yaml"
    label_mapping = load_yaml(label_mapping_path)
    target_mapping = label_mapping.get("target", {})
    if target_mapping.get("id") != 0 or str(target_mapping.get("name", "")).casefold() != "person":
        raise DatasetError(f"Invalid authoritative target mapping: {label_mapping_path}")
    authoritative_labels = {
        str(name).strip().casefold()
        for name in label_mapping.get("accepted_source_labels", [])
    }
    if not authoritative_labels:
        raise DatasetError(f"No accepted_source_labels in {label_mapping_path}")
    for source in sources:
        configured_labels = {
            str(name).strip().casefold() for name in source.get("person_labels", [])
        }
        unexpected = configured_labels - authoritative_labels
        if unexpected:
            raise DatasetError(
                f"{source.get('id')}: source mapping drifts from {label_mapping_path}: "
                f"{sorted(unexpected)}"
            )
    if output_root.exists():
        raise DatasetError(
            f"Output already exists and will not be overwritten: {output_root}. "
            "Use a new dataset id or move the existing evidence directory."
        )
    output_root.parent.mkdir(parents=True, exist_ok=True)

    records, source_names, source_summaries = _scan_records(
        sources,
        project_root=project_root,
        allow_unaudited=allow_unaudited,
        allow_cross_split_duplicates=allow_cross_split_duplicates,
        allow_cross_split_near_duplicates=allow_cross_split_near_duplicates,
        near_duplicate_hamming_threshold=near_duplicate_hamming_threshold,
    )
    if not records:
        raise DatasetError("No images were found in the configured public datasets")
    source_configs = {str(source["id"]): source for source in sources}

    temporary_path = Path(
        tempfile.mkdtemp(prefix=f".{output_root.name}.", dir=str(output_root.parent))
    )
    try:
        split_stats, prepared_rows = _copy_records(
            records,
            source_names,
            source_configs,
            output_root=temporary_path,
        )
        empty_splits = [split for split, stats in split_stats.items() if stats["images"] == 0]
        if empty_splits:
            raise DatasetError(f"Prepared dataset has empty required splits: {empty_splits}")
        if split_stats["train"]["mapped_boxes"] == 0:
            raise DatasetError("Prepared training split contains no mapped person boxes")
        if split_stats["test"]["mapped_boxes"] == 0:
            raise DatasetError("Frozen test split contains no mapped person boxes")

        _write_dataset_yaml(temporary_path, output_root)
        prepared_files_manifest = _write_file_manifest(
            temporary_path,
            prepared_rows,
            filename="prepared_files_manifest.csv",
        )
        test_rows = [row for row in prepared_rows if row["split"] == "test"]
        frozen_test_manifest = _write_file_manifest(
            temporary_path,
            test_rows,
            filename="frozen_test_manifest.csv",
        )
        observed_split_ratio = {
            split: split_stats[split]["images"]
            / sum(details["images"] for details in split_stats.values())
            for split in ("train", "val", "test")
        }
        target_split_ratio = manifest.get("split_policy", {}).get("target_ratio", {})
        report = {
            "schema_version": 1,
            "dataset_id": manifest.get("dataset_id"),
            "generated_at_utc": datetime.now(timezone.utc).isoformat(),
            "target_class": {"id": 0, "name": "person"},
            "preparation": {
                "preserved_provider_splits": True,
                "identical_image_cross_split_check": "passed",
                "perceptual_near_duplicate_cross_split_check": (
                    "allowed"
                    if allow_cross_split_near_duplicates
                    else f"passed at dHash Hamming distance <= {near_duplicate_hamming_threshold}"
                ),
                "allow_unaudited": allow_unaudited,
                "allow_cross_split_duplicates": allow_cross_split_duplicates,
                "allow_cross_split_near_duplicates": allow_cross_split_near_duplicates,
            },
            "split_stats": split_stats,
            "target_split_ratio": target_split_ratio,
            "observed_split_ratio": observed_split_ratio,
            "split_ratio_absolute_deviation": {
                split: abs(
                    observed_split_ratio[split]
                    - float(target_split_ratio.get(split, observed_split_ratio[split]))
                )
                for split in ("train", "val", "test")
            },
            "sources": source_summaries,
            "prepared_files": {
                "rows": len(prepared_rows),
                "manifest": "prepared_files_manifest.csv",
                "sha256": sha256_file(prepared_files_manifest),
            },
            "frozen_test": {
                "images": len(test_rows),
                "targets": sum(int(row["person_targets"]) for row in test_rows),
                "manifest": "frozen_test_manifest.csv",
                "sha256": sha256_file(frozen_test_manifest),
            },
        }
        (temporary_path / "dataset_manifest.json").write_text(
            json.dumps(report, indent=2, default=_json_default) + "\n",
            encoding="utf-8",
        )
        shutil.copy2(manifest_path, temporary_path / "source_manifest.yaml")
        if label_mapping_path.exists():
            shutil.copy2(label_mapping_path, temporary_path / "label_mapping.yaml")
        dataset_licences = project_root / "docs/model_training/DATASET_LICENCES.md"
        if dataset_licences.exists():
            shutil.copy2(dataset_licences, temporary_path / "DATASET_LICENCES.md")
        temporary_path.replace(output_root)
        return report
    except Exception:
        shutil.rmtree(temporary_path, ignore_errors=True)
        raise


def report_as_json(report: Mapping[str, Any]) -> str:
    """Return a stable display representation for CLI output."""

    return json.dumps(report, indent=2, sort_keys=True, default=_json_default)


def remap_stats_as_dict(stats: RemapStats) -> dict[str, int]:
    """Expose dataclass counts without requiring callers to import dataclasses."""

    return asdict(stats)
