import json
import unittest
from datetime import datetime, timedelta, timezone
from tempfile import TemporaryDirectory
from types import SimpleNamespace

from mqtt_consumption import pending_segment_range
from mqtt_output import MqttOutput
from reading_format import validate
from test_tracked_gas import pending_fixture


class PendingRangeTests(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.origin = datetime.now(timezone.utc) - timedelta(seconds=30)
        self.segment = 'c'*32
        doc = dict(version=1, pipeline_id='a'*64, unit='ft3', maximum_rate_per_second=.47,
                   dials=[dict(index=0,value_per_revolution=5,position_error=.1)])
        photos = [dict(event_id=i+1,frame_id=str(i+1),sha256=str(i+1)*64,
                       captured_at=(self.origin + timedelta(seconds=10*i)).isoformat()) for i in range(3)]
        for photo in photos:photo['received_at']=photo['captured_at']
        _,orig = pending_fixture(folder.name,doc,photos)
        self.store = orig.store
        common = dict(segment_id=self.segment,format_id=validate(doc)[1],unit='ft3',observation_context='ctx')
        self.record = dict(common, event_id=1, source_sha256=photos[0]['sha256'], state='ambiguous',
                           observation_accepted=True, minimum=3.647919, maximum=23.84267,
                           through_captured_at=photos[0]['captured_at'], upper_unbounded=False,
                           anchor_captured_at=(self.origin-timedelta(hours=1)).isoformat(),
                           unresolved_gap=dict(first_event=1,delta=None))
        with self.store.connect() as db:
            db.execute('UPDATE consumption_segments SET segment_id=?',(self.segment,))
            db.execute('UPDATE consumption_active SET segment_id=?',(self.segment,))
            db.execute('CREATE TABLE consumption_records(segment_id,event_id,result,PRIMARY KEY(segment_id,event_id))')
            db.execute('INSERT INTO consumption_records VALUES(?,?,?)',(self.segment,1,json.dumps(self.record)))
        self.snapshot = dict(_timing_event_id=3, _pending_energy_head=3, format=doc,
                             _publication_segment_id=self.segment, latest=photos[2],
                             consumption=dict(common, event_id=3, source_sha256=photos[2]['sha256'],
                                              state='pending',reason='consumption_waiting_for_recognition'))

    def test_publishes_verified_range_only_with_original_photo_time(self):
        sent, downstream = [], []
        sensors = SimpleNamespace(absolute=SimpleNamespace(displayed=None),
                                  publish=lambda out,snap,value:downstream.append(value))
        output = SimpleNamespace(base='meter',interval=10,gas_sensors=sensors,daily=SimpleNamespace(store=self.store),
                                 range_configured=True,register_configured=True,range_key=None,
                                 overview_format=None,last_acknowledged_estimate=None,
                                 _publish=lambda topic,body:sent.append(json.loads(body)))
        for _ in range(2):
            MqttOutput._publish_range(output, self.snapshot)
        self.assertEqual(downstream,[None,None])
        self.assertEqual(len(sent),1)
        self.assertEqual(sent[0]['event_id'],1)
        self.assertEqual(sent[0]['captured_at'], self.record['through_captured_at'])
        self.assertEqual(sent[0]['label'],'3.64–23.85 ft³')
        self.assertIsNone(sent[0]['unresolved_gap']['delta'])
        self.assertNotIn('register_ft3',sent[0])
        MqttOutput._publish_range(output,dict(self.snapshot,_pending_energy_head=None))
        self.assertEqual(sent[-1],{})

    def test_expired_mismatched_rejected_and_unbounded_clear(self):
        self.assertIsNone(pending_segment_range(self.snapshot,self.store,90,self.origin+timedelta(seconds=91)))
        for change in (dict(state='rejected'),dict(source_sha256='d'*64),dict(segment_id='e'*32),
                       dict(observation_context='different'),dict(reason='unknown')):
            sample=dict(self.snapshot,consumption=dict(self.snapshot['consumption'],**change))
            self.assertIsNone(pending_segment_range(sample,self.store,90))
        for change in (dict(upper_unbounded=True),dict(observation_accepted=False),dict(source_sha256='e'*64),
                       dict(format_id='f'*64),dict(through_captured_at=self.snapshot['latest']['captured_at'])):
            with self.store.connect() as db:
                db.execute('UPDATE consumption_records SET result=?',(json.dumps(dict(self.record,**change)),))
            self.assertIsNone(pending_segment_range(self.snapshot,self.store,90))

    def test_segment_change_blocks_fallback(self):
        with self.store.connect() as db:
            db.execute('INSERT INTO consumption_segment_links VALUES(2)')
        self.assertIsNone(pending_segment_range(self.snapshot,self.store,90))

    def test_clock_break_and_missing_frame_block_fallback(self):
        with self.store.connect() as db:
            db.execute("UPDATE capture_clocks SET clock_id='reset' WHERE frame_id='2'")
        self.assertIsNone(pending_segment_range(self.snapshot,self.store,90))
        with self.store.connect() as db:
            db.execute("DELETE FROM capture_clocks WHERE frame_id='2'")
        self.assertIsNone(pending_segment_range(self.snapshot,self.store,90))

    def waiting_snapshot(self, change=None, blocked=False, race=False):
        from service import publication_state
        from unittest.mock import Mock
        status = dict(self.snapshot['consumption'], event_id=2, source_sha256='2'*64)
        status.update(change or {})
        frame = self.store.publication_frame()
        source = SimpleNamespace(publication_frame=Mock(side_effect=[frame,(4,None) if race else frame]),
                                 publication_blocked=lambda event:blocked)
        fmt = SimpleNamespace(evaluate=lambda raw:dict(state='pending',value=None),
                              status=lambda:dict(format=self.snapshot['format'],revision=status['format_id']))
        return publication_state(source,SimpleNamespace(latest=lambda:None),fmt,
                                 SimpleNamespace(status=lambda:status))

    def test_waiting_behind_newest_keeps_only_old_verified_range(self):
        snap = self.waiting_snapshot()
        self.assertIsNone(snap['consumption'])
        self.assertIsNone(snap['reading']['value'])
        result = pending_segment_range(snap,self.store,90)
        self.assertEqual(result['event_id'],1)
        self.assertEqual(result['pending_event_id'],2)
        self.assertEqual(result['captured_at'],self.record['through_captured_at'])
        self.assertNotIn('register_ft3',result)
        self.assertIsNone(result['unresolved_gap']['delta'])
        self.assertIsNone(pending_segment_range(snap,self.store,90,self.origin+timedelta(seconds=91)))

    def test_waiting_for_latest_requires_exact_completed_event(self):
        change = dict(reason='consumption_waiting_for_latest_capture')
        self.assertIsNone(pending_segment_range(self.waiting_snapshot(change),self.store,90))
        change.update(event_id=1,source_sha256='1'*64)
        self.assertEqual(pending_segment_range(self.waiting_snapshot(change),self.store,90)['event_id'],1)

    def test_private_identity_is_not_a_current_observation(self):
        for change in (dict(source_sha256='3'*64),dict(reason='capture_failure'),
                       dict(observation_context='other'),dict(event_id=True),dict(state='rejected')):
            self.assertIsNone(pending_segment_range(self.waiting_snapshot(change),self.store,90))
        for snap in (self.waiting_snapshot(blocked=True),self.waiting_snapshot(race=True)):
            self.assertNotIn('_pending_range',snap)
            self.assertIsNone(pending_segment_range(snap,self.store,90))
        snap = self.waiting_snapshot()
        self.assertIsNone(pending_segment_range(dict(snap,latest=dict(snap['latest'],sha256='2'*64)),self.store,90))

    def test_waiting_does_not_cross_failure_or_subsequent_decision(self):
        snap = self.waiting_snapshot()
        with self.store.connect() as db:
            db.execute("INSERT INTO capture_failure_boundaries VALUES(1,2,'camera_timeout','unknown')")
        self.assertIsNone(pending_segment_range(snap,self.store,90))
        with self.store.connect() as db:
            db.execute('DELETE FROM capture_failure_boundaries')
            db.execute('INSERT INTO consumption_records VALUES(?,?,?)',(self.segment,3,json.dumps(dict(state='rejected'))))
        self.assertIsNone(pending_segment_range(snap,self.store,90))
