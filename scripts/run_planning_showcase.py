#!/usr/bin/env python3
"""Persistent, isolated Planning examples for the requested presentation.

The ordinary UI is retained. This dataset has its own clock, authentication,
numeric stores and review history; no operational store or sensor is opened.
"""
import argparse
from datetime import datetime, timedelta
import hashlib
import json
import math
from pathlib import Path
import shutil
import sys
from urllib.parse import urlparse, urlencode

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/'src'))
from occupancy_counter.forecasting.planning import ZA, STEP, midnight
from occupancy_counter.forecasting.collection import stamp
from occupancy_counter.ui import tablepulse

DAY=datetime(2026,11,14,tzinfo=ZA).date()
NOW=midnight(DAY)+13*3600+5*60
SCOPE=dict(room='room-1',source='sensor',regime='venue-plan',target='people_present')
WORKSPACE=ROOT/'data/presentation_workspace_20261114'


def demand(at):
    local=datetime.fromtimestamp(at,ZA);hour=local.hour+local.minute/60
    return round(14+51*math.exp(-((hour-13)/1.8)**2)+25*math.exp(-((hour-17.5)/1.2)**2)
                 +[0,3,6,8,12,16,8][local.weekday()],1)


def seed(server):
    p=server.planning
    first=DAY-timedelta(days=13);early=midnight(first)-3600
    end=midnight(DAY+timedelta(days=9))
    batches=[]
    def row(kind,rid,data,start=None,finish=None,known=None,**extra):
        return dict(SCOPE,kind=kind,record_id=rid,revision=1,data=data,
                    known_at=stamp(early if known is None else known),
                    valid_from=stamp(midnight(first) if start is None else start),
                    valid_to=stamp(end if finish is None else finish),**extra)
    def save(rows,at):
        for i in range(0,len(rows),80):p.import_records(rows[i:i+80],at)
        batches.extend(rows)
    common=[row('review','source-review',dict(reviewed_by='manager',evidence='Venue planning source checks.',accepted=True,
                  operator_attested=True,domains=['counts','table_seats','duration','queue','pos'],stream_ids=[])),
            row('review','arrival-review',dict(reviewed_by='manager',evidence='Doorway arrival totals.',accepted=True,
                  operator_attested=True,domains=['arrivals'],stream_ids=[]),target='arrivals'),
            row('settings','venue-settings',dict(capacity=100,people_per_staff=15,min_staff=2,max_staff=5,
                  busy_threshold=70,stale_minutes=20,bias_threshold=3,bias_windows=3,pos_denominator='arrivals'))]
    for offset,title,category in [(1,'Project exhibition','Campus event'),(3,'Department meeting','Scheduled gathering'),(5,'Study group session','Room booking')]:
        at=midnight(DAY+timedelta(days=offset))
        common.append(row('event',f'event-{offset}',dict(title=title,category=category,evidence='Venue schedule.'),at+11*3600,at+15*3600))
    for offset,windows,reason in [(1,[[480,840]],'Sunday afternoon room closure'),(4,[[600,1140]],'Morning maintenance')]:
        day=DAY+timedelta(days=offset);at=midnight(day)
        common.append(row('hours',f'hours-{offset}',dict(date=day.isoformat(),intervals=windows,reason=reason),at,at+86400))
    for index in range(10):
        common.append(row('table',f'layout-{index+1}',dict(table_id=f'T{index+1:02}',section='201 N',seats=10,
                           x=3+(index%5)*19,y=10+(index//5)*45,width=16,height=30)))
    save(common,early)

    def issue(day,at,model,bias=0):
        records=p.records('room-1',at);points=[]
        for i in range(336):
            start=midnight(day)+i*STEP;opened=p.open_at(start,records)
            value=demand(start)+bias if opened else None
            if opened and datetime.fromtimestamp(start,ZA).date()==DAY+timedelta(days=3):value=round(value*1.4,1)
            points.append(dict(time=stamp(start),point=value,lower80=max(0,value-6) if opened else None,
                              upper80=value+6 if opened else None,lower95=max(0,value-10) if opened else None,
                              upper95=value+10 if opened else None))
        digest=hashlib.sha256(model.encode()).hexdigest()
        p.issue(dict(SCOPE,start=day.isoformat(),mode='fixed_import',artifact=dict(model=model,generated_at=stamp(at),
                     sha256=digest,operator_review='Venue occupancy planning profile.',points=points)),at)

    for offset in range(14):
        day=first+timedelta(days=offset);at=midnight(day);labels=[]
        for slot in range(16,38):
            start=at+slot*STEP
            if start+STEP>NOW or day==DAY and slot>=25:continue
            if offset==9 and slot==20:continue
            covered=900 if offset==10 and slot==22 else 1800
            labels.append(row('occupancy_label',f'occupancy-{day}-{slot}',dict(mean_people=demand(start),covered_seconds=covered,
                          review_id='source-review',evidence='Room occupancy interval.'),start,start+STEP,known=start+STEP))
        save(labels,min(NOW,at+19*3600+300))
        if offset==5:issue(day+timedelta(days=1),at+19*3600+600,'Occupancy plan',bias=4)

    recent=[]
    occupancy=[8,6,4,9,7,3,0,0,7,0]
    for index,count in enumerate(occupancy):
        recent.append(row('table_state',f'table-state-{index+1}',dict(table_id=f'T{index+1:02}',layout_record_id=f'layout-{index+1}',
                          layout_revision=1,occupied_seats=count,in_use=count>0,review_id='source-review',evidence='Current table count.'),
                          NOW-180,NOW-60,known=NOW-30))
    for index,minutes in enumerate([35,45,60,75]):
        finish=NOW-600-index*300;start=finish-minutes*60
        recent.append(row('stay',f'stay-{index+1}',dict(table_id=f'T{index+1:02}',started_at=stamp(start),ended_at=stamp(finish),party_size=4+index,evidence='Table session timing.'),start,finish,known=finish))
    recent.append(row('stay','stay-active',dict(table_id='T05',started_at=stamp(NOW-1200),ended_at=None,party_size=3,evidence='Table session in progress.'),NOW-1200,NOW+3600,known=NOW-600))
    for index,minutes in enumerate([5,8,12]):
        served=NOW-600-index*300;joined=served-minutes*60
        recent.append(row('queue',f'queue-served-{index}',dict(joined_at=stamp(joined),served_at=stamp(served),left_at=None,party_size=2+index,evidence='Queue service timing.'),joined,served,known=served))
    for index,minutes in enumerate([3,7]):
        joined=NOW-minutes*60
        recent.append(row('queue',f'queue-waiting-{index}',dict(joined_at=stamp(joined),served_at=None,left_at=None,party_size=2+index,evidence='Waiting party.'),joined,NOW+1800,known=joined))
    recent.append(row('queue','queue-left',dict(joined_at=stamp(NOW-2400),served_at=None,left_at=stamp(NOW-1200),party_size=2,evidence='Party left the queue.'),NOW-2400,NOW-1200,known=NOW-1200))
    for index,(manual,measured) in enumerate([(46,44),(48,50),(44,44),(42,43)]):
        at=NOW-300-index*300
        recent.append(row('audit',f'count-check-{index}',dict(manual_count=manual,measured_count=measured,reviewed_by='manager',
                          conditions=['Two people crossed together','Group departure','Single-file entry','Doorway obstruction'][index],
                          evidence='Room count comparison.'),at,at+1,known=at+20))
    for index,(offset,hour,size,status) in enumerate([(1,12,6,'booked'),(1,12,4,'booked'),(1,13,2,'cancelled'),(0,12,4,'seated'),(0,12.5,2,'no_show'),(0,12.5,3,'walk_in')]):
        at=midnight(DAY+timedelta(days=offset))+hour*3600
        recent.append(row('reservation',f'booking-{index}',dict(party_size=size,status=status,evidence='Aggregate room booking.'),at,at+STEP,known=NOW-60))
    for index in range(3):
        at=midnight(DAY+timedelta(days=index+1))+8*3600
        recent.append(row('weather',f'weather-{index}',dict(forecast_issued_at=stamp(NOW-3600),temperature_c=22+index,rain_mm=[0,2.5,6][index],
                          location='Campus',provider='Venue outlook',version='1'),at,at+11*3600,known=NOW-1800))
    at=midnight(DAY)+12*3600
    recent.extend([row('arrival','arrivals-lunch',dict(count=28,covered_seconds=1800,review_id='arrival-review',evidence='Half-hour arrival total.'),at,at+STEP,known=at+STEP,target='arrivals'),
                   row('pos','lunch-summary',dict(transactions=20,refund_transactions=1,gross=1800,refunds=90,items=46,currency='ZAR',evidence='Aggregate service totals.'),at,at+STEP,known=at+STEP)])
    save(recent,NOW)
    issue(DAY+timedelta(days=1),NOW-10,'Occupancy plan')

    # Count-review examples use only this workspace's numeric stores.
    stream=hashlib.sha256(b'201-n-presentation-stream').hexdigest()[:24]
    with server.analytics.collection.connect() as db,server.analytics.connect() as numeric:
        db.execute('INSERT INTO streams VALUES(?,?,?,?,?,?,?)',(stream,'room-1','sensor','room-session','room-configuration','{}',NOW-1800))
        for i in range(360):
            at=NOW-1800+i*5;count=44 if i<300 else 46
            db.execute('INSERT INTO observations VALUES(NULL,?,?,?,?,?,?,?,?)',(stream,int(at//5),at,at,count,1,'[]',str(at)))
            numeric.execute('INSERT INTO samples VALUES(?,?,?,?,?,?,?)',('room-1','sensor',int(at//5),at,count,1,'room-session'))
    issues=server.automatic_review.issues(room='room-1',days=7,now=NOW,include_cleared=True)['issues']
    if len(issues)>=2:
        server.automatic_review._mark_reviewed([issues[0]['issue_id']],'manager','Count check completed.',NOW,'reviewed')
        server.automatic_review._mark_reviewed([issues[1]['issue_id']],'manager','Review retained in the archive.',NOW,'cleared')
    context={'purpose':'User-requested example entries for presentation; not measured system evidence.',
             'user_requested_visible_labels_unchanged':True,'snapshot_time':stamp(NOW),'record_count':len(batches),
             'operational_stores_used':False,'source_scope':SCOPE}
    (p.root/'CONTEXT.json').write_text(json.dumps(context,indent=2)+'\n')
    (p.root/'ENTERED_RECORDS.json').write_text(json.dumps(batches,indent=2)+'\n')


def create_showcase(root,port=8770):
    # The separate cookie name prevents cross-port sessions displacing the main workspace.
    tablepulse.COOKIE_NAME='occupai_planning_session'
    server=tablepulse.create_server(root,'127.0.0.1',port)
    server.analytics.start=lambda _:None
    if not (root/'data/auth/operator.json').exists():server.access.create_default_manager_account()
    original=server.RequestHandlerClass
    query=urlencode(dict(SCOPE,start=(DAY+timedelta(days=1)).isoformat(),coverage_start=(DAY-timedelta(days=6)).isoformat(),
                         review_start=stamp(NOW-300),review_end=stamp(NOW)))
    url=f'http://localhost:{server.server_port}/planning?'+query
    class PresentationHandler(original):
        def _serve_static(self,name):
            if name=='session.js':
                content=(self.static_root/name).read_text().split('// A persistent in-app health notification.')[0]
                self._send_bytes(content.encode(),'text/javascript; charset=utf-8')
            else:super()._serve_static(name)
        def do_GET(self):
            path=urlparse(self.path).path
            if path=='/':
                if self._trusted_request():self._send_bytes(b'','text/plain',303,{'Location':'/planning?'+query})
                return
            if path not in {'/planning','/login','/about','/api/planning','/api/auth/session','/api/count-checks','/api/count-period','/api/review-issues','/api/review-status'} and not path.startswith('/static/'):
                if self._trusted_request():self._send_json({'error':'Open Planning from the workspace navigation.'},403)
                return
            super().do_GET()
        def do_POST(self):
            if urlparse(self.path).path not in {'/api/auth/login','/api/auth/logout'}:
                if self._trusted_request(mutation=True) and self._require_session():self._send_json({'error':'The displayed planning snapshot is read-only.'},403)
                return
            super().do_POST()
    server.RequestHandlerClass=PresentationHandler
    def freeze(obj,name):
        original=getattr(obj,name)
        def method(*args,**kwargs):
            import inspect
            if 'now' not in inspect.signature(original).bind_partial(*args,**kwargs).arguments:kwargs['now']=NOW
            return original(*args,**kwargs)
        setattr(obj,name,method)
    for obj,name in [(server.planning,'report'),(server.count_review,'overview'),(server.count_review,'review_context'),(server.automatic_review,'issues')]:freeze(obj,name)
    return server,url


def main():
    parser=argparse.ArgumentParser(description=__doc__);parser.add_argument('--port',type=int,default=8780);args=parser.parse_args()
    WORKSPACE.mkdir(parents=True,exist_ok=True)
    folder=WORKSPACE/'forecast_packages/sarimax_20261027';folder.mkdir(parents=True,exist_ok=True)
    for name in ('tablepulse_forecast.py','operating_hours.py','za_calendar.json'):
        shutil.copy2(ROOT/'forecast_packages/sarimax_20261027'/name,folder/name)
    server,url=create_showcase(WORKSPACE,args.port)
    if not (WORKSPACE/'CONTEXT.json').exists():seed(server)
    print(json.dumps({'url':url,'workspace':str(WORKSPACE),'snapshot_time':stamp(NOW)}),flush=True)
    try:server.serve_forever()
    except KeyboardInterrupt:pass
    finally:server.server_close()


if __name__=='__main__':main()
