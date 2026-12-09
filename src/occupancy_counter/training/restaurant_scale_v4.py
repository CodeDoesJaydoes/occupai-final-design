"""Scalable source staging and grouped split planning; never loads a final test.

Source staging is not approval to train. Preserve v3's actual review/freeze gates.
COCO reservations remain public diagnostics, not independent acceptance tests.
"""
from __future__ import annotations

import csv
import json
import math
import random
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from .restaurant_revision_v3 import (
    EXCLUSIONS, FIELDS, NAMES, read_boxes, require_isolated_runtime,
)
from .revision_sources import download
from .strict_revision import dump, read_rgb, sha256, stratum


from .perceptual_index import NearHashIndex


def grouped_split(records, *, seed=20261014):
    """Assign whole verified groups, balancing image counts and count strata.

    Metadata only: this function never opens image/label paths. Supply groups
    AFTER session/scene and duplicate review, including transitive duplicates.
    Returned fractions are approximate; large groups must never be fragmented
    to achieve an exact percentage. Refuse unidentified/unreviewed groups.
    """
    groups = defaultdict(list)
    ids = set()
    for row in records:
        if row['id'] in ids or not row.get('group_id') or row.get('group_verified') != 'yes':
            raise ValueError("Unique IDs and reviewed groups required")
        if row.get('stratum') not in {'0','1','2','3_5','6_plus'}:
            raise ValueError("Unknown count stratum")
        ids.add(row['id']); groups[row['group_id']].append(row)
    if len(groups) < 3:
        raise ValueError("At least three independent groups required")
    fractions = {'train': .70, 'val': .15, 'reserved_public': .15}
    totals = Counter(r['stratum'] for r in records)
    totals['all'] = len(records)
    achieved = {k: Counter() for k in fractions}
    ordered = list(groups)
    random.Random(seed).shuffle(ordered)
    ordered.sort(key=lambda k: len(groups[k]), reverse=True)
    assignments = {}
    for group in ordered:
        counts = Counter(r['stratum'] for r in groups[group]); counts['all'] = len(groups[group])
        def cost(split):
            # Change in globally normalised squared deviation from each target.
            return sum(((achieved[split][k]+counts[k]-totals[k]*fractions[split])**2
                        -(achieved[split][k]-totals[k]*fractions[split])**2)
                       / max(totals[k],1) for k in totals)
        split = min(fractions, key=cost)
        achieved[split].update(counts)
        for row in groups[group]: assignments[row['id']] = split
    if any(not achieved[k]['all'] for k in fractions):
        raise ValueError("Group sizes cannot support all splits; do not break groups")
    return {'assignments': assignments, 'stats': achieved, 'seed': seed,
            'fractions': fractions, 'group_count': len(groups),
            'role': 'provisional_public_split_not_final_acceptance'}


def source_plan(raw, *, maximum=30000, seed=20261014, excluded_ids=()):
    """Select source IDs before predictions; reserve without exporting targets.

    Uses source count strata for provisional allocation only. Actual negative
    completeness, real-person semantics and scene independence still need review.
    """
    if not 1000 <= maximum <= 100000:
        raise ValueError("Predeclare a bounded 1000..100000 source size")
    classes = {c['id']: k for c in raw['categories'] for k,name in NAMES.items() if c['name']==name}
    if set(classes.values()) != set(NAMES): raise ValueError("Incomplete source classes")
    targets = defaultdict(list)
    for a in raw['annotations']:
        if a['category_id'] in classes: targets[a['image_id']].append(a)
    excluded_ids = set(excluded_ids)
    pools = defaultdict(list); reasons=Counter()
    for im in raw['images']:
        ts=targets[im['id']]
        if im['id'] in excluded_ids: reasons['earlier_material']+=1; continue
        if not ts: continue
        if any(a.get('iscrowd',0) or a.get('ignore',0) for a in ts):
            reasons['crowd_or_ignore']+=1; continue
        valid=True
        for a in ts:
            x,y,w,h=map(float,a['bbox'])
            if not all(math.isfinite(v) for v in (x,y,w,h)) or min(w,h)<=0 or min(x,y)<0 or x+w>im['width']+1e-4 or y+h>im['height']+1e-4:
                valid=False; break
        if not valid: reasons['invalid_target_geometry']+=1; continue
        count=sum(classes[a['category_id']]==0 for a in ts)
        pools[stratum(count)].append(im)
    total=sum(map(len,pools.values()))
    if total<maximum: raise ValueError(f"Only {total} eligible images; requested {maximum}; do not silently reduce")
    rng=random.Random(seed); chosen=[]
    quotas={k:int(maximum*len(v)/total) for k,v in pools.items()}
    for k in sorted(pools,key=lambda k:(-(maximum*len(pools[k])/total-quotas[k]),k))[:maximum-sum(quotas.values())]: quotas[k]+=1
    for k in sorted(pools):
        pool=sorted(pools[k],key=lambda r:r['id']); rng.shuffle(pool)
        values=pool[:quotas[k]]
        nval=round(len(values)*.15); nreserve=round(len(values)*.15)
        for i,im in enumerate(values):
            split='reserved_public' if i<nreserve else ('val' if i<nreserve+nval else 'train')
            chosen.append({'id':im['id'],'split':split})
    return {'records':chosen,'seed':seed,'requested_images':maximum,
            'eligible_pool':{k:len(v) for k,v in pools.items()},'excluded':dict(reasons),
            'stats':dict(Counter(r['split'] for r in chosen)),
            'group_status':'PROVISIONAL image-ID assignment; scene/duplicate grouping required before freeze',
            'training_ready':False}


def stage_source(annotation: Path, output: Path, *, maximum=30000, seed=20261014,
                 earlier_ids=(), workers=8, maximum_total_bytes=12_000_000_000):
    """Colab-only resumable development downloads; no reserved pixels or labels.

    Durable per-file receipts, source plan and progress survive interruption on
    the current runtime. Cloud persistence requires explicit verified stage export.
    Existing completed files are reused ONLY after SHA verification.
    """
    require_isolated_runtime()
    if not 1<=workers<=8: raise ValueError('Download workers must be 1..8')
    raw=json.loads(annotation.read_text())
    excluded=json.loads(EXCLUSIONS.read_text())
    plan=source_plan(raw,maximum=maximum,seed=seed,
                     excluded_ids=set(excluded['coco_image_ids'])|set(earlier_ids))
    plan.update(annotation_sha256=sha256(annotation),exclusions_sha256=sha256(EXCLUSIONS),
                earlier_ids=sorted(earlier_ids),maximum_total_bytes=maximum_total_bytes)
    output.mkdir(parents=True,exist_ok=True)
    plan_path=output/'source_plan.json'
    if plan_path.exists() and json.loads(plan_path.read_text())!=plan:
        raise ValueError('Frozen source plan changed; use a new output version')
    if not plan_path.exists(): dump(plan_path,plan)
    reservation={'role':'public_reservation_ids_only','seed':seed,
                 'reserved_ids':sorted(r['id'] for r in plan['records'] if r['split']=='reserved_public'),
                 'development_ids':sorted(r['id'] for r in plan['records'] if r['split'] in {'train','val'}),
                 'source_plan_sha256':sha256(plan_path),
                 'limitation':'COCO-pretrained exposure; not independent final acceptance'}
    reservation_path=output/'reservation_ids.json'
    if reservation_path.exists() and json.loads(reservation_path.read_text())!=reservation:
        raise ValueError('Reservation registry changed')
    if not reservation_path.exists(): dump(reservation_path,reservation)
    # Reservation IDs have no annotation boxes/counts/paths in exported metadata.
    dev=[r for r in plan['records'] if r['split'] in {'train','val'}]
    images={im['id']:im for im in raw['images']}
    classes={c['id']: k for c in raw['categories'] for k,name in NAMES.items() if c['name']==name}
    targets=defaultdict(list)
    allowed={r['id'] for r in dev}
    for a in raw['annotations']:
        if a['image_id'] in allowed and a['category_id'] in classes: targets[a['image_id']].append(a)
    licences={l['id']:l for l in raw['licenses']}
    def one(record):
        identity=record['id']; split=record['split']; im=images[identity]
        stem=f'coco_{identity:012d}'; relative=f'images/{split}/{stem}.jpg'; label=f'labels/{split}/{stem}.txt'
        receipt=output/'receipts'/f'{stem}.json'; receipt.parent.mkdir(exist_ok=True)
        if receipt.exists():
            previous=json.loads(receipt.read_text())
            if sha256(output/relative)!=previous['image_sha256'] or sha256(output/label)!=previous['label_sha256']:
                raise ValueError('Saved source file changed; preserve and investigate')
            return previous
        destination=output/relative
        if destination.exists(): raise ValueError('Unreceipted source exists; inspect rather than overwrite')
        download(im['coco_url'],destination,maximum_bytes=20_000_000)
        pixels=read_rgb(destination)
        if pixels.size!=(im['width'],im['height']): raise ValueError('Source dimensions mismatch')
        lines=[]
        for a in targets[identity]:
            x,y,w,h=a['bbox']; lines.append(f"{classes[a['category_id']]} {(x+w/2)/im['width']:.9f} {(y+h/2)/im['height']:.9f} {w/im['width']:.9f} {h/im['height']:.9f}")
        lp=output/label; lp.parent.mkdir(parents=True,exist_ok=True); lp.write_text('\n'.join(lines)+'\n'); read_boxes(lp)
        row=dict(zip(FIELDS,(relative,label,split,f'provisional-coco-image-{identity}',
                 'coco2017_train_replay',im['coco_url'],licences[im['license']]['url'],
                 'public_source_not_visually_reviewed','','no','no')))
        result={'id':identity,'row':row,'image_sha256':sha256(destination),'label_sha256':sha256(lp),
                'bytes':destination.stat().st_size,'annotation_ids':[a['id'] for a in targets[identity]],
                'licence':licences[im['license']]}
        dump(receipt,result); return result
    results=[]; total_bytes=0
    with ThreadPoolExecutor(max_workers=workers) as executor:
        for offset in range(0,len(dev),workers):
            if total_bytes + workers*20_000_000 > maximum_total_bytes:
                raise ValueError('Insufficient declared byte budget for next bounded batch; use a new plan')
            for result in executor.map(one,dev[offset:offset+workers]):
                results.append(result); total_bytes+=result['bytes']
                if len(results)%250==0: print('LARGE_SOURCE_PROGRESS',len(results),'/',len(dev),'bytes',total_bytes,flush=True)
    with (output/'manifest.unreviewed.csv').open('w',newline='') as stream:
        writer=csv.DictWriter(stream,FIELDS); writer.writeheader(); writer.writerows(r['row'] for r in results)
    result={'role':'development_source_only','training_ready':False,'downloaded_images':len(results),
            'bytes':total_bytes,'reserved_pixels_downloaded':0,'reserved_labels_exported':0,
            'manifest_sha256':sha256(output/'manifest.unreviewed.csv'), 'plan_sha256':sha256(plan_path),
            'annotation_sha256':sha256(annotation),
            'remaining_gates':['Actual annotation completeness/negative review','Related-scene/duplicate grouping',
                              'Frozen reviewed train/validation manifest','Fresh runtime without full source annotation or Drive']}
    dump(output/'stage_complete.json',result)
    print('LARGE_SOURCE_STAGED',json.dumps(result),flush=True); return result
