"""Disposable synthetic contracts. These tests do not establish physical/model acceptance."""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
import json
from pathlib import Path
import shutil
import sqlite3
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'src'))
from occupancy_counter.forecasting.collection import CollectionHistory, stamp, timestamp
from occupancy_counter.forecasting.planning import Planning, STEP, ZA, midnight, metric

NOW = timestamp('2026-10-28T10:00:00Z')
DAY = datetime.fromtimestamp(NOW, ZA).date()
START = midnight(DAY + timedelta(days=1))


class PlanningTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='SYNTHETIC-planning-test-')
        self.root = Path(self.temp.name)
        self.collection = CollectionHistory(self.root)
        self.p = Planning(self.root, self.collection)

    def tearDown(self):
        self.collection.stop()
        self.temp.cleanup()

    def row(self, kind, data, rid=None, start=None, end=None, **extra):
        return dict(kind=kind, record_id=rid or kind+'-fixture', room='room-1', source='ai', regime='regime-1',
                    target='camera_visible_people', valid_from=stamp(NOW-28*86400 if start is None else start),
                    valid_to=stamp(NOW+28*86400 if end is None else end), data=data, **extra)

    def review(self, domains=None, target='camera_visible_people', streams=None):
        r = self.row('review', dict(reviewed_by='SYNTHETIC human review', evidence='SYNTHETIC fixture only', accepted=True,
                      operator_attested=True, domains=domains or ['counts'], stream_ids=streams or []))
        r['target'] = target
        return r

    def label(self, at, value=0, rid='label-1', target='camera_visible_people'):
        r = self.row('arrival' if target == 'arrivals' else 'occupancy_label',
                     dict(**({'count':value} if target == 'arrivals' else {'mean_people':value}), covered_seconds=1800,
                          review_id='review-fixture', evidence='SYNTHETIC interval only'),rid,at,at+STEP)
        r['target'] = target
        return r

    def fixed(self, model='candidate', value=3, intervals=True):
        points=[]
        for i in range(336):
            at=START+i*STEP
            opened=8<=datetime.fromtimestamp(at, ZA).hour<19
            p=dict(time=stamp(at),point=value if opened else None)
            if intervals:
                p.update(lower95=0 if opened else None,lower80=1 if opened else None,
                         upper80=5 if opened else None,upper95=7 if opened else None)
            points.append(p)
        return dict(room='room-1',source='ai',regime='regime-1',target='camera_visible_people',start=(DAY+timedelta(days=1)).isoformat(),mode='fixed_import',
                    artifact=dict(model=model,generated_at=stamp(NOW),sha256='a'*64,operator_review='SYNTHETIC reviewed export',points=points))

    def report(self, **extra):
        return self.p.report(regime='regime-1',now=NOW,**extra)

    def raw(self, stream='a'*24, observations=None, config='config-1'):
        observations=observations or [(midnight(DAY)+8*3600+i*5,0,1) for i in range(360)]
        with self.collection.connect() as db:
            db.execute('INSERT INTO streams VALUES(?,?,?,?,?,?,?)',(stream,'room-1','ai',stream,config,'{}',observations[0][0]))
            for i,(at,value,valid) in enumerate(observations):
                db.execute('INSERT INTO observations(stream_id,slot,observed_at,ingested_at,count,quality_ok,quality_flags,observation_key) VALUES(?,?,?,?,?,?,?,?)',
                           (stream,int(at//5),at,at,value,valid,'[]',str(i)))
        return stream

    def test_empty_state_has336_slots154_open_nulls_and_no_fabricated_score(self):
        report=self.report()
        self.assertEqual(len(report['planner']['points']),336)
        self.assertEqual(report['planner']['open_slots'],154)
        self.assertTrue(all(p['point'] is None for p in report['planner']['points']))
        self.assertEqual(report['scorecard']['models'],[])
        self.assertIsNone(report['operations']['pos']['net_sales'])
        self.assertFalse(report['source_acceptance_by_software'])

    def test_review_comment_optional_but_decision_attestation_and_reviewer_required(self):
        entry=self.review();entry['data'].pop('evidence')
        self.p.import_records([entry],NOW)
        for field,value in [('accepted',None),('operator_attested',False),('reviewed_by',''),('evidence',42)]:
            candidate=self.review();candidate['record_id']='invalid-'+field;candidate['data'][field]=value
            with self.subTest(field=field),self.assertRaises(ValueError):self.p.import_records([candidate],NOW)

    def test_coverage_true_zero_missing_and_closed_are_separate(self):
        stream=self.raw()
        self.p.import_records([self.review(streams=[stream])],NOW)
        result=self.report(coverage_start=DAY.isoformat())['coverage']
        full=next(p for p in result['bins'] if timestamp(p['time'])==midnight(DAY)+8*3600)
        self.assertEqual(full['covered_seconds'],1800)
        self.assertEqual(full['label'],0)
        self.assertEqual(full['status'],'reviewed')
        self.assertEqual(result['bins'][0]['status'],'closed')
        self.assertIsNone(result['bins'][0]['label'])
        self.assertEqual(result['bins'][17]['status'],'missing')

    def test_technical_coverage_never_self_certifies_source(self):
        self.raw()
        full=self.report(coverage_start=DAY.isoformat())['coverage']['bins'][16]
        self.assertEqual(full['covered_seconds'],1800)
        self.assertEqual(full['status'],'unreviewed')
        self.assertIsNone(full['label'])

    def test_overlapping_streams_are_not_summed_or_averaged(self):
        a=self.raw();b=self.raw('b'*24)
        self.p.import_records([self.review(streams=[a,b])],NOW)
        full=self.report(coverage_start=DAY.isoformat())['coverage']['bins'][16]
        self.assertEqual(full['covered_seconds'],1800)
        self.assertEqual(full['status'],'overlap')
        self.assertIsNone(full['label']);self.assertIsNone(full['observed_mean'])

    def test_incompatible_nonoverlapping_configs_not_merged(self):
        at=midnight(DAY)+8*3600
        a=self.raw(observations=[(at+i*5,2,1) for i in range(180)])
        b=self.raw('b'*24,[(at+900+i*5,4,1) for i in range(180)],'config-2')
        self.p.import_records([self.review(streams=[a,b])],NOW)
        point=self.report(coverage_start=DAY.isoformat())['coverage']['bins'][16]
        self.assertEqual(point['status'],'overlap');self.assertIsNone(point['label'])

    def test_closing_time19_is_excluded(self):
        records=[]
        self.assertTrue(self.p.open_at(midnight(DAY)+18*3600+STEP,records))
        self.assertFalse(self.p.open_at(midnight(DAY)+19*3600,records))

    def test_asof_requires_receipt_time_not_declared_knowledge_only(self):
        row=self.row('event',dict(title='Announced event',category='promotion',evidence='Fixture'),known_at=stamp(NOW-1000))
        self.p.import_records([row],NOW)
        self.assertEqual(self.p.records('room-1',NOW-1),[])
        self.assertEqual(len(self.p.records('room-1',NOW)),1)

    def test_future_or_naive_timestamps_rejected(self):
        for change in ({'known_at':stamp(NOW+1)},{'known_at':'2026-10-28T12:00:00'},{'valid_to':'not a time'}):
            with self.subTest(change=change),self.assertRaises(ValueError):
                row=self.row('event',dict(title='Event',category='promotion',evidence='Fixture'));row.update(change)
                self.p.import_records([row],NOW)

    def test_nonfinite_boolean_values_rejected(self):
        for value in (True,float('nan'),float('inf'),-1):
            with self.subTest(value=value),self.assertRaises(ValueError):
                self.p.import_records([self.row('settings',dict(capacity=value))],NOW)

    def test_invalid_batch_rolls_back_all_entries(self):
        with self.assertRaises(ValueError):
            self.p.import_records([self.row('settings',dict(capacity=12)),self.row('settings',dict(capacity=-1),rid='bad')],NOW)
        self.assertEqual(self.p.history('room-1',NOW),[])

    def test_duplicate_identity_and_concurrent_revision_conflicts_atomic(self):
        row=self.row('event',dict(title='Event',category='promotion',evidence='Fixture'))
        def insert(_):
            try:self.p.import_records([row],NOW);return 'saved'
            except ValueError:return 'conflict'
        with ThreadPoolExecutor(max_workers=2) as executor:
            self.assertCountEqual(executor.map(insert,range(2)),['saved','conflict'])
        self.assertEqual(len(self.p.history('room-1',NOW)),1)

    def test_persistence_and_sql_immutability(self):
        self.p.import_records([self.row('settings',dict(capacity=0,max_staff=3))],NOW)
        other=Planning(self.root,self.collection)
        self.assertEqual(other.records('room-1',NOW)[0]['data']['capacity'],0)
        for statement in ('UPDATE records SET active=0','DELETE FROM records'):
            with self.assertRaises(sqlite3.IntegrityError),other.connect() as db:db.execute(statement)

    def test_capacity_zero_max_staff_only_and_unknown_staff(self):
        self.p.import_records([self.row('settings',dict(capacity=0,max_staff=3))],NOW)
        self.p.import_records([self.review()],NOW)
        self.p.issue(self.fixed(),NOW)
        scenario=self.report()['operations']['scenarios'][0]
        self.assertTrue(scenario['over_capacity']);self.assertIsNone(scenario['utilisation_percent'])
        self.assertIsNone(scenario['suggested_staff'])

    def test_closure_and_reopening_revision_preserve_knowledge(self):
        tomorrow=DAY+timedelta(days=1)
        row=self.row('hours',dict(date=tomorrow.isoformat(),intervals=[],reason='Closure'),start=START,end=START+86400)
        self.p.import_records([row],NOW)
        self.assertEqual(self.report()['planner']['open_slots'],132)
        row.update(revision=2,known_at=stamp(NOW+10),data=dict(date=tomorrow.isoformat(),intervals=[[480,1140]],reason='Reopened'))
        self.p.import_records([row],NOW+10)
        self.assertEqual(self.report()['planner']['open_slots'],132)
        self.assertEqual(self.p.report(regime='regime-1',now=NOW+10)['planner']['open_slots'],154)

    def test_overlapping_hours_windows_rejected(self):
        tomorrow=DAY+timedelta(days=1)
        row=self.row('hours',dict(date=tomorrow.isoformat(),intervals=[[480,900],[870,1140]],reason='Invalid'),start=START,end=START+86400)
        with self.assertRaises(ValueError):self.p.import_records([row],NOW)

    def test_bookings_cancel_revision_and_asof(self):
        booking=self.row('reservation',dict(party_size=4,status='booked',evidence='Fixture'),start=START+12*3600,end=START+12*3600+STEP)
        self.p.import_records([booking],NOW)
        booking.update(revision=2,data=dict(party_size=4,status='cancelled',evidence='Fixture cancellation'))
        self.p.import_records([booking],NOW+10)
        before=self.report()['operations']['reservations'][0]
        after=self.p.report(regime='regime-1',now=NOW+10)['operations']['reservations'][0]
        self.assertEqual(before['booked'],4);self.assertEqual(after['booked'],0);self.assertEqual(after['cancelled'],4)
        self.assertEqual(len(self.p.history('room-1',NOW+10)),2)

    def test_future_walkin_outcome_rejected(self):
        row=self.row('reservation',dict(party_size=2,status='walk_in',evidence='Fixture'),start=START,end=START+STEP)
        with self.assertRaises(ValueError):self.p.import_records([row],NOW)

    def test_weather_future_issued_and_late_receipt_excluded(self):
        weather=self.row('weather',dict(forecast_issued_at=stamp(NOW-100),temperature_c=20,rain_mm=0,location='Venue',provider='Fixture',version='1'),start=START,end=START+STEP)
        self.p.import_records([weather],NOW)
        self.assertEqual(self.p.report(regime='regime-1',as_of=stamp(NOW-1),now=NOW)['operations']['weather'],[])
        weather['record_id']='late';weather['data']['forecast_issued_at']=stamp(NOW+1)
        with self.assertRaises(ValueError):self.p.import_records([weather],NOW)

    def test_weather_latest_provider_issue_selected_and_conflicts_withheld(self):
        def weather(rid,issued,temp):return self.row('weather',dict(forecast_issued_at=stamp(issued),temperature_c=temp,rain_mm=0,location='Venue',provider='Fixture',version='1'),rid,START,START+STEP)
        self.p.import_records([weather('w1',NOW-100,20),weather('w2',NOW-10,22)],NOW)
        self.assertEqual(self.report()['operations']['weather'][0]['temperature_c'],22)
        self.p.import_records([weather('w3',NOW-10,25)],NOW)
        self.assertEqual(self.report()['operations']['weather'],[])
        self.assertIn('WEATHER_SNAPSHOT_CONFLICT',[a['code'] for a in self.report()['alerts']])

    def test_issue_fixed_336154_preserves_bands_and_clock(self):
        self.p.import_records([self.review()],NOW)
        receipt=self.p.issue(self.fixed(),NOW)
        result=self.report()['planner']
        self.assertEqual(result['prediction_count'],154)
        self.assertEqual(receipt['issued_at'],stamp(NOW));self.assertFalse(result['intervals_calibrated'])
        self.assertEqual(result['points'][16]['lower80'],1)
        with self.assertRaises(sqlite3.IntegrityError),self.p.connect() as db:db.execute('DELETE FROM forecasts')

    def test_fixed_import_bad_bands_gap_closed_and_reserved_model_rejected(self):
        self.p.import_records([self.review()],NOW)
        for change in ('reversed','gap','closed','reserved','future_generated'):
            payload=self.fixed()
            if change=='reversed':payload['artifact']['points'][16]['lower80']=6
            elif change=='gap':payload['artifact']['points'][16]['time']=stamp(START+17*STEP)
            elif change=='closed':payload['artifact']['points'][0]['point']=1
            elif change=='reserved':payload['artifact']['model']='weekly_seasonal'
            else:payload['artifact']['generated_at']=stamp(NOW+1)
            with self.subTest(change=change),self.assertRaises(ValueError):self.p.issue(payload,NOW)
        self.assertEqual(self.p.forecast_rows('room-1','ai','regime-1','camera_visible_people',NOW),[])

    @unittest.skipUnless((ROOT / "models/history_sarimax_20261114/model.json").is_file(),
                         "requires the original local fitted model artifact")
    def test_current_sarimax_week_leaves_elapsed_slots_empty_and_keeps_event_annotation(self):
        from occupancy_counter.forecasting.history_sarimax import MODEL_FOLDER

        model_root = self.root/'model-source'
        model_dir = model_root/MODEL_FOLDER
        model_dir.mkdir(parents=True)
        for filename in ('model.json', 'FIT_RECEIPT.json'):
            shutil.copyfile(ROOT/MODEL_FOLDER/filename, model_dir/filename)
        now = timestamp('2026-11-23T10:40:00Z')
        scope = dict(room='room-1', source='sensor', regime='regime-1', target='people_present')
        self.p.import_records([dict(scope, kind='event', record_id='open-day',
                                    valid_from='2026-11-25T00:00:00+02:00',
                                    valid_to='2026-11-26T00:00:00+02:00',
                                    data=dict(title='Open Day', category='Campus event', evidence='Fixture'))], now)
        request = dict(scope, start='2026-11-23', mode='history_sarimax')
        self.p.issue(request, now, sarimax_root=model_root)
        plan = self.p.report(**scope, start=request['start'], now=now)['planner']
        self.assertEqual(len(plan['points']), 336)
        self.assertEqual(plan['prediction_count'], 144)
        self.assertTrue(all(row['point'] is None for row in plan['points']
                            if timestamp(row['time']) <= now or not row['open']))
        self.assertEqual(plan['annotations'][2]['events'], ['Open Day'])
        self.assertEqual(sum(bool(row['events']) for row in plan['annotations']), 1)
        self.assertFalse(plan['intervals_calibrated'])

    def test_backdated_issue_unreviewed_baseline_and_postissue_history_rejected(self):
        with self.assertRaises(ValueError):self.p.issue(dict(self.fixed(),mode='baseline'),NOW)
        payload=self.fixed();payload['start']=DAY.isoformat()
        with self.assertRaises(ValueError):self.p.issue(payload,NOW)
        self.assertEqual(self.p.scorecard('room-1','ai','regime-1','camera_visible_people',NOW)['models'],[])

    def test_seasonal_baseline_cannot_read_future_lags(self):
        at=START+8*3600-7*86400
        self.p.import_records([self.review(),self.label(at,0)],NOW)
        payload=dict(self.fixed(),mode='baseline');payload.pop('artifact')
        self.p.issue(payload,NOW)
        forecast=next(r for r in self.p.forecast_rows('room-1','ai','regime-1','camera_visible_people',NOW) if r['model']=='weekly_seasonal')
        self.assertEqual(sum(p['point'] is not None for p in forecast['data']['points']),1)
        self.assertEqual(forecast['data']['points'][16]['point'],0)

    def test_issue_then_later_labels_score_paired_outcomes_and_zero_scale_null(self):
        at=START+8*3600
        self.p.import_records([self.review(),self.label(at-7*86400,4)],NOW)
        self.p.issue(self.fixed(),NOW)
        self.p.import_records([self.label(at,0,rid='later-label')],at+STEP)
        score=self.p.scorecard('room-1','ai','regime-1','camera_visible_people',at+STEP)
        candidate=next(r for r in score['models'] if r['model'].startswith('candidate'))
        self.assertEqual(candidate['n'],1);self.assertEqual(candidate['mae'],3)
        self.assertIsNone(candidate['mase']);self.assertEqual(candidate['interval_n'],1)
        paired=score['comparisons'][0];self.assertEqual(paired['n'],1);self.assertEqual(paired['baseline_mae'],4)
        self.assertEqual(candidate['by_event'][0]['n'],0)

    def test_null_intervals_not_scored_and_undefined_metric_remains_null(self):
        result=metric([dict(point=2,actual=0,lower80=None)])
        self.assertEqual(result['n'],1);self.assertEqual(result['interval_n'],0)
        self.assertIsNone(result['coverage80']);self.assertIsNone(metric([])['mae'])

    def test_arrivals_target_independent_from_occupancy(self):
        at=midnight(DAY)+8*3600
        self.p.import_records([self.review(['arrivals'],target='arrivals'),self.label(at,3,target='arrivals')],NOW)
        arrivals=self.p.labels('room-1','ai','regime-1','arrivals',at,at+STEP,NOW)
        occupancy=self.p.labels('room-1','ai','regime-1','camera_visible_people',at,at+STEP,NOW)
        self.assertEqual(arrivals[at]['actual'],3);self.assertEqual(occupancy,{})

    def test_partial_realised_labels_and_duplicate_labels_withheld(self):
        at=midnight(DAY)+8*3600
        label=self.label(at,2);label['data']['covered_seconds']=1000
        self.p.import_records([self.review(),label],NOW)
        self.assertEqual(self.p.labels('room-1','ai','regime-1','camera_visible_people',at,at+STEP,NOW),{})
        self.p.import_records([self.label(at,2,'dup1'),self.label(at,3,'dup2')],NOW)
        self.assertEqual(self.p.labels('room-1','ai','regime-1','camera_visible_people',at,at+STEP,NOW),{})

    def test_table_layout_revision_stale_seats_and_weighted_use(self):
        layout=self.row('table',dict(table_id='T1',section='Room',seats=4,x=10,y=10,width=20,height=20),'layout')
        state=self.row('table_state',dict(table_id='T1',layout_record_id='layout',layout_revision=1,occupied_seats=2,in_use=True,review_id='review-fixture',evidence='Fixture'),start=NOW-120,end=NOW-10)
        self.p.import_records([self.review(['counts','table_seats']),layout,state],NOW)
        view=self.report()['operations']['tables'][0]
        self.assertEqual(view['occupied_seats'],2);self.assertEqual(view['seat_utilisation_percent'],50)
        layout.update(revision=2);layout['data']['x']=40
        self.p.import_records([layout],NOW+10)
        changed=self.p.report(regime='regime-1',now=NOW+10)['operations']['tables'][0]
        self.assertIsNone(changed['occupied_seats']);self.assertEqual(changed['observed_seconds'],0)

    def test_table_source_domain_and_occupied_over_capacity_unknown(self):
        layout=self.row('table',dict(table_id='T1',section='Room',seats=1,x=0,y=0,width=20,height=20),'layout')
        state=self.row('table_state',dict(table_id='T1',layout_record_id='layout',layout_revision=1,occupied_seats=2,in_use=True,review_id='review-fixture',evidence='Fixture'),start=NOW-120,end=NOW-10)
        self.p.import_records([self.review(['counts','table_seats']),layout,state],NOW)
        view=self.report()['operations']['tables'][0]
        self.assertIsNone(view['occupied_seats']);self.assertIsNone(view['seat_utilisation_percent'])

    def test_dwell_censoring_and_queue_abandonment_not_false_wait(self):
        stay=self.row('stay',dict(table_id='T1',started_at=stamp(NOW-7200),ended_at=stamp(NOW-3600),party_size=2,evidence='Fixture'),'stay1',NOW-7200,NOW-3600)
        active=self.row('stay',dict(table_id='T1',started_at=stamp(NOW-1800),ended_at=None,party_size=2,evidence='Fixture'),'stay2',NOW-1800,NOW+1800)
        queue=self.row('queue',dict(joined_at=stamp(NOW-600),served_at=stamp(NOW-300),left_at=None,party_size=1,evidence='Fixture'),'queue1',NOW-600,NOW-300)
        abandoned=self.row('queue',dict(joined_at=stamp(NOW-600),served_at=None,left_at=stamp(NOW-60),party_size=1,evidence='Fixture'),'queue2',NOW-600,NOW-60)
        self.p.import_records([stay,active,queue,abandoned],NOW)
        ops=self.report()['operations'];self.assertEqual(ops['dwell']['completed_median_minutes'],60)
        self.assertEqual(ops['dwell']['censored_n'],1);self.assertIsNone(ops['dwell']['active'][0]['remaining_median_minutes'])
        self.assertEqual(ops['queue']['served_median_wait_minutes'],5);self.assertEqual(ops['queue']['abandoned_n'],1)
        self.assertIsNone(ops['queue']['predicted_wait_minutes'])

    def test_invalid_queue_chronology_and_future_end_rejected(self):
        for served,left in ((NOW+10,None),(NOW-300,NOW-100)):
            row=self.row('queue',dict(joined_at=stamp(NOW-600),served_at=stamp(served),left_at=stamp(left) if left else None,party_size=1,evidence='Fixture'),start=NOW-600,end=NOW+100)
            with self.assertRaises(ValueError):self.p.import_records([row],NOW)

    def test_pos_refunds_zero_denominator_and_occupancy_never_visitors(self):
        at=midnight(DAY)+8*3600
        pos=self.row('pos',dict(transactions=4,refund_transactions=1,gross=500,refunds=100,items=8,currency='ZAR',evidence='Fixture'),start=at,end=at+STEP)
        settings=self.row('settings',dict(pos_denominator='arrivals'))
        self.p.import_records([self.review(['arrivals'],target='arrivals'),self.label(at,0,target='arrivals'),settings,pos],NOW)
        interval=self.report()['operations']['pos']['intervals'][0]
        self.assertEqual(interval['net_sales'],400);self.assertEqual(interval['net_transactions'],3)
        self.assertEqual(interval['arrivals'],0);self.assertIsNone(interval['conversion'])

    def test_pos_invalid_refund_currency_and_duplicate_interval(self):
        at=midnight(DAY)+8*3600
        data=dict(transactions=4,refund_transactions=1,gross=500,refunds=100,items=8,currency='ZAR',evidence='Fixture')
        for update in (dict(refund_transactions=5),dict(currency='USD')):
            with self.subTest(update=update),self.assertRaises(ValueError):self.p.import_records([self.row('pos',dict(data,**update),start=at,end=at+STEP)],NOW)
        self.p.import_records([self.row('pos',data,'pos1',at,at+STEP),self.row('pos',data,'pos2',at,at+STEP)],NOW)
        self.assertEqual(self.report()['operations']['pos']['intervals'][0]['status'],'duplicate')

    def test_true_latest_observation_freshness_not_bin_start(self):
        self.raw(observations=[(NOW-5,0,1)])
        self.p.import_records([self.row('settings',dict(stale_minutes=2))],NOW)
        alerts=[a['code'] for a in self.report(coverage_start=DAY.isoformat())['alerts']]
        self.assertNotIn('STALE_SOURCE',alerts)

    def test_regime_isolation_for_settings_pos_and_durations(self):
        row=self.row('settings',dict(capacity=12));row['regime']='another-regime'
        self.p.import_records([row],NOW)
        self.assertEqual(self.report()['operations']['settings'],{})

    def test_source_review_requires_explicit_operator_and_existing_stream(self):
        for update in (dict(operator_attested=False),dict(stream_ids=['a'*24])):
            row=self.review();row['data'].update(update)
            with self.subTest(update=update),self.assertRaises(ValueError):self.p.import_records([row],NOW)

if __name__=='__main__':unittest.main()
