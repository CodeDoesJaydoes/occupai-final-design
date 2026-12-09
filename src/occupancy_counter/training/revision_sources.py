"""Bounded official-source conversion. Downloads are permitted only in Colab."""
from __future__ import annotations

import csv
import json
import random
import shutil
import urllib.request
from collections import Counter, defaultdict
from pathlib import Path
from urllib.parse import urlparse

from .runtime_policy import require_colab_cuda
from .strict_revision import FIELDS, dump, read_rgb, sha256, stratum


def download(url: str, destination: Path, *, maximum_bytes: int = 350_000_000) -> None:
    require_colab_cuda()
    host = urlparse(url).hostname
    if host != "images.cocodataset.org":
        raise ValueError("This downloader accepts the official COCO image host only")
    destination.parent.mkdir(parents=True, exist_ok=True)
    partial = destination.with_suffix(destination.suffix + ".partial")
    try:
        with urllib.request.urlopen(url, timeout=60) as response, partial.open("wb") as stream:
            total = 0
            while chunk := response.read(1024 * 1024):
                total += len(chunk)
                if total > maximum_bytes:
                    raise ValueError("Download exceeded the declared size limit")
                stream.write(chunk)
        partial.replace(destination)
    finally:
        partial.unlink(missing_ok=True)


def write_manifest(path: Path, rows: list[dict]) -> None:
    with path.open("w", newline="") as stream:
        writer = csv.DictWriter(stream, FIELDS)
        writer.writeheader()
        writer.writerows(rows)


def normalise_box(box: list[float], width: int, height: int, *, clip: bool = False) -> str:
    x, y, w, h = map(float, box)
    if clip:
        right, bottom = min(width, x + w), min(height, y + h)
        x, y = max(0, x), max(0, y)
        w, h = right - x, bottom - y
    if w <= 0 or h <= 0 or min(x, y) < 0 or x + w > width + 1e-4 or y + h > height + 1e-4:
        raise ValueError("Invalid source box; fix/exclude its entire image explicitly")
    return f"0 {(x + w/2)/width:.9f} {(y + h/2)/height:.9f} {w/width:.9f} {h/height:.9f}"


def coco_subset(annotation: Path, output: Path, *, per_stratum: dict[str, int],
                seed: int = 20261009, image_root: Path | None = None) -> dict:
    """Balanced image-ID split is provisional until related scenes are grouped.

    COCO pretrained baselines already saw this corpus: it is replay/diagnostics,
    not an independent deployment benchmark. Exclude entire crowd-person images.
    """
    if output.exists():
        raise ValueError("Use a new source output directory")
    raw = json.loads(annotation.read_text())
    people = [c["id"] for c in raw["categories"] if c["name"] == "person"]
    if len(people) != 1:
        raise ValueError("Require exactly one source category named person; never assume ID zero")
    person = people[0]
    hard_ids = {c["id"] for c in raw["categories"] if c["name"] in
                {"chair", "couch", "dining table", "backpack", "handbag", "tv", "potted plant"}}
    by_image = defaultdict(list)
    for a in raw["annotations"]:
        by_image[a["image_id"]].append(a)
    pools, excluded = defaultdict(list), []
    for image in raw["images"]:
        annotations = by_image[image["id"]]
        targets = [a for a in annotations if a["category_id"] == person]
        if any(a.get("iscrowd", 0) or a.get("ignore", 0) for a in targets):
            excluded.append({"id": image["id"], "reason": "person crowd/ignore has no complete instance count"})
            continue
        # An empty detection file may be created only from genuinely no person
        # annotations, then still needs visual confirmation of completeness.
        if not targets and not any(a["category_id"] in hard_ids for a in annotations):
            continue
        pools[stratum(len(targets))].append((image, targets))
    rng = random.Random(seed)
    for pool in pools.values():
        rng.shuffle(pool)
    chosen = []
    for split in ("train", "val", "test"):
        quota = per_stratum[split]
        for category in ("0", "1", "2", "3_5", "6_plus"):
            if len(pools[category]) < quota:
                raise ValueError(f"Insufficient {category} images for requested quota")
            selected, pools[category] = pools[category][:quota], pools[category][quota:]
            chosen.extend((split, image, targets) for image, targets in selected)
    output.mkdir(parents=True)
    rows, provenance = [], []
    licences = {item["id"]: item for item in raw.get("licenses", [])}
    for split, image, targets in chosen:
        stem = f"coco_{image['id']:012d}"
        suffix = Path(image["file_name"]).suffix
        dest = output / "images" / f"{stem}{suffix}"
        dest.parent.mkdir(exist_ok=True)
        label = output / "labels" / f"{stem}.txt"
        label.parent.mkdir(exist_ok=True)
        if image_root:
            shutil.copyfile(image_root / image["file_name"], dest)
        else:
            download(image["coco_url"], dest, maximum_bytes=20_000_000)
        pixels = read_rgb(dest)
        if pixels.size != (image["width"], image["height"]):
            raise ValueError("Source dimensions disagree with decoded image")
        labels = [normalise_box(a["bbox"], pixels.width, pixels.height) for a in targets]
        label.write_text("\n".join(labels) + ("\n" if labels else ""))
        licence = licences.get(image.get("license"))
        if not licence or not licence.get("url"):
            raise ValueError("Missing per-image licence provenance")
        rows.append(dict(zip(FIELDS, (str(dest.relative_to(output)), str(label.relative_to(output)), split,
            f"coco-image-{image['id']}", "coco2017", image["coco_url"], licence["url"],
            "public_hard_negative" if not labels else "public_person", "", "no", "no", "no"))))
        provenance.append({"image_id": image["id"], "licence": licence, "image_sha256": sha256(dest),
                           "annotation_ids": [a["id"] for a in targets], "coco_url": image["coco_url"],
                           "flickr_url": image.get("flickr_url"), "source_file": image["file_name"]})
    write_manifest(output / "manifest.csv", rows)
    evidence = {"annotation_sha256": sha256(annotation), "seed": seed, "per_stratum": per_stratum,
                "excluded_crowd_images": excluded, "images": provenance,
                "status": "provisional: human completeness/negative/group audit REQUIRED",
                "limitation": "COCO replay is not independent of COCO-pretrained weights"}
    dump(output / "source_evidence.json", evidence)
    return evidence


def crowdhuman_subset(annotation: Path, image_root: Path, output: Path, *, maximum: int = 400,
                      seed: int = 20261009) -> dict:
    """Optional occlusion-training supplement, never a fabricated empty image.

    Ordinary YOLO loss cannot ignore arbitrary crowd regions. Reject whole images
    containing mask/ignored/unsure persons, rather than erase those labels and
    accidentally supervise real people as background. Use visible-body boxes to
    match visible-person box convention; do not mix head and full-body targets.
    """
    if output.exists() or maximum < 1 or maximum > 2000:
        raise ValueError("Require a new directory and bounded 1..2000 image selection")
    records = [json.loads(line) for line in annotation.read_text().splitlines() if line.strip()]
    random.Random(seed).shuffle(records)
    selected, exclusions = [], Counter()
    for record in records:
        gt = record["gtboxes"]
        if not gt or any(g.get("tag") != "person" or g.get("extra", {}).get("ignore", 0)
                         or g.get("head_attr", {}).get("ignore", 0)
                         or g.get("head_attr", {}).get("unsure", 0) for g in gt):
            exclusions["ambiguous_or_ignore_image"] += 1
            continue
        selected.append(record)
        if len(selected) == maximum:
            break
    if len(selected) < maximum:
        raise ValueError("Insufficient complete non-ignored CrowdHuman images")
    output.mkdir(parents=True)
    rows, evidence = [], []
    for record in selected:
        identifier = str(record["ID"])
        if Path(identifier).name != identifier:
            raise ValueError("Unsafe source identifier")
        src = image_root / f"{identifier}.jpg"
        image = read_rgb(src)
        dest = output / "images" / src.name
        label = output / "labels" / f"{identifier}.txt"
        dest.parent.mkdir(exist_ok=True)
        label.parent.mkdir(exist_ok=True)
        shutil.copyfile(src, dest)
        converted = [normalise_box(g["vbox"], image.width, image.height, clip=True) for g in record["gtboxes"]]
        label.write_text("\n".join(converted) + "\n")
        rows.append(dict(zip(FIELDS, (str(dest.relative_to(output)), str(label.relative_to(output)), "train",
            f"crowdhuman-image-{identifier}", "crowdhuman", "https://www.crowdhuman.org/download.html",
            "non-commercial research/education; no image redistribution", "public_occlusion", "", "no", "no", "no"))))
        evidence.append({"id": identifier, "image_sha256": sha256(src), "visible_body_targets": len(converted),
                         "clipping": "visible body boxes clipped to image extent; reviewed before training"})
    write_manifest(output / "manifest.csv", rows)
    result = {"annotation_sha256": sha256(annotation), "seed": seed, "images": evidence,
              "excluded": dict(exclusions), "convention": "visible person bodies, not head or inferred full-body",
              "status": "training supplement only; human audit required; no files redistributed"}
    dump(output / "source_evidence.json", result)
    return result
