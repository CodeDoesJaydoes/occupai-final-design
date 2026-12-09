"""Development-only detection workflow. Final-test pixels/labels are never inputs.

This is an accidental-leakage guard, not an OS access-control sandbox. Use a fresh
hosted runtime, upload only this source package and development data, and keep
Drive unmounted while gradients run. Final evaluation belongs in another runtime.
"""
from __future__ import annotations

import csv
import hashlib
import json
import math
import random
import shutil
import statistics
import subprocess
import sys
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path

from .runtime_policy import require_colab_cuda
from .strict_revision import dhash, dump, iou, read_rgb, score_frames, sha256, stratum
from .revision_sources import download
from .perceptual_index import NearHashIndex

NAMES = {0: "person", 1: "dining table", 2: "chair"}
EXCLUSIONS = Path(__file__).resolve().parents[3] / "config/datasets/previous_public_exclusions_v3.json"
FIELDS = ("image", "label", "split", "group_id", "source_id", "provenance", "licence",
          "scenario", "reviewer", "label_complete", "group_verified")


def read_boxes(path: Path) -> list[dict]:
    rows = []
    for line_number, line in enumerate(path.read_text().splitlines(), 1):
        if not line.strip():
            continue
        values = line.split()
        if len(values) != 5 or values[0] not in {"0", "1", "2"}:
            raise ValueError(f"{path}:{line_number}: expected class 0/1/2 and four coordinates")
        coordinates = list(map(float, values[1:]))
        x, y, w, h = coordinates
        if not all(math.isfinite(v) for v in coordinates) or min(w, h) <= 0:
            raise ValueError(f"{path}:{line_number}: invalid box")
        if min(x-w/2, y-h/2) < -1e-6 or max(x+w/2, y+h/2) > 1+1e-6:
            raise ValueError(f"{path}:{line_number}: box outside image")
        row = {"class_id": int(values[0]), "box": coordinates}
        if row in rows:
            raise ValueError(f"{path}:{line_number}: duplicate annotation")
        rows.append(row)
    return rows


def below(root: Path, relative: str) -> Path:
    value = Path(relative)
    if value.is_absolute() or ".." in value.parts:
        raise ValueError("Development paths must be relative and contained")
    path = (root / value).resolve()
    if not path.is_relative_to(root.resolve()):
        raise ValueError("Development path escapes root (including symlink)")
    if {"test", "final_test", "heldout", "holdout"} & set(value.parts):
        raise ValueError("A test path cannot enter development")
    return path


def audit_development(manifest: Path, *, reviewed: bool = True) -> dict:
    with manifest.open(newline="") as stream:
        reader = csv.DictReader(stream)
        if set(FIELDS) - set(reader.fieldnames or []):
            raise ValueError("Missing development manifest fields")
        rows = list(reader)
    if not rows:
        raise ValueError("Empty development manifest")
    # Reject reserved rows BEFORE opening any image or label.
    if any(r["split"] not in {"train", "val"} for r in rows):
        raise ValueError("Development manifest accepts train/val only; test rows are forbidden")
    excluded = json.loads(EXCLUSIONS.read_text())
    groups, hashes, records = {}, {}, []
    perceptual = NearHashIndex()
    perceptual_splits = {}
    stats = defaultdict(Counter)
    for row in rows:
        if any(not row[k].strip() for k in ("group_id", "source_id", "provenance", "licence", "scenario")):
            raise ValueError("Incomplete source/rights/group provenance")
        if reviewed and (not row["reviewer"].strip() or row["label_complete"] != "yes"
                         or row["group_verified"] != "yes"):
            raise ValueError("Complete visual annotation and scene-group review before training")
        identity = row["group_id"]
        if identity in groups and groups[identity] != row["split"]:
            raise ValueError("Recording/scene group crosses development splits")
        groups[identity] = row["split"]
        if row["label"] != str(Path(row["image"]).with_suffix(".txt")).replace("images/", "labels/", 1) or not row["image"].startswith("images/" + row["split"] + "/"):
            raise ValueError("Use paired images/<split>/... and labels/<split>/... paths")
        image_path = below(manifest.parent, row["image"])
        label_path = below(manifest.parent, row["label"])
        image, boxes = read_rgb(image_path), read_boxes(label_path)
        pixel_hash = hashlib.sha256(str(image.size).encode() + image.tobytes()).hexdigest()
        if pixel_hash in excluded["pixel_sha256"]:
            raise ValueError("Image overlaps earlier public experiment exclusions")
        if pixel_hash in hashes:
            raise ValueError("Duplicate decoded image in development data")
        hashes[pixel_hash] = row["image"]
        fingerprint = dhash(image)
        if any((old ^ fingerprint).bit_count() <= 2 for old in excluded["dhash"]):
            raise ValueError("Near-duplicate of earlier public material; review/exclude")
        if any(perceptual_splits[identity] != row["split"] for identity in perceptual.nearby(fingerprint)):
            raise ValueError("Cross-split near-duplicate candidate; regroup/exclude before training")
        identity = len(records)
        perceptual.add(identity, fingerprint)
        perceptual_splits[identity] = row["split"]
        people = sum(b["class_id"] == 0 for b in boxes)
        stats[row["split"]]["images"] += 1
        stats[row["split"]]["person_empty"] += people == 0
        stats[row["split"]]["count_" + stratum(people)] += 1
        for b in boxes:
            stats[row["split"]][NAMES[b["class_id"]]] += 1
        records.append({**row, "image_sha256": sha256(image_path), "label_sha256": sha256(label_path),
                        "pixel_sha256": pixel_hash, "dhash": fingerprint, "people": people})
    for split in ("train", "val"):
        if not all(stats[split][name] for name in NAMES.values()) or not stats[split]["person_empty"]:
            raise ValueError(f"{split} needs each detection class and verified person-empty backgrounds")
    return {"schema_version": 3, "role": "development_only", "reviewed": reviewed,
            "names": NAMES, "manifest_sha256": sha256(manifest), "exclusions_sha256": sha256(EXCLUSIONS), "records": records,
            "stats": dict(stats), "limitations": ["Perceptual hashes cannot prove session independence",
            "COCO replay is not independent of COCO-pretrained weights",
            "Chair boxes do not label seat occupancy or availability"]}


def prepare_development(manifest: Path, output: Path) -> dict:
    report = audit_development(manifest)
    if output.exists():
        raise ValueError("Preserve existing prepared data; choose a new version")
    output.mkdir(parents=True)
    try:
        for row in report["records"]:
            for key in ("image", "label"):
                destination = output / row[key]
                destination.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(below(manifest.parent, row[key]), destination)
        shutil.copyfile(manifest, output / "manifest.csv")
        for split in ("train", "val"):
            listing = output / (split + ".txt")
            listing.write_text("".join("./" + r["image"] + "\n" for r in report["records"] if r["split"] == split))
        yaml = {"path": str(output.resolve()), "names": NAMES, "train": "train.txt", "val": "val.txt"}
        # JSON is valid YAML. Explicit image lists avoid directory/split fallbacks.
        dump(output / "dataset.yaml", yaml)
        report["dataset_sha256"] = sha256(output / "dataset.yaml")
        dump(output / "audit.json", report)
        verify_development(output)
    except Exception:
        shutil.rmtree(output)
        raise
    return report


def verify_development(data: Path) -> dict:
    report = json.loads((data / "audit.json").read_text())
    if report.get("role") != "development_only" or report.get("schema_version") != 3 or not report.get("reviewed"):
        raise ValueError("Reviewed development-only version 3 data required")
    if sha256(data / "manifest.csv") != report["manifest_sha256"]:
        raise ValueError("Manifest changed")
    if sha256(data / "dataset.yaml") != report["dataset_sha256"]:
        raise ValueError("Dataset configuration changed")
    if sha256(EXCLUSIONS) != report["exclusions_sha256"]:
        raise ValueError("Exclusion registry changed after data freeze")
    configuration = json.loads((data / "dataset.yaml").read_text())
    expected = {"path": str(data.resolve()), "names": {str(k): v for k, v in NAMES.items()},
                "train": "train.txt", "val": "val.txt"}
    if configuration != expected or any(r["split"] not in {"train", "val"} for r in report["records"]):
        raise ValueError("Training configuration contains non-development data")
    allowed = {"manifest.csv", "dataset.yaml", "audit.json", "train.txt", "val.txt"}
    for split in ("train", "val"):
        expected_listing = "".join("./" + r["image"] + "\n" for r in report["records"] if r["split"] == split)
        if (data / (split + ".txt")).read_text() != expected_listing:
            raise ValueError("Image membership list changed")
    for row in report["records"]:
        for key in ("image", "label"):
            path = below(data, row[key])
            if sha256(path) != row[key + "_sha256"]:
                raise ValueError("Frozen development file changed")
            allowed.add(row[key])
        read_boxes(below(data, row["label"]))
    actual = {str(p.relative_to(data)) for p in data.rglob("*") if p.is_file()}
    if actual != allowed:
        raise ValueError("Unmanifested/missing file in development package (possible test data)")
    return report


def require_isolated_runtime() -> None:
    require_colab_cuda("0")
    if Path("/content/drive/MyDrive").exists():
        raise RuntimeError("Unmount Drive before training; only staged development files may be loaded")


def train(data: Path, config_path: Path, weights: Path, output: Path) -> dict:
    require_isolated_runtime()
    audit = verify_development(data)
    config = json.loads(config_path.read_text())
    if config.get("schema_version") != 3 or config.get("task") != "restaurant_detection":
        raise ValueError("Version 3 restaurant detection configuration required")
    if output.exists():
        raise ValueError("Existing run preserved; use a new version or explicit verified recovery")
    import ultralytics
    if ultralytics.__version__ != config["ultralytics"]:
        raise ValueError("Pinned Ultralytics version required")
    import torch
    from ultralytics import YOLO
    model = YOLO(str(weights))
    output.mkdir(parents=True)
    request = {"config": config, "config_sha256": sha256(config_path), "audit_sha256": sha256(data / "audit.json"),
               "source_weight_sha256": sha256(weights), "started_utc": datetime.now(timezone.utc).isoformat(),
               "gpu": torch.cuda.get_device_name(0), "torch": torch.__version__, "cuda": torch.version.cuda,
               "ultralytics": ultralytics.__version__, "drive_mounted": False, "stats": audit["stats"]}
    dump(output / "request.json", request)
    with (output / "environment.txt").open("x") as stream:
        subprocess.run([sys.executable, "-m", "pip", "freeze"], stdout=stream, check=True)
    def persist(trainer):
        require_isolated_runtime()
        if trainer.best.exists() or trainer.last.exists():
            dump(output / "checkpoints.json", {p.name: sha256(p) for p in (trainer.best, trainer.last) if p.exists()})
    model.add_callback("on_train_epoch_end", lambda trainer: require_isolated_runtime())
    model.add_callback("on_model_save", persist)
    model.train(data=str(data / "dataset.yaml"), device=0, seed=config["seed"],
                project=str(output), name="candidate", exist_ok=False, **config["train"])
    for split in ("train", "val"):
        cache = data / "labels" / (split + ".cache")
        if cache.exists():
            destination = output / "generated_label_caches" / cache.name
            destination.parent.mkdir(exist_ok=True)
            shutil.move(str(cache), destination)
    verify_development(data)
    dump(output / "checkpoints.json", {p.name: sha256(p) for p in
        (output / "candidate/weights/best.pt", output / "candidate/weights/last.pt") if p.exists()})
    return request


def evaluate_validation(data: Path, weights: Path, config_path: Path, output: Path) -> dict:
    """No split argument: this entry point cannot run a test evaluation."""
    require_isolated_runtime()
    report = verify_development(data)
    if output.exists():
        raise ValueError("Preserve prior validation evidence")
    import ultralytics
    config = json.loads(config_path.read_text())
    if ultralytics.__version__ != config["ultralytics"]:
        raise ValueError("Pinned Ultralytics version required")
    from ultralytics import YOLO
    model = YOLO(str(weights))
    mapping = {v: int(k) for k, v in model.names.items()}
    if set(NAMES.values()) - set(mapping):
        raise ValueError("Checkpoint must supply person, dining table and chair")
    frames = {name: [] for name in NAMES.values()}
    for row in report["records"]:
        if row["split"] != "val":
            continue
        targets = read_boxes(below(data, row["label"]))
        prediction = model.predict(str(below(data, row["image"])), imgsz=config["train"]["imgsz"],
             device=0, conf=min(config["evaluation"]["confidence_grid"]), iou=0.6,
             classes=list(mapping[name] for name in NAMES.values()), max_det=100, verbose=False)[0]
        predicted = []
        if prediction.boxes is not None:
            for box, cls, confidence in zip(prediction.boxes.xywhn.cpu().tolist(),
                 prediction.boxes.cls.cpu().tolist(), prediction.boxes.conf.cpu().tolist(), strict=True):
                predicted.append({"name": model.names[int(cls)], "box": box, "confidence": confidence})
        for class_id, name in NAMES.items():
            frames[name].append({"image": row["image"], "group_id": row["group_id"],
                "targets": [b["box"] for b in targets if b["class_id"] == class_id],
                "predictions": [p for p in predicted if p["name"] == name]})
    scores = {name: [score_frames(rows, threshold) for threshold in config["evaluation"]["confidence_grid"]]
              for name, rows in frames.items()}
    counts = Counter(stratum(len(row["targets"])) for row in frames["person"])
    missing = {s: counts[s] for s in config["evaluation"]["required_count_strata"]
               if counts[s] < config["evaluation"]["minimum_frames_per_stratum"]}
    eligible = [s for s in scores["person"] if s["recall_iou50"] >= config["evaluation"]["minimum_validation_recall"]]
    choice = min(eligible, key=lambda s: (s["strata"]["all"]["mae"], -s["strata"]["all"]["exact_accuracy"],
                 -s["recall_iou50"])) if eligible and not missing else None
    result = {"role": "validation_only", "checkpoint_sha256": sha256(weights), "audit_sha256": sha256(data / "audit.json"),
        "config_sha256": sha256(config_path), "scores": scores, "undercovered_strata": missing,
        "selected_person_confidence": choice["confidence"] if choice else None,
        "camera_R5_validation_screen_pass": bool(choice and choice["strata"]["all"]["mae"] <= 0.5
                                                  and choice["strata"]["all"]["exact_accuracy"] >= 0.85),
        "final_acceptance": False, "seat_availability_evaluated": False,
        "limitation": "Public validation is development screening; no final camera or seat claim"}
    dump(output / "metrics.json", result)
    dump(output / "predictions.json", frames)
    return result


def coco_development(annotation: Path, output: Path, *, train_per_stratum: int = 100,
                     val_per_stratum: int = 30, seed: int = 20261013) -> dict:
    """Official train2017 replay only; create no test split or fake occupancy labels."""
    require_isolated_runtime()
    if output.exists():
        raise ValueError("Use a new public-source directory")
    raw = json.loads(annotation.read_text())
    class_ids = {c["id"]: k for c in raw["categories"] for k, name in NAMES.items() if c["name"] == name}
    if set(class_ids.values()) != set(NAMES):
        raise ValueError("Source detection classes incomplete")
    by_image = defaultdict(list)
    for a in raw["annotations"]:
        if a["category_id"] in class_ids:
            by_image[a["image_id"]].append(a)
    pools = defaultdict(list)
    exclusions = json.loads(EXCLUSIONS.read_text())
    excluded_ids = set(exclusions["coco_image_ids"])
    for image in raw["images"]:
        if image["id"] in excluded_ids:
            continue
        targets = by_image[image["id"]]
        if not targets or any(a.get("iscrowd", 0) or a.get("ignore", 0) for a in targets):
            continue
        # Furniture-rich replay; presence of furniture does not prove indoor setting.
        if not any(class_ids[a["category_id"]] in {1, 2} for a in targets):
            continue
        if any(not all(math.isfinite(float(v)) for v in a["bbox"]) or min(a["bbox"][2:]) <= 0
               or min(a["bbox"][:2]) < 0 or a["bbox"][0]+a["bbox"][2] > image["width"]+1e-4
               or a["bbox"][1]+a["bbox"][3] > image["height"]+1e-4 for a in targets):
            continue
        count = sum(class_ids[a["category_id"]] == 0 for a in targets)
        pools[stratum(count)].append((image, targets))
    rng = random.Random(seed)
    for values in pools.values():
        rng.shuffle(values)
    selected = []
    for s in ("0", "1", "2", "3_5", "6_plus"):
        if len(pools[s]) < train_per_stratum + val_per_stratum:
            raise ValueError(f"Source quota not met for {s}; do not silently relax quotas")
        for split, values in (("train", pools[s][:train_per_stratum]),
                 ("val", pools[s][train_per_stratum:train_per_stratum+val_per_stratum])):
            selected.extend((split, image, targets) for image, targets in values)
    output.mkdir(parents=True)
    licences = {v["id"]: v for v in raw["licenses"]}
    rows, evidence = [], []
    for split, image, targets in selected:
        stem = f"coco_{image['id']:012d}"
        relative = f"images/{split}/{stem}.jpg"
        label = f"labels/{split}/{stem}.txt"
        download(image["coco_url"], output / relative, maximum_bytes=20_000_000)
        decoded = read_rgb(output / relative)
        if decoded.size != (image["width"], image["height"]):
            raise ValueError("Source dimensions mismatch")
        labels = []
        for a in targets:
            x,y,w,h = a["bbox"]
            labels.append(f"{class_ids[a['category_id']]} {(x+w/2)/image['width']:.9f} {(y+h/2)/image['height']:.9f} {w/image['width']:.9f} {h/image['height']:.9f}")
        (output / label).parent.mkdir(parents=True, exist_ok=True)
        (output / label).write_text("\n".join(labels)+"\n")
        read_boxes(output / label)
        licence = licences[image["license"]]
        rows.append(dict(zip(FIELDS, (relative, label, split, f"provisional-coco-image-{image['id']}",
            "coco2017_train_replay", image["coco_url"], licence["url"], "public_furniture_context", "", "no", "no"))))
        evidence.append({"image_id": image["id"], "licence": licence, "image_sha256": sha256(output/relative),
                         "annotation_ids": [a["id"] for a in targets]})
        if len(rows) % 25 == 0:
            print("SOURCE_DOWNLOAD_PROGRESS", len(rows), "/", len(selected), flush=True)
    with (output / "manifest.unreviewed.csv").open("x", newline="") as stream:
        writer = csv.DictWriter(stream, FIELDS); writer.writeheader(); writer.writerows(rows)
    result = {"schema_version": 3, "seed": seed, "train_per_stratum": train_per_stratum,
              "val_per_stratum": val_per_stratum, "annotation_sha256": sha256(annotation), "exclusions_sha256": sha256(EXCLUSIONS),
              "images": evidence, "training_ready": False, "role": "development_only",
              "status": "Visual completeness and related-scene review REQUIRED; nothing automatically certified"}
    dump(output / "source_evidence.json", result)
    print("PUBLIC_SOURCE_READY_FOR_REVIEW", len(rows), "training_ready=False", flush=True)
    return result
