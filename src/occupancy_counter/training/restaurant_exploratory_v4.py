"""Explicitly authorised published-label exploration; no invented human review.

Original reviewed v3/v4 workflow stays intact. All pixels are development-only,
reservations are checked first, and gradients require an isolated hosted CUDA VM.
"""
from __future__ import annotations
import csv, hashlib, json, shutil, subprocess, sys, re
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from .restaurant_revision_v3 import (NAMES,FIELDS,EXCLUSIONS,below,read_boxes,require_isolated_runtime)
from .restaurant_stages_v4 import (StageSaved,checkpoint_callback,verify_reservations,require_development_runtime,export_completed_stage)
from .perceptual_index import NearHashIndex
from .strict_revision import dump,sha256,read_rgb,dhash,stratum,score_frames
RUN_VERSION='restaurant_large_v4_public_exploratory_100ep_20261013'


def prepare_public_exploratory(source, output, reservations, config_path):
    require_development_runtime()
    config=json.loads(config_path.read_text())
    if config['run_version']!=RUN_VERSION or config['data_policy']['annotation_basis']!='published_COCO_not_visually_reviewed':
        raise ValueError('Explicit published-label exploratory policy required')
    if output.exists(): raise ValueError('Preserve existing preparation')
    with (source/'manifest.unreviewed.csv').open(newline='') as stream:
        rows=list(csv.DictReader(stream))
    if not rows or any(r['split'] not in {'train','val'} for r in rows):
        raise ValueError('Only development rows allowed, before opening media')
    verify_reservations({'records':rows},reservations)
    if len({r['image'] for r in rows})!=len(rows): raise ValueError('Duplicate image IDs')
    if any(r['label_complete']!='no' or r['group_verified']!='no' or r['reviewer'] for r in rows):
        raise ValueError('Preserve honest unreviewed source status')
    previous=json.loads(EXCLUSIONS.read_text()); previous_index=NearHashIndex()
    for i,value in enumerate(previous['dhash']): previous_index.add(i,value)
    def fingerprint(row):
        match=re.fullmatch(r'coco_(\d{12})\.jpg',Path(row['image']).name)
        if not match: raise ValueError('Source ID mismatch')
        receipt=json.loads((source/'receipts'/f"coco_{match[1]}.json").read_text())
        ip,lp=below(source,row['image']),below(source,row['label'])
        ih,lh=sha256(ip),sha256(lp)
        if ih!=receipt['image_sha256'] or lh!=receipt['label_sha256'] or receipt['row']!=row:
            raise ValueError('Source bytes/metadata differ from preparation receipt')
        im=read_rgb(ip); boxes=read_boxes(lp)
        pixel=hashlib.sha256(str(im.size).encode()+im.tobytes()).hexdigest(); perceptual=dhash(im)
        return {**row,'image_sha256':ih,'label_sha256':lh,'pixel_sha256':pixel,'dhash':perceptual,
                'people':sum(b['class_id']==0 for b in boxes),'class_counts':dict(Counter(b['class_id'] for b in boxes))}
    records=[]
    with ThreadPoolExecutor(max_workers=4) as pool:
        for i,record in enumerate(pool.map(fingerprint,rows),1):
            records.append(record)
            if i%500==0: print('EXPLORATORY_DUPLICATE_AUDIT',i,len(rows),flush=True)
    records.sort(key=lambda r:r['image'])
    parents=list(range(len(records)))
    def find(i):
        while parents[i]!=i: parents[i]=parents[parents[i]];i=parents[i]
        return i
    def union(a,b):
        a,b=find(a),find(b)
        if a!=b: parents[max(a,b)]=min(a,b)
    index=NearHashIndex(); pixels={}; exact=set(); earlier=set(); pairs=0
    for i,r in enumerate(records):
        if r['pixel_sha256'] in pixels:
            exact.add(i);union(i,pixels[r['pixel_sha256']])
        else: pixels[r['pixel_sha256']]=i
        if r['pixel_sha256'] in previous['pixel_sha256'] or previous_index.nearby(r['dhash']): earlier.add(i)
        for other in index.nearby(r['dhash']): union(i,other);pairs+=1
        index.add(i,r['dhash'])
    blocked={find(i) for i in earlier}; groups=defaultdict(list)
    for i,r in enumerate(records):groups[find(i)].append((i,r))
    kept=[];excluded=[];moves=[];stats=defaultdict(Counter)
    for component,members in groups.items():
        # Deterministic source metadata only: train wins a cross-split component.
        split='train' if any(r['split']=='train' for _,r in members) else 'val'
        gid=f'automatic-dhash-component-{component:08d}'
        for i,r in members:
            if find(i) in blocked or i in exact:
                excluded.append({'image':r['image'],'reason':'previous_experiment_hash_component' if find(i) in blocked else 'duplicate_decoded_pixels'});continue
            if split!=r['split']:moves.append({'image':r['image'],'from':r['split'],'to':split})
            r=dict(r); old_image=r['image'];r.update(split=split,group_id=gid,scenario='published_COCO_exploratory_unreviewed')
            r['image']=f"images/{split}/{Path(r['image']).name}";r['label']=f"labels/{split}/{Path(r['label']).name}"
            r['source_image']=old_image;r['source_label']=str(Path(old_image).with_suffix('.txt')).replace('images/','labels/',1)
            kept.append(r)
            stats[split]['images']+=1;stats[split]['person_empty']+=r['people']==0
            stats[split]['count_'+stratum(r['people'])]+=1
            for cls,count in r['class_counts'].items():stats[split][NAMES[int(cls)]]+=count
    scale=config['scale_plan']
    if stats['train']['images']<scale['minimum_development_training_images'] or stats['val']['images']<scale['minimum_development_validation_images']:
        raise ValueError('Do not silently lower predeclared size coverage gates')
    if any(stats['val']['count_'+s]<config['evaluation']['minimum_frames_per_stratum'] for s in config['evaluation']['required_count_strata']):
        raise ValueError('Do not silently lower validation stratum coverage')
    if any(not stats[s][name] for s in ('train','val') for name in [*NAMES.values(),'person_empty']):raise ValueError('Missing required source-label coverage')
    output.mkdir(parents=True)
    for r in kept:
        for key in ('image','label'):
            dest=below(output,r[key]);dest.parent.mkdir(parents=True,exist_ok=True);shutil.copyfile(below(source,r['source_'+key]),dest)
        del r['source_image'],r['source_label'],r['class_counts']
    with (output/'manifest.csv').open('x',newline='') as stream:
        writer=csv.DictWriter(stream,FIELDS);writer.writeheader();writer.writerows({k:r[k] for k in FIELDS} for r in kept)
    for split in ('train','val'):(output/(split+'.txt')).write_text(''.join('./'+r['image']+'\n' for r in kept if r['split']==split))
    dump(output/'dataset.yaml',{'path':str(output.resolve()),'names':NAMES,'train':'train.txt','val':'val.txt'})
    report={'schema_version':3,'role':'published_label_exploratory_development_only','reviewed':False,
            'annotation_basis':'published_COCO_not_visually_reviewed','scene_independence_verified':False,
            'duplicate_checks_complete':True,'reservation_sha256':sha256(reservations),'config_sha256':sha256(config_path),
            'manifest_sha256':sha256(output/'manifest.csv'),'dataset_sha256':sha256(output/'dataset.yaml'),
            'exclusions_sha256':sha256(EXCLUSIONS),'records':kept,'stats':dict(stats),'names':NAMES,
            'duplicate_audit':{'candidate_edges':pairs,'components':len(groups),'excluded':excluded,'split_moves':moves},
            'limitations':['Published annotations not visually reviewed','Hashes cannot establish scene/session independence',
            'COCO replay not independent of pretrained weights','Chair boxes do not label available seats'],'final_acceptance':False}
    dump(output/'audit.json',report);verify_public_exploratory(output,reservations,config_path)
    print('EXPLORATORY_DEVELOPMENT_FROZEN',json.dumps({'stats':report['stats'],'excluded':len(excluded),'moves':len(moves),'reviewed':False}),flush=True)
    return report

def verify_public_exploratory(data: Path, reservations: Path, config_path: Path) -> dict:
    report = json.loads((data / "audit.json").read_text())
    # IDs-only rejection precedes hashing or opening any media or labels.
    verify_reservations(report,reservations)
    if report.get('role')!='published_label_exploratory_development_only' or report.get('reviewed') is not False or report.get('final_acceptance') is not False:
        raise ValueError('Honest exploratory development data required')
    if report.get('annotation_basis')!='published_COCO_not_visually_reviewed' or not report.get('duplicate_checks_complete') or report.get('scene_independence_verified') is not False:
        raise ValueError('Exploratory annotation/duplicate policy changed')
    if sha256(reservations)!=report['reservation_sha256'] or sha256(config_path)!=report['config_sha256']:
        raise ValueError('Frozen exploratory configuration/reservation changed')
    cfg=json.loads(config_path.read_text())
    if cfg['run_version']!=RUN_VERSION or cfg['data_policy']['annotation_basis']!=report['annotation_basis']:
        raise ValueError('Separate authorised exploratory run required')
    if any(r['label_complete']!='no' or r['group_verified']!='no' or r['reviewer'] for r in report['records']):
        raise ValueError('Do not certify unperformed human review')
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


def train_public_exploratory_stage(data: Path, config_path: Path, weights: Path, run: Path, reservation_path: Path, *, every=5):
    require_development_runtime()
    # Preparation may read the publisher's full annotation file. Training uses
    # a fresh runtime containing only reviewed development exports instead.
    reservation_hash=verify_reservations(json.loads((data/'audit.json').read_text()),reservation_path)
    audit=verify_public_exploratory(data,reservation_path,config_path)
    config=json.loads(config_path.read_text())
    if config.get('run_version')!=RUN_VERSION or every!=5:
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
    verify_public_exploratory(data,reservation_path,config_path)
    latest=json.loads((run/'latest_stage.json').read_text())
    # Final evaluation strips optimizer and changes checkpoint hashes: record final bytes.
    latest.update(last_sha256=sha256(last),best_sha256=sha256(run/'candidate/weights/best.pt'),
                  status='paused_after_checkpoint' if paused else 'completed')
    dump(run/'latest_stage.json',latest)
    del model
    import gc
    gc.collect(); torch.cuda.empty_cache()
    return latest


def evaluate_public_validation(data: Path, weights: Path, config_path: Path, output: Path, reservation_path: Path) -> dict:
    """No split argument: this entry point cannot run a test evaluation."""
    require_development_runtime()
    report = verify_public_exploratory(data,reservation_path,config_path)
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

