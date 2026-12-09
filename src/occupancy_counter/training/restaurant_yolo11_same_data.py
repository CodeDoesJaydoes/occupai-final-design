"""YOLO11s comparison on EXACT frozen YOLOv8s development data.

Never rewrite its audit/manifest or change the active YOLOv8 package. Publish no
human review certification; final/reserved pixels and labels remain invisible.
"""
from __future__ import annotations
import json,shutil,subprocess,sys
from collections import Counter
from datetime import datetime,timezone
from pathlib import Path
from .restaurant_exploratory_v4 import verify_public_exploratory
from .restaurant_revision_v3 import NAMES,below,read_boxes,require_isolated_runtime
from .restaurant_stages_v4 import StageSaved,checkpoint_callback,verify_reservations,require_development_runtime,export_completed_stage
from .strict_revision import sha256,dump,stratum,score_frames
YOLO11_RUN_VERSION='restaurant_yolo11s_same_data_public100_20261013'
FROZEN_AUDIT='1edec84e7263d64c9e549b2846cef659d93cebfa04021401ff65fab4594744cc'
FROZEN_SOURCE_CONFIG='19acd6d7a2940a035f1a10fca62e7c6f4295b8a18f5fd68c7c7220b2d93176b7'
FROZEN_RESERVATIONS='be82673d13fdeafbb036b2d05d14429c5dd9192efda088efa42f0f9de22d1be7'
FROZEN_ARCHIVE='29a88a4c9ac5653de91908ae7074005a54c483a05f499fa7869558dac1f5088a'


def verify_yolo11_same_data(data,reservations,config_path):
    # Reject IDs before hashing/opening any media, labels, or model.
    metadata=json.loads((data/'audit.json').read_text())
    verify_reservations(metadata,reservations)
    if sha256(data/'audit.json')!=FROZEN_AUDIT or sha256(reservations)!=FROZEN_RESERVATIONS:
        raise ValueError('Exact original YOLOv8 frozen data/reservation identity required')
    source_config=Path(__file__).resolve().parents[3]/'config/training/restaurant_large_v4_public_exploratory.json'
    if sha256(source_config)!=FROZEN_SOURCE_CONFIG:
        raise ValueError('Original dataset-bound configuration changed')
    source=json.loads(source_config.read_text()); cfg=json.loads(config_path.read_text())
    if cfg.get('model')!='yolo11s.pt' or cfg.get('run_version')!=YOLO11_RUN_VERSION:
        raise ValueError('Separately declared YOLO11s comparison required')
    permitted={'model','run_version','comparison'}
    if {k:v for k,v in cfg.items() if k not in permitted}!={k:v for k,v in source.items() if k not in permitted}:
        raise ValueError('Comparison may not alter hyperparameters, labels, coverage, seed or split policy')
    comparison=cfg.get('comparison',{})
    if any(comparison.get(k)!=h for k,h in {'dataset_archive_sha256':FROZEN_ARCHIVE,
        'dataset_audit_sha256':FROZEN_AUDIT,'source_config_sha256':FROZEN_SOURCE_CONFIG,
        'reservation_sha256':FROZEN_RESERVATIONS}.items()):
        raise ValueError('Frozen comparison identities changed')
    return verify_public_exploratory(data,reservations,source_config)


def require_yolo11s_initializer(weights):
    from ultralytics import YOLO
    model=YOLO(str(weights))
    spec=model.model.yaml
    filename=Path(spec.get('yaml_file','')).name
    if 'yolo11' not in filename or not (spec.get('scale')=='s' or filename=='yolo11s.yaml'):
        raise ValueError('Require the official YOLO11s architecture, never YOLOv8 weights')
    if {'person','dining table','chair'}-set(model.names.values()):
        raise ValueError('Initializer must provide all requested source classes')
    del model

def train_yolo11_same_data_stage(data: Path, config_path: Path, weights: Path, run: Path, reservation_path: Path, *, every=5):
    require_development_runtime()
    # Preparation may read the publisher's full annotation file. Training uses
    # a fresh runtime containing only reviewed development exports instead.
    reservation_hash=verify_reservations(json.loads((data/'audit.json').read_text()),reservation_path)
    audit=verify_yolo11_same_data(data,reservation_path,config_path)
    config=json.loads(config_path.read_text())
    if config.get('run_version')!=YOLO11_RUN_VERSION or every!=5:
        raise ValueError('Use predeclared v4 configuration and five-epoch stage cadence')
    scale=config['scale_plan']
    if audit['stats']['train']['images']<scale['minimum_development_training_images'] or audit['stats']['val']['images']<scale['minimum_development_validation_images']:
        raise ValueError('Exploratory dataset is too small for the predeclared large run')
    if any(audit['stats']['val'].get('count_'+s,0)<config['evaluation']['minimum_frames_per_stratum']
           for s in config['evaluation']['required_count_strata']):
        raise ValueError('Large validation count-stratum coverage is insufficient')
    import torch, ultralytics
    from ultralytics import YOLO
    if ultralytics.__version__!=config['ultralytics']: raise ValueError('Pinned Ultralytics required')
    require_yolo11s_initializer(weights)
    code=Path(__file__).parent
    code_hashes={p.name:sha256(p) for p in code.glob('*.py')}
    identities={'config_sha256':sha256(config_path),'audit_sha256':sha256(data/'audit.json'),
                'starter_sha256':sha256(weights),'code_sha256':code_hashes,
                'reservation_sha256':reservation_hash}
    last=run/'candidate/weights/last.pt'
    state=None
    if run.exists():
        request=json.loads((run/'request.json').read_text())
        if request['identities']!=identities: raise ValueError('Frozen run inputs/code changed')
        state=json.loads((run/'latest_stage.json').read_text())
        if state['status']!='paused_after_checkpoint' or sha256(last)!=state['last_sha256']:
            raise ValueError('Require exact paused checkpoint; completed/failed runs are preserved')
        model=YOLO(str(last))
        if model.ckpt.get('epoch')+1!=state['epoch_completed'] or model.ckpt.get('optimizer') is None:
            raise ValueError('Checkpoint lacks the expected resumable optimizer/epoch state')
    else:
        run.mkdir(parents=True)
        shutil.copyfile(config_path,run/'frozen_config.json')
        request={'identities':identities,'started_utc':datetime.now(timezone.utc).isoformat(),
                 'gpu':torch.cuda.get_device_name(0),'torch':torch.__version__,'cuda':torch.version.cuda,
                 'config':config,'stats':audit['stats'],'resume_limitation':
                 'Pinned Ultralytics resumes EMA/optimizer/scaler/scheduler; not a bit-identical uninterrupted trajectory'}
        dump(run/'request.json',request)
        with (run/'environment.txt').open('x') as stream:
            subprocess.run([sys.executable,'-m','pip','freeze'],stdout=stream,check=True)
        model=YOLO(str(weights))
    def restore_stopper(trainer):
        require_isolated_runtime()
        if state:
            for k,v in state['stopper'].items(): setattr(trainer.stopper,k,v)
    model.add_callback('on_pretrain_routine_end',restore_stopper)
    model.add_callback('on_train_batch_start',lambda trainer:require_isolated_runtime())
    model.add_callback('on_model_save',checkpoint_callback(run,every=every))
    paused=False
    try:
        if state: model.train(resume=True)
        else: model.train(data=str(data/'dataset.yaml'),device=0,seed=config['seed'],
                          project=str(run),name='candidate',exist_ok=False,**config['train'])
    except StageSaved as exc:
        paused=True; print('STAGE_PAUSED',str(exc),flush=True)
    finally:
        for split in ('train','val'):
            cache=data/'labels'/(split+'.cache')
            if cache.exists():
                dest=run/'generated_label_caches'/cache.name; dest.parent.mkdir(exist_ok=True)
                shutil.move(str(cache),str(dest))
    verify_yolo11_same_data(data,reservation_path,config_path)
    latest=json.loads((run/'latest_stage.json').read_text())
    # Final evaluation strips optimizer and changes checkpoint hashes: record final bytes.
    latest.update(last_sha256=sha256(last),best_sha256=sha256(run/'candidate/weights/best.pt'),
                  status='paused_after_checkpoint' if paused else 'completed')
    dump(run/'latest_stage.json',latest)
    del model
    import gc
    gc.collect(); torch.cuda.empty_cache()
    return latest


def evaluate_yolo11_validation(data: Path, weights: Path, config_path: Path, output: Path, reservation_path: Path) -> dict:
    """No split argument: this entry point cannot run a test evaluation."""
    require_development_runtime()
    report = verify_yolo11_same_data(data,reservation_path,config_path)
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
    result = {"role": "published_label_exploratory_validation_only", "annotations_visually_reviewed": False, "scene_independence_verified": False, "checkpoint_sha256": sha256(weights), "audit_sha256": sha256(data / "audit.json"),
        "config_sha256": sha256(config_path), "scores": scores, "undercovered_strata": missing,
        "selected_person_confidence": choice["confidence"] if choice else None,
        "camera_R5_validation_screen_pass": bool(choice and choice["strata"]["all"]["mae"] <= 0.5
                                                  and choice["strata"]["all"]["exact_accuracy"] >= 0.85),
        "final_acceptance": False, "seat_availability_evaluated": False,
        "limitation": "Public validation is development screening; no final camera or seat claim"}
    dump(output / "metrics.json", result)
    dump(output / "predictions.json", frames)
    return result

