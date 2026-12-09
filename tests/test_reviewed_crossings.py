"""Disposable ledger checks for operator-confirmed missing crossings."""
import concurrent.futures
import json
import unittest
from unittest.mock import patch
import test_daily_dashboard as daily
from occupancy_counter.hardware.reviewed import add_manual_crossing, confirm_crossing
from occupancy_counter.hardware.store import APIError
from occupancy_counter.ui.sensors import confirm_reviewed_crossing


class ReviewedCrossingTests(unittest.TestCase):
    setUp=daily.DailyDashboardTests.setUp
    at=daily.DailyDashboardTests.at
    event=daily.DailyDashboardTests.event
    reconcile=daily.DailyDashboardTests.reconcile
    room=daily.DailyDashboardTests.room
    totals=daily.DailyDashboardTests.totals

    def payload(self,direction='EXIT',**changes):
        return dict(room_id='room-1',issue_id='fixture-missed-exit',direction=direction,
                    reviewed_by='Operator',note='Observed crossing',
                    evidence_time='2026-11-03T12:01:00Z',expected_count=3,**changes)

    def prepare(self):
        self.at('2026-11-03T12:00:00Z');self.reconcile(2)
        self.at('2026-11-03T12:01:00Z');self.event(1)
        self.at('2026-11-03T12:02:00Z')

    def test_exit_updates_count_and_totals_once_preserving_native_events_and_flags(self):
        self.prepare()
        with self.store.connect() as db:
            original=[tuple(r) for r in db.execute('SELECT * FROM door_events')]
        result=confirm_crossing(self.store,self.payload())
        self.assertFalse(result['duplicate']);self.assertEqual(self.totals(),(2,1,1))
        self.event(2);self.assertEqual(self.totals(),(3,2,1))
        self.assertTrue(confirm_crossing(self.store,self.payload())['duplicate'])
        self.assertEqual(self.totals(),(3,2,1))
        self.assertIn('NODE_OFFLINE:node-1',self.room()['quality_flags'])
        with self.store.connect() as db:
            self.assertEqual(tuple(db.execute('SELECT * FROM door_events ORDER BY rowid').fetchone()),original[0])
            self.assertEqual(db.execute('SELECT COUNT(*) FROM reviewed_crossings').fetchone()[0],1)
            self.assertEqual(db.execute('SELECT COUNT(*) FROM reconciliations').fetchone()[0],1)
        with self.assertRaises(APIError):confirm_crossing(self.store,self.payload('ENTER'))

    def test_entry_baseline_reset_and_midnight_keep_history_without_reapplying(self):
        self.prepare();confirm_crossing(self.store,self.payload('ENTER'))
        self.assertEqual(self.totals(),(4,2,0))
        self.at('2026-11-03T12:03:00Z');self.reconcile(6)
        self.assertEqual(self.totals(),(6,2,0))
        self.store.reset_room(dict(room_id='room-1',request_id='6fcf206e-3b7e-4b55-a4ba-d57982bd24b1'))
        self.assertEqual(self.totals(),(0,0,0))
        self.assertTrue(confirm_crossing(self.store,self.payload('ENTER'))['duplicate'])
        self.assertEqual(self.totals(),(0,0,0))
        self.at('2026-11-03T22:00:00Z');self.assertEqual(self.totals(),(0,0,0))
        with self.store.connect() as db:self.assertEqual(db.execute('SELECT COUNT(*) FROM reviewed_crossings').fetchone()[0],1)

    def test_stale_baseline_bounds_queue_and_sequence_gap_reject_without_writes(self):
        self.prepare()
        for change in ({'expected_count':2},{'evidence_time':'2026-11-03T11:59:00Z'},
                       {'evidence_time':'2026-11-02T12:01:00Z'},{'direction':'UNKNOWN'}):
            p=self.payload();p.update(change)
            with self.assertRaises(APIError):confirm_crossing(self.store,p)
        self.store.heartbeat(dict(node_id='node-1',state='ready',firmware_version='fixture',diagnostics={'queued_events':1}),'node-1')
        with self.assertRaises(APIError):confirm_crossing(self.store,self.payload())
        self.store.heartbeat(dict(node_id='node-1',state='ready',firmware_version='fixture',diagnostics={}), 'node-1')
        self.event(3)
        p=self.payload();p['expected_count']=4
        with self.assertRaises(APIError):confirm_crossing(self.store,p)
        with self.store.connect() as db:self.assertEqual(db.execute('SELECT COUNT(*) FROM reviewed_crossings').fetchone()[0],0)

    def test_concurrent_duplicate_submissions_apply_once(self):
        self.prepare()
        with concurrent.futures.ThreadPoolExecutor(2) as pool:
            results=list(pool.map(lambda _:confirm_crossing(self.store,self.payload()),range(2)))
        self.assertEqual(sorted(r['duplicate'] for r in results),[False,True])
        self.assertEqual(self.totals(),(2,1,1))

    def test_bridge_rejects_already_counted_crossings_and_unknown_flags(self):
        from types import SimpleNamespace
        automatic=SimpleNamespace(issues=lambda *a,**k:dict(issues=[dict(issue_id='counted',kind='flagged_crossing',can_confirm_crossing=False)]))
        for issue in ['counted','unknown']:
            with self.assertRaises(APIError):
                confirm_reviewed_crossing(self.root,dict(issue_id=issue,direction='EXIT',expected_count=3),automatic,'Operator')

    def test_saved_missing_attempt_stays_pending_until_confirmation_and_archives_normally(self):
        from occupancy_counter.ui.analytics import Analytics
        from occupancy_counter.forecasting.planning import Planning
        from occupancy_counter.forecasting.assisted_review import AssistedReview
        from occupancy_counter.forecasting.automatic_review import AutomaticReview
        self.prepare()
        candidate=dict(room='room-1',issue_id='fixture-missed-exit',time='2026-11-03T12:01:00Z',title='Missed crossing',reason='Operator reported missed exit')
        path=self.root/'data/hardware/crossing_review_candidates.json';path.write_text(json.dumps([candidate]))
        analytics=Analytics(self.root);planning=Planning(self.root,analytics.collection)
        auto=AutomaticReview(self.root,analytics,planning,AssistedReview(self.root,analytics,planning))
        now=self.clock.now.return_value.timestamp()
        issue=auto.issues(now=now)['issues'][0]
        self.assertTrue(issue['can_confirm_crossing']);self.assertEqual(issue['state'],'open');self.assertEqual(self.totals(),(3,1,0))
        confirm_crossing(self.store,self.payload())
        issue=auto.issues(now=now)['issues'][0]
        self.assertFalse(issue['can_confirm_crossing']);self.assertEqual(issue['state'],'reviewed')
        self.assertEqual(issue['count_correction']['direction'],'EXIT')
        auto.bulk_review(dict(action='clear_reviewed',days=7,reviewed_by='Operator'),now=now+1)
        self.assertFalse(any(i['issue_id']=='fixture-missed-exit' for i in auto.issues(now=now+2)['issues']))
        archived=next(i for i in auto.issues(now=now+2,include_cleared=True)['issues'] if i['issue_id']=='fixture-missed-exit')
        self.assertEqual(archived['state'],'cleared');self.assertEqual(self.totals(),(2,1,1))

    def test_bounds_and_future_time_reject(self):
        self.prepare();self.reconcile(0)
        self.at('2026-11-03T12:04:00Z')
        p=self.payload();p.update(expected_count=0,evidence_time='2026-11-03T12:03:00Z')
        with self.assertRaises(APIError):confirm_crossing(self.store,p)
        p.update(direction='ENTER',evidence_time='2026-11-03T12:05:00Z')
        with self.assertRaises(APIError):confirm_crossing(self.store,p)

    def test_manual_clicks_change_room_and_direction_totals_without_a_review_flag(self):
        self.prepare()
        entry = dict(room_id='room-1', counting_day='2026-11-03', reviewed_by='Operator',
                     request_id='6fcf206e-3b7e-4b55-a4ba-d57982bd24b1', direction='ENTER')
        with concurrent.futures.ThreadPoolExecutor(2) as pool:
            results = list(pool.map(lambda _: add_manual_crossing(self.store, entry), range(2)))
        self.assertEqual(sorted(r['duplicate'] for r in results), [False, True])
        self.assertEqual(self.totals(), (4, 2, 0))
        exit_request = dict(entry, request_id='6fcf206e-3b7e-4b55-a4ba-d57982bd24b2', direction='EXIT')
        record = add_manual_crossing(self.store, exit_request)['correction']
        self.assertEqual((record['previous_count'], record['new_count'], record['reviewed_by']), (4, 3, 'Operator'))
        self.assertEqual(self.totals(), (3, 2, 1))
        with self.store.connect() as db:
            self.assertEqual(db.execute('SELECT COUNT(*) FROM door_events').fetchone()[0], 1)
        self.at('2026-11-03T22:00:00Z')
        self.assertEqual(self.totals(), (0, 0, 0))
        self.assertTrue(add_manual_crossing(self.store, exit_request)['duplicate'])
        with self.assertRaisesRegex(APIError, 'counting day changed'):
            add_manual_crossing(self.store, dict(entry, request_id='6fcf206e-3b7e-4b55-a4ba-d57982bd24b3'))
        with self.assertRaisesRegex(APIError, 'already zero'):
            add_manual_crossing(self.store, dict(exit_request, counting_day='2026-11-04',
                                                 request_id='6fcf206e-3b7e-4b55-a4ba-d57982bd24b4'))

if __name__=='__main__':unittest.main()


import test_hardware as hardware
import test_workspace_access as access
from types import SimpleNamespace

class ReviewedCrossingAPITests(unittest.TestCase):
    configuration=hardware.HardwareAPITests.configuration
    setUp=hardware.HardwareAPITests.setUp
    tearDown=hardware.HardwareAPITests.tearDown
    request=hardware.HardwareAPITests.request

    def test_receiver_requires_admin_and_strict_fields(self):
        for route in ('/reviewed-crossings', '/manual-crossings'):
            self.assertEqual(self.request(route,{},'node-1')[0],401)
            self.assertEqual(self.request(route,{})[0],400)

class ReviewedCrossingWorkspaceTests(unittest.TestCase):
    setUp=access.WorkspaceAccessTests.setUp
    tearDown=access.WorkspaceAccessTests.tearDown
    request=access.WorkspaceAccessTests.request
    setup_account=access.WorkspaceAccessTests.setup_account

    def test_session_origin_loopback_and_operator_identity(self):
        with patch('occupancy_counter.ui.sensors.confirm_reviewed_crossing',return_value={'ok':True}) as confirm:
            self.assertEqual(self.request('/api/review-issues/crossing',{})[0],401)
            self.setup_account()
            self.assertEqual(self.request('/api/review-issues/crossing',{},headers={'Origin':'https://unrelated.example'})[0],403)
            with patch('occupancy_counter.ui.tablepulse.ipaddress.ip_address',return_value=SimpleNamespace(is_loopback=False)):
                self.assertEqual(self.request('/api/review-issues/crossing',{})[0],403)
            confirm.assert_not_called()
            self.assertEqual(self.request('/api/review-issues/crossing',{'reviewed_by':'forged'})[0],200)
            self.assertEqual(confirm.call_args.args[-1],'demo-operator')

    def test_manual_crossing_uses_the_signed_in_operator(self):
        path = '/api/manual-crossing'
        with patch('occupancy_counter.ui.sensors.add_manual_crossing', return_value={'ok': True}) as add:
            self.assertEqual(self.request(path, {})[0], 401)
            self.setup_account()
            self.assertEqual(self.request(path, {}, headers={'Origin':'https://unrelated.example'})[0], 403)
            with patch('occupancy_counter.ui.tablepulse.ipaddress.ip_address', return_value=SimpleNamespace(is_loopback=False)):
                self.assertEqual(self.request(path, {})[0], 403)
            add.assert_not_called()
            self.assertEqual(self.request(path, {})[0], 200)
            self.assertEqual(add.call_args.args[-1], 'demo-operator')
