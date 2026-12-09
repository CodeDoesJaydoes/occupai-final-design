"""Automatic technical eligibility and an append-only exception review queue.

These decisions never claim a human count or physical sensor validation.
"""
import hashlib
import json
import math
import sqlite3
import threading
import time

from .collection import stamp,timestamp
from .planning import text,optional_text,moment
from .review_explanations import recommendation
from .reviews import load_reviews

POLICY_VERSION='doorway-technical-v1'


def automatic_flag(flag):
    return isinstance(flag,str) and (flag in ('PHYSICAL_COUNTING_UNVALIDATED','LEDGER_UNCERTAIN')
                                    or flag.startswith('COUNTING_UNVALIDATED:'))


def identity(value):
    return hashlib.sha256(value.encode()).hexdigest()[:24]


class AutomaticReview:
    def __init__(self,root,analytics,planning,assisted):
        self.root=root;self.analytics=analytics;self.planning=planning;self.assisted=assisted
        self.lock=threading.Lock();self.last_check=0;self.last_error=None;self.last_signature=None
        with planning.connect() as db:
            db.execute('CREATE TABLE IF NOT EXISTS review_queue_actions (id INTEGER PRIMARY KEY,issue_id TEXT NOT NULL,state TEXT NOT NULL,note TEXT NOT NULL,reviewed_by TEXT NOT NULL,created_at REAL NOT NULL)')
            from .notice_resolution import create_schema
            create_schema(db)

    def crossing_events(self,room,start,end,*,include_unflagged=False):
        from occupancy_counter.hardware.store import ReadOnlyStore
        try:
            with ReadOnlyStore(self.root/'data/hardware/tablepulse.sqlite3').connect() as db:
                events=db.execute('SELECT e.payload,e.server_received_at_utc FROM door_events e JOIN doors d USING(door_id) WHERE d.room_id=? AND julianday(e.server_received_at_utc)>=julianday(?) AND julianday(e.server_received_at_utc)<julianday(?)',
                                  (room,stamp(start),stamp(end))).fetchall()
        except (OSError,sqlite3.Error):
            if (self.root/'data/hardware/tablepulse.sqlite3').exists():raise ValueError('Crossing history is unavailable; automatic approval is paused.')
            return []
        result=[]
        for row in events:
            event=json.loads(row[0]);score=event.get('confidence')
            flags=sorted(f for f in event.get('quality_flags',[]) if f!='LOW_CONFIDENCE' or
                         type(score) in (int,float) and math.isfinite(score) and 0<=score<.5)
            if flags or include_unflagged:result.append(dict(event_id=event.get('event_id',identity(row[0])),time=row[1],flags=flags,direction=event.get('direction','Crossing')))
        return result

    def crossing_flags(self,room,start,end):
        return sorted({f for event in self.crossing_events(room,start,end) for f in event['flags']})

    def evaluate(self,room,start,end,now):
        rows=self.assisted._rows(room,'sensor',start,end,as_of=now)
        if not rows:return None
        configs={r['configuration_version'] for r in rows};regime='automatic-'+sorted(configs)[0][:12]
        context=self.assisted.review_context(room=room,source='sensor',regime=regime,start=stamp(start),end=stamp(end),now=now)
        flags=sorted({f for r in rows for f in json.loads(r['quality_flags'])})
        reasons=list(context['blockers']);slots={r['slot'] for r in rows}
        if len(slots)<30:reasons.append('Fewer than 30 distinct five-second readings.')
        exceptional=[f for f in flags if not automatic_flag(f)]
        if exceptional:reasons.append('Sensor warning: '+', '.join(exceptional))
        if 'LEDGER_UNCERTAIN' in flags and any(':reconciliation:' not in r['session'] for r in rows):
            reasons.append('A verified starting count is required for this ledger session.')
        event_flags=self.crossing_flags(room,start,end)
        if event_flags:reasons.append('Crossing warning: '+', '.join(event_flags))
        return dict(room=room,start=start,end=end,regime=regime,rows=rows,context=context,
                    flags=flags,reasons=list(dict.fromkeys(reasons)),slots=len(slots))

    def tick(self,now=None,force=False):
        now=time.time() if now is None else now
        if not force and now-self.last_check<15:return
        if not self.lock.acquire(blocking=False):return
        try:
            self.last_check=now
            if self.analytics.collection is None:return
            end=int(now//300)*300
            with self.analytics.collection.connect() as db:
                watermark=db.execute("SELECT MAX(id),COUNT(*) FROM observations WHERE observed_at>=? AND observed_at<? AND ingested_at<=?",(end-86400,end,now)).fetchone()
            with self.planning.connect() as db:
                human_watermark=db.execute("SELECT MAX(recorded_at) FROM records WHERE json_extract(data,'$.review_method') IS NOT 'automatic'").fetchone()[0]
            signature=(end,*watermark,human_watermark)
            if not force and signature==self.last_signature:return
            with self.analytics.collection.connect() as db:
                periods=db.execute("SELECT DISTINCT s.room,CAST(o.observed_at/300 AS INTEGER)*300 AS start FROM observations o JOIN streams s USING(stream_id) WHERE s.source='sensor' AND o.observed_at>=? AND o.observed_at<? AND o.ingested_at<=? ORDER BY start DESC",(end-86400,end,now)).fetchall()
            for period in periods:
                room,start=period['room'],period['start'];decision=self.evaluate(room,start,start+300,now)
                if decision is None:continue
                rid='auto-count-'+identity(room+':'+str(start))
                old=next((r for r in load_reviews(self.root,now,room,'sensor') if r['record_id']==rid),None)
                # Never append an automatic approval over a human decision.
                human=any(r['data'].get('operator_attested') is True and r['valid_from']<start+300 and r['valid_to']>start
                          and set(r['data'].get('stream_ids',[]))&set(decision['context']['stream_ids'])
                          for r in load_reviews(self.root,now,room,'sensor'))
                accepted=not decision['reasons'] and not human
                if not accepted and old is None:continue
                if old and old['data']['accepted']==accepted:continue
                data=dict(reviewed_by='Automatic technical checks',review_method='automatic',policy_version=POLICY_VERSION,
                          operator_attested=False,accepted=accepted,domains=['counts'],stream_ids=decision['context']['stream_ids'],
                          evidence=('Automatic technical approval for provisional forecasts; physical accuracy is unvalidated. '
                                    if accepted else 'Automatic approval withdrawn: '+('; '.join(decision['reasons']) or 'human review takes precedence.')))
                if accepted and decision['flags']:data['accepted_quality_flags']=decision['flags']
                entry=dict(kind='review',record_id=rid,revision=old['revision']+1 if old else 1,
                           room=room,source='sensor',target='people_present',regime=old['regime'] if old else decision['regime'],
                           known_at=stamp(now-.000001),valid_from=stamp(start),valid_to=stamp(start+300),data=data)
                self.planning.import_records([entry],now,allow_automatic=True)
            self.last_signature=signature
            self.last_error=None
        except (OSError,sqlite3.Error,ValueError,KeyError,TypeError) as exc:
            self.last_error='Automatic approval paused; review local recording and storage.'
        finally:self.lock.release()

    def issues(self,room='room-1',days=7,now=None,*,include_cleared=False):
        now=time.time() if now is None else now;self.assisted._scope(room,'sensor')
        if type(days) is not int or days not in (1,7,30):raise ValueError('Choose 1, 7 or 30 days.')
        start=now-days*86400;end=int(now//300)*300;issues=[]
        from .notice_resolution import pending_gap_issues
        issues.extend(pending_gap_issues(self.root,room,start,now))
        candidate_path=self.root/'data/hardware/crossing_review_candidates.json'
        if candidate_path.exists():
            for candidate in json.loads(candidate_path.read_text()):
                at=timestamp(candidate['time'])
                if candidate['room']!=room or not start<=at<=now:continue
                period=int(at//300)*300
                issues.append(dict(candidate,kind='missed_crossing',start=stamp(period),end=stamp(period+300),
                                   observation_time=None,evidence_at=at))
        events=self.crossing_events(room,start-300,now,include_unflagged=True)
        for event in events:
            if not event['flags'] or timestamp(event['time'])<start:continue
            at=timestamp(event['time']);period=int(at//300)*300
            issues.append(dict(issue_id='crossing-'+identity(event['event_id']),kind='flagged_crossing',
                               title=event['direction']+' crossing needs review',time=event['time'],start=stamp(period),end=stamp(period+300),
                               reason=', '.join(event['flags']),observation_time=event['time'],
                               evidence_at=at,
                               recommendation=recommendation(flags=event['flags'],events=[event])))
        for audit in self.assisted._audits(room,'sensor',now):
            p=audit['data']
            if audit['valid_from']<start or p.get('measured_count') is None or p['measured_count']==p['manual_count']:continue
            at=audit['valid_from'];period=int(at//300)*300
            issues.append(dict(issue_id='audit-'+identity(audit['record_id']+':'+str(audit['revision'])),kind='count_mismatch',
                               title=f"{p['measured_count']:g} recorded · {p['manual_count']:g} actual",time=stamp(at),
                               start=stamp(period),end=stamp(period+300),reason=p['conditions'],observation_time=stamp(at),
                               evidence_at=max(audit['known_at'],audit['recorded_at']),
                               recommendation=recommendation(p['measured_count'],p['manual_count'],
                                   events=[e for e in events if at-300<=timestamp(e['time'])<=at])))
        if self.analytics.collection:
            with self.analytics.collection.connect() as db:
                periods=db.execute("SELECT DISTINCT CAST(o.observed_at/300 AS INTEGER)*300 AS start FROM observations o JOIN streams s USING(stream_id) WHERE s.room=? AND s.source='sensor' AND o.observed_at>=? AND o.observed_at<? AND o.ingested_at<=? AND o.quality_ok=0 ORDER BY start DESC",(room,start,end,now)).fetchall()
            for row in periods:
                at=row['start'];decision=self.evaluate(room,at,at+300,now)
                if not decision or not decision['reasons']:continue
                reasons=decision['reasons']
                if reasons==['A saved review overlaps this period. Revise that review instead of creating a conflict.']:continue
                key='period-'+identity(room+':'+str(at)+':'+','.join(decision['context']['stream_ids']))
                bound_counts={r['count'] for r in decision['rows'] if 'COUNT_OUT_OF_BOUNDS' in json.loads(r['quality_flags'])}
                issues.append(dict(issue_id=key,kind='flagged_period',title='Flagged sensor period',time=stamp(at),
                                   start=stamp(at),end=stamp(at+300),reason=' '.join(reasons),observation_time=None,
                                   stream_ids=decision['context']['stream_ids'],
                                   evidence_at=max(r['ingested_at'] for r in decision['rows']),
                                   recommendation=recommendation(measured=0 if bound_counts=={0} else None,flags=decision['flags'],
                                       events=[e for e in events if at<=timestamp(e['time'])<at+300])))
        with self.planning.connect() as db:
            actions=[dict(r) for r in db.execute('SELECT * FROM review_queue_actions WHERE created_at<=? ORDER BY id',(now,))]
        latest={r['issue_id']:r for r in actions}
        # A saved human period decision is itself a completed review, including
        # decisions imported through the detailed editor. Queue acknowledgement
        # must not depend on a second write or on which form saved the result.
        completed=[r for r in load_reviews(self.root,now,room,'sensor')
                   if r['target']=='people_present' and r['valid_to']<=now
                   and r['data'].get('operator_attested') is True
                   and 'counts' in r['data'].get('domains',['counts'])]
        for issue in issues:
            action=latest.get(issue['issue_id'])
            covered=[r for r in completed
                     if r['valid_from']<=timestamp(issue['start']) and r['valid_to']>=timestamp(issue['end'])
                     and issue['evidence_at']<=max(r['known_at'],r['recorded_at'])]
            if covered:
                streams=set(issue.get('stream_ids',[]))
                if not streams and self.analytics.collection:
                    streams={r['stream_id'] for r in self.assisted._rows(room,'sensor',timestamp(issue['start']),
                                                                        timestamp(issue['end']),as_of=now)}
                covered=[r for r in covered if streams and streams<=set(r['data'].get('stream_ids',[]))]
                review=max(covered,key=lambda r:max(r['known_at'],r['recorded_at']),default=None)
                if review and (not action or max(review['known_at'],review['recorded_at'])>action['created_at']):
                    action=dict(issue_id=issue['issue_id'],state='reviewed',note=review['data'].get('evidence',''),
                                reviewed_by=review['data']['reviewed_by'],created_at=max(review['known_at'],review['recorded_at']),
                                record_id=review['record_id'],revision=review['revision'])
            issue['state']=action['state'] if action else 'open'
            issue['review']=action
            if action and action['state']=='cleared' and issue['evidence_at']>action['created_at']:
                issue['state']='open';issue['review']=None
        if not include_cleared:issues=[i for i in issues if i['state']!='cleared']
        # Only the physical ledger supplies live correction status. Populated
        # Planning workspaces have their own root and cannot adjust this ledger.
        ledger=self.root/'data/hardware/tablepulse.sqlite3'
        corrections={}
        if ledger.exists():
            from occupancy_counter.hardware.store import ReadOnlyStore
            with ReadOnlyStore(ledger).connect() as db:
                if db.execute("SELECT 1 FROM sqlite_master WHERE name='reviewed_crossings'").fetchone():
                    corrections={r['issue_id']:dict(r) for r in db.execute('SELECT * FROM reviewed_crossings WHERE room_id=?',(room,))}
        for issue in issues:
            issue['count_correction']=corrections.get(issue['issue_id'])
            issue['can_confirm_crossing']=ledger.exists() and issue['kind'] in ('missed_crossing','sensor_gap','flagged_period','count_mismatch') and not issue['count_correction']
            if issue['count_correction']:
                c=issue['count_correction']
                if not issue['review']:
                    issue['state']='reviewed'
                    issue['review']=dict(reviewed_by=c['reviewed_by'],note=c['note'],created_at=timestamp(c['created_at']))
        from .notice_resolution import sync_resolutions
        sync_resolutions(self.root,self.planning,room,issues)
        issues.sort(key=lambda r:r['time'],reverse=True)
        return dict(room=room,days=days,total=len(issues),open=sum(i['state']=='open' for i in issues),issues=issues,
                    automatic_approval=True,policy_version=POLICY_VERSION)

    def review_issue(self,payload,now=None):
        now=time.time() if now is None else now
        if not isinstance(payload,dict) or set(payload)-{'room','issue_id','state','note','reviewed_by'}:raise ValueError('Use the discrepancy review fields.')
        room=payload.get('room','room-1');issue_id=payload.get('issue_id');state=payload.get('state')
        if state not in ('reviewed','open'):raise ValueError('Choose reviewed or reopen.')
        if not any(i['issue_id']==issue_id for i in self.issues(room,30,now,include_cleared=True)['issues']):raise ValueError('This discrepancy changed or is unavailable. Refresh the queue.')
        note=optional_text(payload.get('note',''),'Review comment',1000);reviewer=text(payload.get('reviewed_by'),'Your name',100)
        self._mark_reviewed([issue_id],reviewer,note,now,state)
        self.issues(room,30,now,include_cleared=True)
        return dict(message=('Review saved. Removed from Needs review. Original evidence stays in history; this does not approve the period or change the room count.' if state=='reviewed' else 'Flag reopened for review.'))

    def bulk_review(self,payload,now=None):
        """Acknowledge or archive queue items, without approving source history."""
        now=time.time() if now is None else now
        if not isinstance(payload,dict) or set(payload)-{'room','days','action','reviewed_by'}:
            raise ValueError('Use the bulk review fields.')
        room=payload.get('room','room-1');days=payload.get('days',7)
        action=payload.get('action');reviewer=text(payload.get('reviewed_by'),'Signed-in account',100)
        if action not in ('mark_reviewed','clear_reviewed'):
            raise ValueError('Choose mark reviewed or clear reviewed.')
        queue=self.issues(room,days,now)
        source_state='open' if action=='mark_reviewed' else 'reviewed'
        ids=[i['issue_id'] for i in queue['issues'] if i['state']==source_state]
        state='reviewed' if action=='mark_reviewed' else 'cleared'
        note=('Marked reviewed using the bulk review control. Original evidence retained.'
              if action=='mark_reviewed' else 'Archived from the reviewed list. Original evidence retained.')
        self._mark_reviewed(ids,reviewer,note,now,state)
        self.issues(room,days,now,include_cleared=True)
        return dict(room=room,days=days,action=action,updated=len(ids),issue_ids=ids,
                    message=(f'{len(ids)} flags marked reviewed. The Needs review list is updated.'
                             if action=='mark_reviewed' else f'{len(ids)} reviewed flags cleared. Find them under Archived.'))

    def clear_issues(self,payload,now=None):
        """Archive existing list entries without changing reviews or readings."""
        now=time.time() if now is None else now
        if not isinstance(payload,dict) or set(payload)-{'room','reviewed_by'}:
            raise ValueError('Use the flagged-list clear fields.')
        room=payload.get('room','room-1');reviewer=text(payload.get('reviewed_by'),'Signed-in account',100)
        issues=self.issues(room,30,now)['issues']
        ids=[i['issue_id'] for i in issues]
        self._mark_reviewed(ids,reviewer,'Cleared from flagged-reading lists at the operator’s request. Evidence retained.',now,state='cleared')
        return dict(room=room,cleared=len(ids),issue_ids=ids,
                    message='Flagged-reading lists cleared. Saved reviews, count audits and sensor history are retained.')

    def _mark_reviewed(self,issue_ids,reviewer,note,now,state='reviewed'):
        with self.planning.connect() as db:
            for issue_id in set(issue_ids):
                old=db.execute('SELECT state,note,reviewed_by FROM review_queue_actions WHERE issue_id=? ORDER BY id DESC LIMIT 1',(issue_id,)).fetchone()
                if old and tuple(old)==(state,note,reviewer) and state!='cleared':continue
                db.execute('INSERT INTO review_queue_actions(issue_id,state,note,reviewed_by,created_at) VALUES(?,?,?,?,?)',(issue_id,state,note,reviewer,now))

    def save_result(self,payload,*,period=False,now=None):
        """Save an operator result, then acknowledge only its related queue items.

        Acknowledging a flag never makes a bad observation eligible for forecasts.
        All scope checks happen before the append-only result is committed.
        """
        now=time.time() if now is None else now
        if not isinstance(payload,dict):raise ValueError('Use the count-review form fields.')
        payload=dict(payload);issue_id=payload.pop('issue_id',None)
        room=payload.get('room','room-1');source=payload.get('source','sensor')
        issues=self.issues(room,30,now)['issues'] if source=='sensor' else []
        linked=next((i for i in issues if i['issue_id']==issue_id),None) if issue_id else None
        if issue_id and linked is None:raise ValueError('This flag changed or belongs to another room/source. Refresh the queue.')
        related=[]
        if period:
            start=moment(payload.get('start'),'Review start');end=moment(payload.get('end'),'Review end')
            if linked and not (start<=timestamp(linked['start']) and timestamp(linked['end'])<=end):
                raise ValueError('The saved period must cover the selected flag. Reload its review period.')
            related=[i['issue_id'] for i in issues if start<=timestamp(i['start']) and timestamp(i['end'])<=end]
        elif source=='sensor':
            # Resolve the measurement on the server, just as the audit writer does.
            old=next((a for a in self.assisted._audits(room,source,now) if a['record_id']==payload.get('record_id')),None)
            if old:point=old['valid_from']
            else:
                if self.analytics.collection is None:raise ValueError('Recorded count history is unavailable.')
                with self.analytics.collection.connect() as db:
                    row=db.execute('SELECT o.observed_at FROM observations o JOIN streams s USING(stream_id) WHERE o.id=? AND s.room=? AND s.source=? AND o.ingested_at<=?',
                                   (payload.get('observation_id'),room,source,now)).fetchone()
                if row is None:raise ValueError('Choose a recorded reading for this flag.')
                point=row[0]
            def matches(issue):
                if issue['observation_time']:
                    distance=abs(point-timestamp(issue['observation_time']))
                    return distance<=30 if issue['kind']=='flagged_crossing' else distance<.001
                return timestamp(issue['start'])<=point<timestamp(issue['end'])
            if linked and not matches(linked):raise ValueError('This reading does not match the selected flag. Reload its recorded count.')
            related=[i['issue_id'] for i in issues if matches(i)]
        result=(self.assisted.save_review if period else self.assisted.save_audit)(payload,now)
        if source=='sensor' and not period:
            saved=result['saved'][0]
            related.append('audit-'+identity(saved['record_id']+':'+str(saved['revision'])))
        note=payload.get('evidence' if period else 'note','').strip()
        self._mark_reviewed(related,payload['reviewed_by'].strip(),note,now)
        if source=='sensor':self.issues(room,30,now,include_cleared=True)
        result['reviewed_issue_ids']=related
        result['message']+=' Reviewed items were removed from Needs review; original evidence is retained.'
        return result

    def status(self,room='room-1',sensors=None,now=None):
        now=time.time() if now is None else now;self.assisted._scope(room,'sensor')
        if sensors is None:
            from occupancy_counter.ui.sensors import sensor_snapshot
            sensors=sensor_snapshot(self.root)
        nodes=[n for n in sensors.get('devices',[]) if n.get('room_id')==room]
        reasons=[]
        if sensors.get('receiver_online') is not True:reasons.append('Local sensor receiver is unavailable.')
        if not nodes:reasons.append('No doorway sensor is registered for this room.')
        for node in nodes:
            name=node.get('node_id','Sensor');diag=node.get('diagnostics',{})
            if node.get('online') is not True:reasons.append(name+' is offline; waiting for a fresh heartbeat.')
            elif node.get('state')!='ready':reasons.append(name+' is not ready: '+str(node.get('state','unknown'))+'.')
            if diag.get('lost_events',0) or node.get('sequence_gap'):reasons.append(name+' has missing crossing events.')
            if diag.get('queued_events',0):reasons.append(name+' is still sending buffered events.')
            if diag.get('calibrated') is False:reasons.append(name+' needs calibration.')
            if diag.get('sensor_ready') is False:reasons.append(name+' is not producing ready sensor frames.')
            quality=node.get('sensor_quality',{})
            if quality.get('notice_uncertain',quality.get('uncertain')):
                if quality.get('monitor') and quality['monitor'].get('gap_end_ms') is None:
                    reasons.append(name+' sensor report is still open; check sensor health.')
                else:reasons.append(name+' has an unresolved room-count discrepancy.')
            elif quality.get('monitor') and node.get('counting_coverage_usable') is False:
                reasons.append(name+' coverage needs attention; check the live zones.')
        sensor_attention=bool(reasons)
        forecast=self.analytics.forecast(room,'sensor','last_value',now)
        forecast_available=bool(forecast.get('points'))
        if not forecast_available:reasons.append(forecast['message'])
        if self.last_error:reasons.append(self.last_error)
        if not forecast_available:title='Forecast unavailable'
        elif sensor_attention:title='Forecast available · sensor needs attention'
        elif reasons:title='Forecast available · review needs attention'
        else:title='Sensor history ready'
        return dict(room=room,automatic_approval=True,policy_version=POLICY_VERSION,blocked=not forecast_available,
                    forecast_available=forecast_available,sensor_attention=sensor_attention,needs_attention=bool(reasons),
                    severity='critical' if reasons and (not nodes or any(n.get('online') is not True for n in nodes) or not sensors.get('receiver_online')) else 'warning' if reasons else 'ok',
                    title=title,reasons=list(dict.fromkeys(reasons)),
                    forecast_status=forecast['status'],readiness=forecast['readiness'],last_check=stamp(now),
                    review_url='/planning?room='+room+'&source=sensor#discrepancyQueueSection',sensor_url='/zones')
