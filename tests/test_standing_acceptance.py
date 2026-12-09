"""Prospective acceptance follows explicit installation scope and preserves faults."""
import json
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest
from contextlib import contextmanager
from datetime import datetime,timezone
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'src'))
from occupancy_counter.forecasting.planning import Planning
from occupancy_counter.forecasting.reviews import load_reviews,adjudicate
from occupancy_counter.forecasting.standing_acceptance import standing_reviews

class StandingTests(unittest.TestCase):
 def setUp(self):
  self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup);self.root=Path(self.tmp.name)
  Planning(self.root);(self.root/'data/hardware').mkdir();self.file=self.root/'data/hardware/operator_counting_confirmations.json'
  self.at=1794855000.;self.policy=dict(confirmation_id='711792fe-38fc-4dc4-a5d8-02eb250888fe',confirmed=True,accept_future_observations=True,confirmed_at=datetime.fromtimestamp(self.at,timezone.utc).isoformat(),confirmed_by='Fixture operator',evidence='Explicit prospective acceptance',room_id='room-1',node_id='node-1',door_id='door-1',firmware_version='1.37',config_version='cal')
  self.node=dict(node_id='node-1',door_id='door-1',firmware_version='1.37',sensor_config_version='cal')
  self.save()
  with self.db() as d:
   d.executescript('CREATE TABLE streams(stream_id TEXT,room TEXT,source TEXT,configuration_json TEXT);CREATE TABLE observations(stream_id TEXT,observed_at REAL,ingested_at REAL);')
   d.execute('INSERT INTO streams VALUES(?,?,?,?)',('a'*24,'room-1','sensor',json.dumps({'nodes':[self.node]})))
   d.execute('INSERT INTO observations VALUES(?,?,?)',('a'*24,self.at+5,self.at+6))
 @contextmanager
 def db(self):
  d=sqlite3.connect(self.root/'data/analytics/forecast.sqlite3')
  try:
   with d:yield d
  finally:d.close()
 def save(self):self.file.write_text(json.dumps({'schema':'operator-counting-confirmation-v1','confirmations':[self.policy]}))
 def row(self,**kw):
  r=dict(stream_id='a'*24,observed_at=self.at+5,ingested_at=self.at+6,count=2,quality_ok=0,quality_flags=json.dumps(['POSSIBLE_MISSED_CROSSINGS:node-1','LEDGER_UNCERTAIN']))
  r.update(kw);return r
 def test_new_observation_accepted_with_provenance_and_original_flags_retained(self):
  reviews=load_reviews(self.root,self.at+10,'room-1','sensor');raw=self.row();r=adjudicate(raw,reviews)
  self.assertTrue(r['effective_quality_ok']);self.assertTrue(r['operator_review_id'].startswith('standing-'));self.assertEqual(raw['quality_flags'],r['quality_flags']);self.assertEqual(r['quality_ok'],0)
 def test_not_retroactive_and_not_visible_before_authorization(self):
  self.assertEqual(standing_reviews(self.root,self.at-1),[])
  self.assertFalse(adjudicate(self.row(observed_at=self.at-1),load_reviews(self.root,self.at+10))['effective_quality_ok'])
 def test_explicit_range_accepts_a_saved_degraded_reading_only_after_confirmation(self):
  self.policy.update(accept_degraded_coverage=True,
                     observations_from=datetime.fromtimestamp(self.at-300,timezone.utc).isoformat())
  self.save()
  with self.db() as d:
   d.execute('UPDATE observations SET observed_at=?,ingested_at=?',(self.at-200,self.at-199))
  raw=self.row(observed_at=self.at-200,ingested_at=self.at-199,
               quality_flags=json.dumps(['SENSOR_QUALITY:node-1:degraded','LEDGER_UNCERTAIN']))
  self.assertFalse(adjudicate(raw,load_reviews(self.root,self.at-1))['effective_quality_ok'])
  reviews=load_reviews(self.root,self.at)
  accepted=adjudicate(raw,reviews)
  self.assertTrue(accepted['effective_quality_ok'])
  self.assertEqual(accepted['quality_available_at'],self.at)
  self.assertEqual(accepted['quality_flags'],raw['quality_flags'])
  self.assertFalse(adjudicate(dict(raw,observed_at=self.at-301),reviews)['effective_quality_ok'])
  for flag in ['SENSOR_QUALITY:node-1:poor','SENSOR_QUALITY:node-1:recovering','LOST_EVENTS:node-1']:
   flagged=dict(raw,quality_flags=json.dumps(json.loads(raw['quality_flags'])+[flag]))
   self.assertFalse(adjudicate(flagged,reviews)['effective_quality_ok'])
 def test_firmware_calibration_node_room_and_source_mismatch_fail_closed(self):
  for key in ['node_id','door_id','firmware_version','config_version','room_id']:
   original=self.policy[key];self.policy[key]='other';self.save();self.assertEqual(standing_reviews(self.root,self.at+10),[]);self.policy[key]=original
  self.save();self.assertEqual(standing_reviews(self.root,self.at+10,source='ai'),[])
 def test_real_faults_and_bad_counts_remain_excluded(self):
  reviews=load_reviews(self.root,self.at+10)
  for flag in ['COUNT_OUT_OF_BOUNDS','LOST_EVENTS:node-1','SEQUENCE_GAP:node-1','NODE_OFFLINE:node-1','SENSOR_QUALITY:node-1:degraded','NODE_FAULT:node-1:sensor_error','TIME_UNSYNCED']:
   self.assertFalse(adjudicate(self.row(quality_flags=json.dumps([flag])),reviews)['effective_quality_ok'])
  for count in [-1,float('nan')]:self.assertFalse(adjudicate(self.row(count=count),reviews)['effective_quality_ok'])
 def test_explicit_later_rejection_wins(self):
  reviews=load_reviews(self.root,self.at+10);reject=dict(reviews[0],record_id='explicit-rejection',data=dict(reviews[0]['data'],accepted=False,review_method='manual'))
  self.assertFalse(adjudicate(self.row(),reviews+[reject])['effective_quality_ok'])
 def test_revocation_malformed_and_future_ingestion_do_not_accept(self):
  self.policy['accept_future_observations']=False;self.save();self.assertEqual(standing_reviews(self.root,self.at+10),[])
  self.policy['accept_future_observations']=True;self.save()
  with self.db() as d:d.execute('UPDATE observations SET ingested_at=?',(self.at+20,))
  self.assertEqual(standing_reviews(self.root,self.at+10),[])
  self.file.write_text('{broken');self.assertEqual(standing_reviews(self.root,self.at+30),[])
 def test_fresh_collected_observation_can_anchor_without_manual_review(self):
  from occupancy_counter.forecasting.collection import CollectionHistory,stamp
  from occupancy_counter.forecasting.simulation import sensor_anchor
  with tempfile.TemporaryDirectory() as temp:
   root=Path(temp);Planning(root);(root/'data/hardware').mkdir()
   self.policy['accept_degraded_coverage']=True;self.save()
   (root/'data/hardware/operator_counting_confirmations.json').write_text(self.file.read_text())
   history=CollectionHistory(root);at=self.at+5
   packet=dict(receiver_online=True,server_time_utc=stamp(at),rooms=[dict(room_id='room-1',count=2,status='uncertain',quality_flags=['POSSIBLE_MISSED_CROSSINGS:node-1','SENSOR_QUALITY:node-1:degraded'],ledger_session='fixture-reconciled')],devices=[dict(room_id='room-1',node_id='node-1',door_id='door-1',firmware_version='1.37',online=True,age_seconds=0,diagnostics=dict(config_version='cal',counting_validated=False))])
   history.record({},packet,at)
   anchor=sensor_anchor(root,'room-1',at+2)
   self.assertEqual(anchor['count'],2)
   self.assertTrue(anchor['operator_review_id'].startswith('standing-'))
 def test_later_policy_revocation_does_not_fall_back_to_older_acceptance(self):
  newer=dict(self.policy,accept_future_observations=False,confirmed_at=datetime.fromtimestamp(self.at+1,timezone.utc).isoformat())
  self.file.write_text(json.dumps({'schema':'operator-counting-confirmation-v1','confirmations':[self.policy,newer]}))
  self.assertEqual(standing_reviews(self.root,self.at+10),[])
 def test_additional_sensor_cannot_inherit_single_node_acceptance(self):
  with self.db() as d:d.execute('UPDATE streams SET configuration_json=?',(json.dumps({'nodes':[self.node,self.node]}),))
  self.assertEqual(standing_reviews(self.root,self.at+10),[])
if __name__=='__main__':unittest.main()
