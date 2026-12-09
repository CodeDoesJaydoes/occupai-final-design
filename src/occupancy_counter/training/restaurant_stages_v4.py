"""Guarded resumable Colab stages, with Drive export only between gradients."""
from __future__ import annotations
import json
import shutil
import subprocess
import sys
import re
from datetime import datetime, timezone
from pathlib import Path

from .restaurant_revision_v3 import require_isolated_runtime, verify_development
from .runtime_policy import require_colab_cuda
from .strict_revision import dump, sha256


class StageSaved(Exception):
    """Pause AFTER checkpoint save, before Ultralytics strips optimizer state."""


def verify_reservations(audit, reservation_path):
    """Check IDs/provenance without opening ANY reserved pixels or labels."""
    registry=json.loads(reservation_path.read_text())
    if registry.get('role')!='public_reservation_ids_only':
        raise ValueError('Require the separately frozen IDs-only reservation registry')
    reserved=set(registry['reserved_ids']); allowed=set(registry['development_ids'])
    if not reserved or reserved&allowed:
        raise ValueError('Reservation and development identities overlap or are empty')
    for row in audit['records']:
        match=re.search(r'/(\d{12})\.jpg$',row['provenance'])
        identity=re.fullmatch(r'coco_(\d{12})\.(jpg|png)',Path(row['image']).name)
        if not match or not identity or match[1]!=identity[1]:
            raise ValueError('COCO identity/provenance mismatch; do not rename reserved material into development')
        value=int(match[1])
        if value in reserved or value not in allowed:
            raise ValueError('Reserved or unplanned image cannot enter training OR validation')
    return sha256(reservation_path)


def validate_development_only(data, weights, config_path, output, reservation_path):
    require_development_runtime()
    # Inspect IDs-only metadata before hashing/opening any dataset media/labels.
    verify_reservations(json.loads((data/'audit.json').read_text()),reservation_path)
    audit=verify_development(data)
    verify_reservations(audit,reservation_path)
    from .restaurant_revision_v3 import evaluate_validation
    return evaluate_validation(data,weights,config_path,output)


def require_development_runtime():
    require_isolated_runtime()
    if any(Path('/content').rglob('instances_*.json')) or any(Path('/content').rglob('annotations_trainval2017.zip')):
        raise RuntimeError('Full source annotations remain: export development, then use a fresh training/validation runtime')


def checkpoint_callback(run, *, every=5):
    def saved(trainer):
        require_isolated_runtime()
        if not trainer.last.is_file(): raise RuntimeError('No saved last checkpoint')
        state={'epoch_completed':trainer.epoch+1,
               'stopper':{k:getattr(trainer.stopper,k) for k in ('best_epoch','best_fitness','possible_stop')},
               'last_sha256':sha256(trainer.last),
               'best_sha256':sha256(trainer.best) if trainer.best.exists() else None,
               'recorded_utc':datetime.now(timezone.utc).isoformat(),
               'status':'completed' if trainer.stop else 'saved',
               'drive_mounted':False}
        dump(run/'latest_stage.json',state)
        if not trainer.stop and (trainer.epoch+1)%every==0:
            state['status']='paused_after_checkpoint'; dump(run/'latest_stage.json',state)
            raise StageSaved(f"Epoch {trainer.epoch+1} checkpoint saved; export before resuming")
    return saved


def train_stage(data: Path, config_path: Path, weights: Path, run: Path, reservation_path: Path, *, every=5):
    require_development_runtime()
    # Preparation may read the publisher's full annotation file. Training uses
    # a fresh runtime containing only reviewed development exports instead.
    reservation_hash=verify_reservations(json.loads((data/'audit.json').read_text()),reservation_path)
    audit=verify_development(data)
    config=json.loads(config_path.read_text())
    if config.get('run_version')!='restaurant_large_v4_100ep_20261013' or every!=5:
        raise ValueError('Use predeclared v4 configuration and five-epoch stage cadence')
    scale=config['scale_plan']
    if audit['stats']['train']['images']<scale['minimum_reviewed_training_images'] or audit['stats']['val']['images']<scale['minimum_reviewed_validation_images']:
        raise ValueError('Reviewed dataset is too small for the predeclared large run')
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
    verify_development(data)
    latest=json.loads((run/'latest_stage.json').read_text())
    # Final evaluation strips optimizer and changes checkpoint hashes: record final bytes.
    latest.update(last_sha256=sha256(last),best_sha256=sha256(run/'candidate/weights/best.pt'),
                  status='paused_after_checkpoint' if paused else 'completed')
    dump(run/'latest_stage.json',latest)
    del model
    import gc
    gc.collect(); torch.cuda.empty_cache()
    return latest


def export_completed_stage(source: Path, destination: Path):
    """Call synchronously AFTER training/staging has returned, with Drive mounted.

    This helper does not grant access or mount Drive. Never export full source
    annotations, reserved media or unrequested directories through this function.
    Destination must be a new version; every copied byte is hash-verified.
    """
    require_colab_cuda('0')
    source=source.resolve(); destination=destination.resolve()
    if not source.is_relative_to(Path('/content')) or source.is_relative_to(Path('/content/drive')):
        raise ValueError('Export only the staged Colab directory')
    if not destination.is_relative_to(Path('/content/drive/MyDrive/TablePulse_training_large_v4_20261013')):
        raise ValueError('Use the declared private v4 Drive output folder')
    if destination.exists(): raise ValueError('Preserve previous export; use a new stage version')
    files=[p for p in source.rglob('*') if p.is_file()]
    if any(p.is_symlink() or {'test','final_test','heldout','holdout'}&set(p.relative_to(source).parts)
           or p.name.startswith('instances_') or p.name=='annotations_trainval2017.zip' for p in files):
        raise ValueError('Reserved/source annotation files cannot enter stage exports')
    identities={str(p.relative_to(source)):sha256(p) for p in files}
    destination.mkdir(parents=True)
    for relative,digest in identities.items():
        src=source/relative; dst=destination/relative
        dst.parent.mkdir(parents=True,exist_ok=True); shutil.copyfile(src,dst)
        if sha256(dst)!=digest: raise RuntimeError('Cloud copy hash mismatch')
    receipt={'source':str(source),'files':identities,'saved_utc':datetime.now(timezone.utc).isoformat()}
    dump(destination/'EXPORT_RECEIPT.json',receipt)
    print('DRIVE_STAGE_EXPORT_VERIFIED',len(identities),receipt['saved_utc'],flush=True)
    return receipt
