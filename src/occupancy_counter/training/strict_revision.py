"""Version-two data gates and measured detector comparison; no local training."""
from __future__ import annotations

import csv
import hashlib
import io
import json
import math
import shutil
import statistics
import sys
import time
from collections import Counter, defaultdict
from pathlib import Path

from PIL import Image, ImageDraw

from .runtime_policy import require_colab_cuda

FIELDS = ("image", "label", "split", "group_id", "source_id", "provenance", "licence",
          "scenario", "reviewer", "label_complete", "negative_verified", "group_verified")


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def dump(path: Path, value: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, indent=2, sort_keys=True) + "\n")


def read_rgb(path: Path) -> Image.Image:
    with Image.open(path) as image:
        image.verify()
    with Image.open(path) as image:
        if image.getexif().get(274, 1) != 1:
            raise ValueError(f"{path}: non-upright EXIF; rotate pixels AND labels explicitly before audit")
        image.load()
        if image.width < 16 or image.height < 16:
            raise ValueError(f"{path}: image is too small")
        return image.convert("RGB")


def boxes(path: Path) -> list[list[float]]:
    """Require an explicit file even for empty background; never drop bad rows."""
    result = []
    for number, line in enumerate(path.read_text().splitlines(), 1):
        if not line.strip():
            continue
        parts = line.split()
        if len(parts) != 5 or parts[0] != "0":
            raise ValueError(f"{path}:{number}: require exactly '0 cx cy width height'")
        try:
            box = [float(value) for value in parts[1:]]
        except ValueError as error:
            raise ValueError(f"{path}:{number}: non-numeric box") from error
        x, y, w, h = box
        if not all(math.isfinite(v) for v in box) or w <= 0 or h <= 0:
            raise ValueError(f"{path}:{number}: non-finite or zero-area box")
        if min(x - w / 2, y - h / 2) < -1e-6 or max(x + w / 2, y + h / 2) > 1 + 1e-6:
            raise ValueError(f"{path}:{number}: box extends outside image")
        if box in result:
            raise ValueError(f"{path}:{number}: duplicate person box")
        result.append(box)
    return result


def dhash(image: Image.Image) -> int:
    pixels = list(image.convert("L").resize((9, 8)).getdata())
    value = 0
    for row in range(8):
        for column in range(8):
            value = (value << 1) | int(pixels[row * 9 + column] > pixels[row * 9 + column + 1])
    return value


def phone_encoding(image: Image.Image) -> Image.Image:
    """Match browser geometry and nominal JPEG quality; codec parity is an ablation.

    Browser JPEG quality 0.82 does not guarantee Pillow quality=82 byte parity.
    Actual uploaded phone frames remain the reference for final capture tests.
    """
    image = image.copy()
    longest = max(image.size)
    if longest > 1280:
        image = image.resize(tuple(max(1, round(size * 1280 / longest)) for size in image.size),
                             Image.Resampling.BILINEAR)
    buffer = io.BytesIO()
    image.save(buffer, format="JPEG", quality=82)
    buffer.seek(0)
    with Image.open(buffer) as decoded:
        return decoded.convert("RGB")


def audit(manifest: Path, *, reviewed: bool = True, decisions: Path | None = None) -> dict:
    """No automatic check certifies annotation completeness or a correct group ID."""
    manifest = manifest.resolve()
    with manifest.open(newline="") as stream:
        reader = csv.DictReader(stream)
        if set(FIELDS) - set(reader.fieldnames or []):
            raise ValueError(f"Manifest needs columns: {', '.join(FIELDS)}")
        rows = list(reader)
    if not rows:
        raise ValueError("Empty manifest")
    accepted = json.loads(decisions.read_text()) if decisions else []
    allowances = {}
    for item in accepted:
        if not item.get("reviewer") or not item.get("reason") or len(item.get("pixel_sha256", [])) != 2:
            raise ValueError("Each near-duplicate dismissal requires two pixel hashes, reviewer and reason")
        allowances[frozenset(item["pixel_sha256"])] = item
    groups, pixels, file_hashes, buckets = {}, {}, {}, defaultdict(list)
    stats, candidates, records = defaultdict(Counter), [], []
    for row in rows:
        for name in ("group_id", "source_id", "provenance", "licence", "scenario"):
            if not row[name].strip():
                raise ValueError(f"Missing {name} for {row['image']}")
        split = row["split"]
        if split not in {"train", "val", "test"}:
            raise ValueError(f"Invalid split {split}")
        group = row["group_id"]
        if group in groups and groups[group] != split:
            raise ValueError(f"Session/scene group crosses splits: {group}")
        groups[group] = split
        image_path, label_path = (manifest.parent / row[k] for k in ("image", "label"))
        image, labels = read_rgb(image_path), boxes(label_path)
        if reviewed and (not row["reviewer"].strip() or row["label_complete"] != "yes"
                         or row["group_verified"] != "yes"):
            raise ValueError(f"Human annotation/group audit is incomplete for {image_path}")
        if reviewed and not labels and row["negative_verified"] != "yes":
            raise ValueError(f"Empty label is not a verified negative: {image_path}")
        pixel_hash = hashlib.sha256(str(image.size).encode() + image.tobytes()).hexdigest()
        file_hash, perceptual = sha256(image_path), dhash(image)
        if pixel_hash in pixels or file_hash in file_hashes:
            raise ValueError(f"Exact duplicate image: {image_path}; remove duplicates before freezing")
        possible = {}
        for segment in range(4):
            for old in buckets[(segment, (perceptual >> (segment * 16)) & 65535)]:
                possible[old["image_sha256"]] = old
        for old in possible.values():
            if old["split"] != split and (perceptual ^ old["dhash"]).bit_count() <= 2:
                pair = frozenset((pixel_hash, old["pixel_sha256"]))
                candidate = {"a": old["image"], "b": row["image"],
                             "pixel_sha256": sorted(pair), "distance": (perceptual ^ old["dhash"]).bit_count()}
                candidates.append(candidate)
                if pair not in allowances:
                    raise ValueError("Unreviewed cross-split near-duplicate candidate: " + json.dumps(candidate))
        record = {**row, "image_sha256": file_hash, "label_sha256": sha256(label_path),
                  "pixel_sha256": pixel_hash, "dhash": perceptual,
                  "width": image.width, "height": image.height, "count": len(labels)}
        records.append(record)
        pixels[pixel_hash], file_hashes[file_hash] = record, record
        for segment in range(4):
            buckets[(segment, (perceptual >> (segment * 16)) & 65535)].append(record)
        stats[split]["images"] += 1
        stats[split]["people"] += len(labels)
        stats[split]["negative_images"] += int(not labels)
        stats[split][f"count_{stratum(len(labels))}"] += 1
        stats[split]["tiny_boxes_under_4px"] += sum(min(b[2] * image.width, b[3] * image.height) < 4 for b in labels)
    if not all(stats[s]["images"] and stats[s]["people"] and stats[s]["negative_images"]
               for s in ("train", "val", "test")):
        raise ValueError("All splits require positive AND verified empty images; do not silently create negatives")
    return {"schema_version": 2, "manifest_sha256": sha256(manifest), "reviewed": reviewed,
            "records": records, "stats": dict(stats), "near_duplicate_decisions": accepted,
            "near_duplicate_candidates": candidates,
            "limitations": ["dHash is a candidate screen, not proof of independence",
                            "Human completeness and session declarations must be checked against source material"]}


def prepare(manifest: Path, output: Path, decisions: Path | None = None) -> dict:
    report = audit(manifest, decisions=decisions)
    if output.exists():
        raise ValueError(f"Refusing to overwrite {output}")
    temporary = output.with_name(output.name + ".preparing")
    if temporary.exists():
        raise ValueError(f"Remove/inspect interrupted preparation {temporary} first")
    try:
        temporary.mkdir(parents=True)
        prepared = []
        for index, row in enumerate(report["records"]):
            image = read_rgb(manifest.resolve().parent / row["image"])
            relative_image = Path("images") / row["split"] / f"{index:06d}.png"
            relative_label = Path("labels") / row["split"] / f"{index:06d}.txt"
            (temporary / relative_image).parent.mkdir(parents=True, exist_ok=True)
            (temporary / relative_label).parent.mkdir(parents=True, exist_ok=True)
            image.save(temporary / relative_image)
            shutil.copyfile(manifest.resolve().parent / row["label"], temporary / relative_label)
            prepared.append({**row, "image": str(relative_image), "label": str(relative_label),
                             "prepared_image_sha256": sha256(temporary / relative_image),
                             "prepared_label_sha256": sha256(temporary / relative_label)})
        report["records"] = prepared
        report["preprocessing"] = "upright RGB PNG, original aspect ratio; YOLO letterbox inside model"
        shutil.copyfile(manifest, temporary / "source_manifest.csv")
        (temporary / "dataset.yaml").write_text(json.dumps({"path": str(output.resolve()),
          "train": "images/train", "val": "images/val", "test": "images/test", "names": {0: "person"}}))
        report["dataset_yaml_sha256"] = sha256(temporary / "dataset.yaml")
        dump(temporary / "audit.json", report)
        temporary.rename(output)
    except Exception:
        shutil.rmtree(temporary, ignore_errors=True)
        raise
    return report


def audit_sheets(manifest: Path, output: Path) -> None:
    """Render ALL rows for human label/background/group review, no auto approval."""
    if output.exists():
        raise ValueError("Audit sheets directory already exists")
    with manifest.open(newline="") as stream:
        rows = list(csv.DictReader(stream))
    output.mkdir(parents=True)
    for start in range(0, len(rows), 20):
        sheet = Image.new("RGB", (1400, 1200), "white")
        draw = ImageDraw.Draw(sheet)
        for offset, row in enumerate(rows[start:start + 20]):
            image = read_rgb(manifest.resolve().parent / row["image"])
            targets = boxes(manifest.resolve().parent / row["label"])
            overlay = ImageDraw.Draw(image)
            for x, y, w, h in targets:
                overlay.rectangle(((x - w/2) * image.width, (y - h/2) * image.height,
                                   (x + w/2) * image.width, (y + h/2) * image.height), outline="red", width=3)
            image.thumbnail((340, 200))
            left, top = (offset % 4) * 350, (offset // 4) * 240
            sheet.paste(image, (left, top))
            draw.text((left + 4, top + 203), f"row {start+offset+2} | {row['split']} | people {len(targets)}", fill="black")
            draw.text((left + 4, top + 219), Path(row["image"]).name[:45], fill="black")
        sheet.save(output / f"page_{start//20+1:04d}.png")
    shutil.copyfile(manifest, output / "review_manifest.csv")


def verify_prepared(data: Path) -> dict:
    report = json.loads((data / "audit.json").read_text())
    if report.get("schema_version") != 2 or not report.get("reviewed"):
        raise ValueError("A reviewed version-two dataset is required")
    if sha256(data / "source_manifest.csv") != report["manifest_sha256"]:
        raise ValueError("Source manifest changed after audit")
    if sha256(data / "dataset.yaml") != report.get("dataset_yaml_sha256"):
        raise ValueError("Dataset YAML changed after audit")
    expected_yaml = {"path": str(data.resolve()), "train": "images/train", "val": "images/val",
                     "test": "images/test", "names": {"0": "person"}}
    if json.loads((data / "dataset.yaml").read_text()) != expected_yaml:
        raise ValueError("Dataset YAML paths/classes do not match audited data; reprepare in this location")
    expected_images, expected_labels = set(), set()
    for row in report["records"]:
        for kind in ("image", "label"):
            path = data / row[kind]
            if sha256(path) != row[f"prepared_{kind}_sha256"]:
                raise ValueError(f"Prepared {kind} changed: {path}")
            (expected_images if kind == "image" else expected_labels).add(path.resolve())
        boxes(data / row["label"])
    if {p.resolve() for p in (data / "images").rglob("*") if p.is_file()} != expected_images:
        raise ValueError("Unmanifested or missing image in dataset")
    if {p.resolve() for p in (data / "labels").rglob("*.txt")} != expected_labels:
        raise ValueError("Unmanifested or missing label in dataset")
    return report


def stratum(count: int) -> str:
    return str(count) if count <= 2 else "3_5" if count <= 5 else "6_plus"


def iou(a: list[float], b: list[float]) -> float:
    def corners(box):
        x, y, w, h = box
        return x - w / 2, y - h / 2, x + w / 2, y + h / 2
    ax, ay, ar, ab = corners(a)
    bx, by, br, bb = corners(b)
    intersection = max(0, min(ar, br) - max(ax, bx)) * max(0, min(ab, bb) - max(ay, by))
    return intersection / (a[2] * a[3] + b[2] * b[3] - intersection) if intersection else 0.0


def score_frames(frames: list[dict], threshold: float) -> dict:
    tp = fp = fn = empty_fp = empty_bad = 0
    groups = defaultdict(list)
    for frame in frames:
        targets = frame["targets"]
        predictions = [p for p in frame["predictions"] if p["confidence"] >= threshold]
        matched = set()
        for prediction in sorted(predictions, key=lambda p: -p["confidence"]):
            options = [(iou(prediction["box"], target), n) for n, target in enumerate(targets) if n not in matched]
            best = max(options, default=(0, -1))
            if best[0] >= 0.5:
                matched.add(best[1])
                tp += 1
            else:
                fp += 1
        fn += len(targets) - len(matched)
        error = len(predictions) - len(targets)
        groups[stratum(len(targets))].append(error)
        groups["all"].append(error)
        if not targets:
            empty_fp += len(predictions)
            empty_bad += bool(predictions)
    def metrics(errors):
        return {"frames": len(errors), "mae": statistics.mean(abs(e) for e in errors),
                "exact_accuracy": statistics.mean(e == 0 for e in errors),
                "within_one_accuracy": statistics.mean(abs(e) <= 1 for e in errors),
                "bias": statistics.mean(errors)}
    empty = len(groups.get("0", []))
    return {"confidence": threshold, "precision_iou50": tp / (tp + fp) if tp + fp else 0,
            "recall_iou50": tp / (tp + fn) if tp + fn else 0, "tp": tp, "fp": fp, "fn": fn,
            "empty_false_detections_per_frame": empty_fp / empty if empty else None,
            "empty_false_count_frame_fraction": empty_bad / empty if empty else None,
            "strata": {name: metrics(errors) for name, errors in groups.items()},
            "macro_stratum_mae": statistics.mean(metrics(errors)["mae"] for name, errors in groups.items() if name != "all")}


def coverage_failures(frames: list[dict], config: dict) -> dict:
    counts = Counter(stratum(len(frame["targets"])) for frame in frames)
    minimum = config["minimum_frames_per_stratum"]
    return {name: counts[name] for name in config["required_count_strata"] if counts[name] < minimum}


def train(data: Path, config: dict, output: Path, variant: str, seed: int, resume: Path | None = None) -> None:
    require_colab_cuda("0")
    drive = Path("/content/drive/MyDrive").resolve()
    if not output.resolve().is_relative_to(drive):
        raise ValueError("Training outputs/checkpoints must persist under mounted MyDrive")
    verify_prepared(data)
    if variant not in config["variants"] or seed not in config["seeds"]:
        raise ValueError("Use a predeclared variant and seed")
    from ultralytics import YOLO, __version__
    if __version__ != config["ultralytics"]:
        raise ValueError("Ultralytics version differs from pinned experiment")
    name = f"{variant}_seed{seed}"
    run = output / name
    if run.exists() and resume is None:
        raise ValueError("Run already exists; choose new output experiment or explicit same-run last.pt resume")
    if resume is not None and (not resume.is_file() or resume.resolve() != (run / "weights/last.pt").resolve()):
        raise ValueError("Resume only this run's last.pt")
    model = YOLO(str(resume) if resume else config["model"])
    args = {**config["train"], **config["variants"][variant], "data": str(data / "dataset.yaml"),
            "project": str(output), "name": name, "seed": seed, "device": 0, "exist_ok": False}
    import torch
    evidence = {"config": config, "variant": variant, "seed": seed, "audit_sha256": sha256(data / "audit.json"),
                "source_weight_sha256": sha256(Path(model.ckpt_path)), "python": sys.version,
                "torch": torch.__version__, "cuda": torch.version.cuda,
                "gpu": torch.cuda.get_device_name(0), "ultralytics": __version__}
    request = output / f"{name}.request.json"
    if resume:
        prior = json.loads(request.read_text())
        if prior["config"] != config or prior["audit_sha256"] != evidence["audit_sha256"]:
            raise ValueError("Cannot resume with changed config or data")
        dump(run / "resume.json", {"checkpoint_sha256": sha256(resume), "environment": evidence})
        model.train(resume=True, device=0)
    else:
        if request.exists():
            raise ValueError("Run request already exists")
        dump(request, evidence)
        model.train(**args)
    shutil.copyfile(data / "audit.json", run / "data_audit.json")
    dump(run / "checkpoints.json", {p.name: sha256(p) for p in (run / "weights").glob("*.pt")})


def evaluate(data: Path, model_path: Path, config: dict, output: Path, *, split: str = "val",
             selected: Path | None = None, capture: str = "raw") -> dict:
    report = verify_prepared(data)
    if output.exists() or not model_path.is_file():
        raise ValueError("Require existing local weights and a new evaluation output directory")
    if split not in {"val", "test"} or capture not in {"raw", "phone_jpeg"}:
        raise ValueError("Invalid split/capture")
    if split == "test" and selected is None:
        raise ValueError("Freeze the validation-selected threshold before testing")
    frozen = json.loads(selected.read_text()) if selected else None
    if frozen and (frozen["checkpoint_sha256"] != sha256(model_path) or frozen["capture"] != capture
                   or frozen["audit_sha256"] != sha256(data / "audit.json")
                   or frozen["evaluation_config"] != config["evaluation"]):
        raise ValueError("Selection belongs to different model/data/preprocessing")
    from ultralytics import YOLO, __version__
    if __version__ != config["ultralytics"]:
        raise ValueError("Pin the evaluation package version")
    model = YOLO(str(model_path))
    if model.names.get(0) != "person":
        raise ValueError("Checkpoint class zero is not person")
    frames, times = [], []
    for row in report["records"]:
        if row["split"] != split:
            continue
        image = read_rgb(data / row["image"])
        if capture == "phone_jpeg":
            image = phone_encoding(image)
        started = time.perf_counter()
        prediction = model.predict(image, imgsz=config["evaluation"]["imgsz"],
                                   conf=min(config["evaluation"]["confidence_grid"]),
                                   iou=config["evaluation"]["nms_iou"], classes=[0],
                                   max_det=config["evaluation"]["max_det"], verbose=False)[0]
        predicted = [{"box": box, "confidence": confidence} for box, confidence
                     in zip(prediction.boxes.xywhn.cpu().tolist(), prediction.boxes.conf.cpu().tolist())]
        times.append((time.perf_counter() - started) * 1000)
        frames.append({"image": row["image"], "group_id": row["group_id"], "scenario": row["scenario"],
                       "targets": boxes(data / row["label"]), "predictions": predicted})
    thresholds = [frozen["confidence"]] if frozen else config["evaluation"]["confidence_grid"]
    scores = [score_frames(frames, t) for t in thresholds]
    missing_coverage = coverage_failures(frames, config["evaluation"])
    candidates = [s for s in scores if s["recall_iou50"] >= config["evaluation"]["minimum_validation_recall"]]
    choice = min(candidates, key=lambda s: (s["empty_false_detections_per_frame"], s["macro_stratum_mae"], -s["recall_iou50"])) if candidates and not missing_coverage else None
    output.mkdir(parents=True)
    dump(output / "predictions.json", frames)
    evidence = {"split": split, "capture": capture, "checkpoint_sha256": sha256(model_path),
                "audit_sha256": sha256(data / "audit.json"), "evaluation_config": config["evaluation"],
                "ultralytics": __version__, "scores": scores, "selected": choice,
                "undercovered_count_strata": missing_coverage,
                "latency_ms_median_including_first": statistics.median(times),
                "timing_scope": "model.predict including transfer/postprocessing; excludes image decoding/network; not laptop evidence when run in Colab",
                "status": "undercovered_strata_no_selection" if missing_coverage else "eligible_for_review" if choice else "fails_predeclared_recall_floor"}
    dump(output / "metrics.json", evidence)
    if choice and split == "val":
        dump(output / "selection.json", {"confidence": choice["confidence"], "capture": capture,
             "checkpoint_sha256": evidence["checkpoint_sha256"], "audit_sha256": evidence["audit_sha256"],
             "evaluation_config": config["evaluation"]})
    return evidence
