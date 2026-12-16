import unittest
from unittest.mock import Mock
from types import SimpleNamespace
from mqtt_consumption import pending_segment_range
from service import mqtt_publication_state
import test_pending_range


class RangeHandoffTests(unittest.TestCase):
    def setUp(self):
        case = test_pending_range.PendingRangeTests()
        case.setUp()
        self.addCleanup(case.doCleanups)
        self.store = case.store
        self.start = case.origin
        self.snapshot = case.snapshot

    def take(self, order, blocked=(False, False), changed=None):
        current = self.store.publication_frame()
        frames = [(n, current[1] if n == 3 else {'sha256': str(n)*64}) for n in order]
        source = SimpleNamespace(publication_frame=Mock(side_effect=frames),
                                 publication_blocked=Mock(side_effect=blocked))
        wait = dict(self.snapshot['consumption'], event_id=2, source_sha256='2'*64)
        fmt = SimpleNamespace(evaluate=lambda value: dict(state='pending',value=None),
                              status=lambda: dict(format=self.snapshot['format'], revision=wait['format_id']))
        consumption = SimpleNamespace(status=Mock(side_effect=[wait, dict(wait, **(changed or {}))]))
        result = mqtt_publication_state(source, SimpleNamespace(latest=lambda:None), fmt, consumption)
        self.assertEqual(len(order), source.publication_frame.call_count)
        self.assertIsNone(result['reading']['value'])
        self.assertIsNone(result['consumption'])
        return pending_segment_range(result, self.store, 90)

    def test_stable_wait_does_no_extra_work(self):
        self.assertEqual(self.take([3,3])['event_id'], 1)

    def test_changed_head_rechecks_once_and_preserves_time(self):
        result = self.take([2,3,3,3])
        self.assertEqual(result['event_id'], 1)
        self.assertEqual(result['pending_event_id'], 2)
        self.assertEqual(result['captured_at'], self.start.isoformat())
        self.assertIsNone(result['unresolved_gap']['delta'])
        self.assertNotIn('register_ft3', result)

    def test_second_change_never_loops_or_retains_old_range(self):
        self.assertIsNone(self.take([1,2,2,3]))

    def test_failure_before_or_during_recheck(self):
        self.assertIsNone(self.take([2,3], blocked=[True]))
        self.assertIsNone(self.take([2,3,3,3], blocked=[False,True]))

    def test_changed_identity_and_rejection_fail_closed(self):
        for change in (dict(source_sha256='d'*64), dict(state='rejected'), dict(reason='capture_failure'),
                       dict(observation_context='changed'), dict(segment_id='e'*32), dict(format_id='a'*64)):
            with self.subTest(change=change):
                self.assertIsNone(self.take([2,3,3,3],changed=change))

