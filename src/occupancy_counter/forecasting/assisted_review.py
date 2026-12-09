"""Guided manual count checks and bounded reviews of recorded doorway history.

Recorded measurements are resolved server-side. Operator decisions append normal
Planning records; no event, raw observation, firmware or live count is changed.
"""
import sqlite3
import time
import uuid

from .collection import stamp,timestamp
from .planning import number,text,optional_text
from .review_explanations import recommendation
from .reviews import load_reviews,validate_flags


class AssistedReview:
    def __init__(self,root,analytics,planning):
        self.root=root;self.analytics=analytics;self.planning=planning

    def _scope(self,room,source,regime='unreviewed'):
        if source not in ('sensor','ai'):raise ValueError('Choose doorway sensors or camera.')
        target='people_present' if source=='sensor' else 'camera_visible_people'
        return self.planning.scope(room,source,regime,target)

    def _rows(self,room,source,start,end,limit=None,as_of=None):
        if self.analytics.collection is None:raise ValueError('Recorded count history is unavailable.')
        sql=('SELECT o.*,s.room,s.source,s.session,s.configuration_version FROM observations o '
             'JOIN streams s USING(stream_id) WHERE s.room=? AND s.source=? AND o.observed_at>=? '
             'AND o.observed_at<? AND o.ingested_at<=? ORDER BY o.observed_at DESC,o.id DESC')
        args=[room,source,start,end,time.time() if as_of is None else as_of]
        if limit:sql+=' LIMIT ?';args.append(limit)
        with self.analytics.collection.connect() as db:return [dict(r) for r in db.execute(sql,args)]

    @staticmethod
    def _observation(row):
        import json
        return dict(id=row['id'],time=stamp(row['observed_at']),count=row['count'],stream_id=row['stream_id'],
                    session=row['session'],configuration=row['configuration_version'],quality_flags=json.loads(row['quality_flags']))

    def _audits(self,room,source,now):
        target='people_present' if source=='sensor' else 'camera_visible_people'
        rows=[r for r in self.planning.records(room,now,'audit') if r['source']==source and r['target']==target]
        return sorted(rows,key=lambda r:r['valid_from'],reverse=True)

    @staticmethod
    def _audit(row):
        p=row['data'];measured=p.get('measured_count')
        return dict(record_id=row['record_id'],revision=row['revision'],time=stamp(row['valid_from']),
                    manual_count=p['manual_count'],measured_count=measured,
                    difference=None if measured is None else measured-p['manual_count'],
                    reviewed_by=p['reviewed_by'],conditions=p['conditions'],regime=row['regime'],
                    recommendation=recommendation(measured,p['manual_count']) if row['source']=='sensor' else None)

    def overview(self,room='room-1',source='sensor',regime='unreviewed',at=None,now=None):
        now=time.time() if now is None else now;self._scope(room,source,regime)
        end=now+.001
        if at:
            point=timestamp(at)
            if not 0<=point<=now:raise ValueError('Choose a recorded time before now.')
            end=min(end,point+30)
        rows=self._rows(room,source,max(0,end-86400),end,60,now)
        selected=rows[0]['id'] if rows else None
        if at and rows:selected=min(rows,key=lambda r:abs(r['observed_at']-timestamp(at)))['id']
        return dict(server_time=stamp(now),room=room,source=source,regime=regime,
                    observations=[self._observation(r) for r in rows],selected_observation_id=selected,
                    audits=[self._audit(r) for r in self._audits(room,source,now)[:60]],
                    forecast=self.analytics.forecast(room,source,'last_value',now),
                    review_supported=source=='sensor')

    def save_audit(self,payload,now=None):
        now=time.time() if now is None else now
        allowed={'room','source','regime','observation_id','manual_count','reviewed_by','note','record_id','revision'}
        if not isinstance(payload,dict) or set(payload)-allowed:raise ValueError('Use the count-check form fields.')
        room=payload.get('room','room-1');source=payload.get('source','sensor');regime=payload.get('regime','unreviewed')
        self._scope(room,source,regime)
        manual=number(payload.get('manual_count'),'Actual human count',integer=True)
        reviewer=text(payload.get('reviewed_by'),'Your name',100)
        note=payload.get('note','')
        if not isinstance(note,str) or len(note)>300:raise ValueError('Keep the observation note under 300 characters.')
        old=None;rid=payload.get('record_id');revision=payload.get('revision',1)
        if rid:
            old=next((r for r in self._audits(room,source,now) if r['record_id']==rid),None)
        if old:
            conditions=note.strip() or 'Independent human check of the selected recorded count.'
            if (revision==old['revision'] and payload.get('observation_id') is not None
                    and old['data']['manual_count']==manual and old['data']['reviewed_by']==reviewer
                    and old['data']['conditions']==conditions
                    and old['data']['evidence'].startswith(f"Recorded observation {payload['observation_id']};")):
                return dict(saved=[dict(record_id=rid,revision=old['revision'],sha256=old['sha256'])],
                            message='This count check was already saved; no duplicate was added.',
                            difference=old['data']['measured_count']-manual)
            if revision!=old['revision']+1:raise ValueError('This check changed. Refresh before saving its next revision.')
            start=old['valid_from'];end=old['valid_to'];data=dict(old['data'])
            data.update(manual_count=manual,reviewed_by=reviewer)
            if note.strip():data['conditions']=note.strip()
            regime=old['regime']
        else:
            oid=number(payload.get('observation_id'),'Recorded reading',minimum=1,integer=True)
            if self.analytics.collection is None:raise ValueError('Recorded count history is unavailable.')
            with self.analytics.collection.connect() as db:
                raw=db.execute('SELECT o.*,s.room,s.source,s.session,s.configuration_version FROM observations o '
                               'JOIN streams s USING(stream_id) WHERE o.id=? AND s.room=? AND s.source=? AND o.ingested_at<=?',
                               (oid,room,source,now)).fetchone()
            if raw is None:raise ValueError('This reading is unavailable for the selected room/source. Refresh.')
            row=dict(raw);start=row['observed_at'];end=start+1
            if start>now:raise ValueError('The recorded reading is in the future.')
            measured=number(row['count'],'Recorded count')
            data=dict(manual_count=manual,measured_count=measured,reviewed_by=reviewer,
                      conditions=note.strip() or 'Independent human check of the selected recorded count.',
                      evidence=f"Recorded observation {oid}; stream {row['stream_id']}; session {row['session']}; time {stamp(start)}. Operator supplied the actual count; original measurement retained.")
        # ISO serialization rounds to microseconds. Keep server-generated known-at
        # just behind the validation clock so rounding cannot make it future.
        entry=dict(kind='audit',record_id=rid or 'count-check-'+uuid.uuid4().hex,revision=revision,
                   room=room,source=source,regime=regime,target='people_present' if source=='sensor' else 'camera_visible_people',
                   known_at=stamp(now-0.000001),valid_from=stamp(start),valid_to=stamp(end),data=data)
        result=self.planning.import_records([entry],now)
        result.update(message='Count check saved. A count check does not accept an entire source period.',
                      difference=None if data.get('measured_count') is None else data['measured_count']-manual)
        return result

    def review_context(self,room='room-1',source='sensor',regime='unreviewed',start=None,end=None,now=None):
        now=time.time() if now is None else now;self._scope(room,source,regime)
        if source!='sensor':raise ValueError('This guided period review is for doorway room counts. Camera observations stay separate.')
        start=timestamp(start);end=timestamp(end)
        if not 0<=start<end<=now or end-start>86400:raise ValueError('Choose a completed recorded period of at most one day.')
        rows=self._rows(room,source,start,end,as_of=now)
        streams=sorted({r['stream_id'] for r in rows});configs={r['configuration_version'] for r in rows}
        import json
        flags=sorted({flag for r in rows for flag in json.loads(r['quality_flags'])})
        reviewable=[];other=[]
        for flag in flags:
            try:validate_flags([flag]);reviewable.append(flag)
            except ValueError:other.append(flag)
        slots={}
        for r in rows:slots.setdefault(r['slot'],set()).add(r['stream_id'])
        overlap=sum(len(v)>1 for v in slots.values())
        audits=self._audits(room,source,now);discrepancies=[]
        # A verified ledger discrepancy persists until a new manual baseline or
        # a later independent matching count. Do not accept its intervening data.
        corrections=[]
        try:
            from occupancy_counter.hardware.store import ReadOnlyStore
            with ReadOnlyStore(self.root/'data/hardware/tablepulse.sqlite3').connect() as db:
                corrections=[timestamp(r[0]) for r in db.execute('SELECT created_at FROM reconciliations WHERE room_id=?',(room,))]
        except (OSError,sqlite3.Error):pass
        for audit in audits:
            p=audit['data'];measured=p.get('measured_count')
            if measured is None or measured==p['manual_count']:continue
            point=audit['valid_from']
            recovered=[t for t in corrections if t>point]
            recovered.extend(r['valid_from'] for r in audits if r['valid_from']>point and r['data'].get('measured_count')==r['data']['manual_count'])
            until=min(recovered,default=now)
            if point<end and until>start:discrepancies.append(self._audit(audit)|dict(until=stamp(until) if recovered else None))
        all_reviews=[r for r in load_reviews(self.root,now,room,source)
                     if r['data'].get('review_method') not in ('automatic','standing_operator_policy')]
        existing=[r for r in all_reviews if r['target']=='people_present'
                  and set(streams)&set(r['data'].get('stream_ids',[])) and r['valid_from']<end and r['valid_to']>start]
        exact=[r for r in existing if r['regime']==regime and r['valid_from']==start and r['valid_to']==end
               and set(r['data'].get('stream_ids',[]))==set(streams)]
        editable=exact[0] if len(exact)==1 and len(existing)==1 else None
        blockers=[]
        if not rows:blockers.append('No recorded readings in this period.')
        if other:blockers.append('Some readings have non-reviewable data faults: '+', '.join(other)+'.')
        if overlap:blockers.append('Overlapping recording streams need separate resolution.')
        if len(configs)>1:blockers.append('Different source configurations need separate reviews.')
        if discrepancies:blockers.append('A manual count discrepancy affects this period. Exclude it, or choose a period after the next verified count.')
        if existing and not editable:blockers.append('A saved review overlaps this period. Revise that review instead of creating a conflict.')
        prior_streams={s for r in all_reviews if r['regime']==regime and r['data'].get('accepted') is True
                       for s in r['data'].get('stream_ids',[])}
        suggested=None
        if prior_streams and configs:
            with self.analytics.collection.connect() as db:
                previous_configs={r[0] for r in db.execute('SELECT DISTINCT configuration_version FROM streams WHERE stream_id IN ('+
                                  ','.join('?' for _ in prior_streams)+')',list(prior_streams))}
            if previous_configs and not configs<=previous_configs:
                blockers.append('This source group contains a different setup. Use a separate current setup group for this recording.')
                if len(configs)==1:suggested='doorway-'+next(iter(configs))[:12]
        return dict(room=room,source=source,regime=regime,start=stamp(start),end=stamp(end),
                    readings=len(rows),recorded_slots=len(slots),expected_slots=int((end-start)/5),
                    stream_ids=streams,reviewable_flags=reviewable,other_flags=other,
                    discrepancies=discrepancies,blockers=blockers,can_accept=not blockers,
                    editable_review=None if editable is None else dict(record_id=editable['record_id'],revision=editable['revision']),
                    accepted=None if editable is None else editable['data']['accepted'],suggested_regime=suggested)

    def save_review(self,payload,now=None):
        now=time.time() if now is None else now
        allowed={'room','source','regime','start','end','reviewed_by','evidence','accepted','operator_attested'}
        if not isinstance(payload,dict) or set(payload)-allowed:raise ValueError('Use the guided period review fields.')
        if payload.get('operator_attested') is not True:raise ValueError('Confirm that you independently checked the selected period.')
        if type(payload.get('accepted')) is not bool:raise ValueError('Choose checked-correct or exclude.')
        context=self.review_context(**{k:payload[k] for k in ['room','source','regime','start','end'] if k in payload},now=now)
        if not context['readings']:raise ValueError('There are no recorded readings to review.')
        if payload['accepted'] and not context['can_accept']:raise ValueError(' '.join(context['blockers']))
        # Rejection cannot silently introduce a second overlapping review either.
        if any('saved review overlaps' in b for b in context['blockers']):raise ValueError('Revise the saved overlapping review in the detailed editor.')
        reviewer=text(payload.get('reviewed_by'),'Your name',100);evidence=optional_text(payload.get('evidence',''),'Review comment')
        old=context['editable_review']
        data=dict(reviewed_by=reviewer,evidence=evidence,accepted=payload['accepted'],operator_attested=True,
                  stream_ids=context['stream_ids'],domains=['counts'])
        if payload['accepted'] and context['reviewable_flags']:data['accepted_quality_flags']=context['reviewable_flags']
        entry=dict(kind='review',record_id=old['record_id'] if old else 'count-period-'+uuid.uuid4().hex,
                   revision=old['revision']+1 if old else 1,room=context['room'],source='sensor',regime=context['regime'],target='people_present',
                   known_at=stamp(now-0.000001),valid_from=context['start'],valid_to=context['end'],data=data)
        result=self.planning.import_records([entry],now)
        result['message']='Period review saved. Forecast coverage will refresh from the reviewed readings.' if payload['accepted'] else 'Period excluded. Its original readings stay in history.'
        return result
