import json
import unittest
from datetime import timedelta
from unittest.mock import Mock

import test_pending_range
from mqtt_consumption import publication_range


class RangePublicationTests(unittest.TestCase):
    def setUp(self):
        self.f = test_pending_range.PendingRangeTests()
        self.f.setUp()
        self.addCleanup(self.f.doCleanups)
        self.snap = self.f.snapshot
        self.store = self.f.store
        self.photo = self.snap['latest']
        self.accepted = dict(self.f.record, event_id=3, source_sha256=self.photo['sha256'],
                             through_captured_at=self.photo['captured_at'])
        self.fresh = dict(self.snap, consumption=self.accepted, _pending_energy_head=None)
        self.recheck = Mock(return_value=self.fresh)

    def finish(self, **changes):
        with self.store.connect() as db:
            db.execute('INSERT INTO consumption_records VALUES(?,?,?)',
                       (self.f.segment, 3, json.dumps(dict(self.accepted, **changes))))

    def read(self, initial=None, clock=None):
        return publication_range(initial or self.snap, self.store, 90, self.recheck, clock)

    def test_steady_pending_does_not_reread(self):
        self.assertEqual(self.read()['event_id'], 1)
        self.recheck.assert_not_called()

    def test_recognition_finished_while_publishing(self):
        self.finish()
        result = self.read()
        self.assertEqual(result['event_id'], 3)
        self.assertEqual(result['captured_at'], self.photo['captured_at'])
        self.assertNotIn('pending_event_id', result)
        self.assertIsNone(result['unresolved_gap']['delta'])
        self.recheck.assert_called_once_with()

    def test_new_photo_during_downstream_publish(self):
        stamp = (self.f.origin+timedelta(seconds=10)).isoformat()
        older = dict(self.snap, _timing_event_id=2, _pending_energy_head=2,
                     latest=dict(sha256='2'*64, captured_at=stamp),
                     consumption=dict(self.snap['consumption'], event_id=2, source_sha256='2'*64))
        self.recheck.return_value = self.snap
        result = self.read(older)
        self.assertEqual(result['event_id'], 1)
        self.assertEqual(result['pending_event_id'], 3)
        self.assertEqual(result['captured_at'], self.f.origin.isoformat())
        self.recheck.assert_called_once_with()

    def test_capture_failure_must_stay_open(self):
        self.finish()
        with self.store.connect() as db:
            db.execute("INSERT INTO capture_failure_boundaries VALUES(1,3,'camera_timeout','unknown')")
        self.assertIsNone(self.read())
        self.recheck.assert_not_called()

    def test_rejected_evidence_not_retried(self):
        self.finish(observation_accepted=False)
        self.assertIsNone(self.read())
        self.recheck.assert_not_called()

    def test_second_change_or_invalid_evidence_fails_closed(self):
        self.finish()
        for change in (dict(_timing_event_id=5),dict(_publication_segment_id='a'*32),
                       dict(format={}),dict(latest={}),dict(consumption=None),
                       dict(consumption=dict(self.accepted,observation_context='other')),
                       dict(consumption=dict(self.accepted,state='unavailable'))):
            with self.subTest(change=change):
                self.recheck.reset_mock()
                self.recheck.return_value = dict(self.fresh, **change)
                self.assertIsNone(self.read())
                self.recheck.assert_called_once_with()

    def test_expired_does_not_reread(self):
        self.finish()
        self.assertIsNone(self.read(clock=self.f.origin+timedelta(seconds=111)))
        self.recheck.assert_not_called()

