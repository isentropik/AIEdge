"""Continuity of the published Energy total across relative and absolute sources."""
from datetime import datetime
from decimal import Decimal
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from contextlib import closing
import unittest
from unittest.mock import patch
from nominal_register import AbsolutePublisher

import tracked_gas as gas
import test_energy_handoff as fixtures


class CounterContinuityTests(unittest.TestCase):
    def setUp(self):
        self.fixture = fixtures.HandoffTests()
        self.addCleanup(self.fixture.doCleanups)
        self.fixture.setUp()
        self.samples = self.fixture.samples
        self.absolute = self.fixture.absolute
        self.base = dict(self.fixture.prior, total='86.1')

    def crop(self, prior, event=5, value=.5, start=3, segment='active'):
        src = self.samples[event][0]
        obs = dict(method='photo_relative_turn_count', format_id=self.fixture.fmt, segment_id=segment,
                   anchor_event_id=start, last_reset=self.samples[start][0]['captured_at'],
                   event_id=event, captured_at=src['captured_at'], source_sha256=src['source_sha256'],
                   minimum=value, maximum=value, value=value, basis='committed_dial_crops')
        snapshot = dict(format=self.fixture.doc, _publication_segment_id=segment, _timing_event_id=event,
                        _observed_energy_interval=obs,
                        latest=dict(sha256=src['source_sha256'], captured_at=src['captured_at']))
        return gas.from_interval(prior, snapshot, datetime.fromisoformat(src['captured_at']),
                                 90, store=self.fixture.store)

    def test_later_absolute_subtracts_every_crop_once_after_restart(self):
        one = self.crop(self.base)
        two = self.crop(one, 6, .75)
        self.assertEqual(Decimal(two['total']), Decimal('86.85'))
        self.assertIs(self.absolute(two, 4, '100.75'), two)
        resumed = self.absolute(json.loads(json.dumps(two)), 7, '101.50')
        self.assertEqual(gas.payload(resumed)['status'], 'tracking')
        self.assertEqual(Decimal(resumed['total']), Decimal('87.60'))
        self.assertNotIn('paired_register', resumed)
        self.assertIs(self.absolute(resumed, 7, '101.50'), resumed)
        self.assertEqual(Decimal(self.absolute(resumed, 8, '101.75')['total']), Decimal('87.85'))

    def test_same_exposure_can_confirm_an_earlier_uncredited_prefix(self):
        crop = self.crop(self.base)
        refined = self.absolute(crop, 5, 101)
        self.assertEqual(Decimal(refined['total']), Decimal('87.1'))
        self.assertIs(self.absolute(refined, 5, 101), refined)

    def test_verified_zero_and_round_trip_never_decrease(self):
        crop = self.crop(self.base, 5, 1.5)
        resumed = self.absolute(crop, 7, '101.5')
        self.assertEqual(gas.payload(resumed)['value_ft3'], crop['total'])
        high = self.crop(self.base, 5, 1.7)
        invalid = self.absolute(high, 7, '101.5')
        self.assertEqual(invalid['total'], high['total'])
        self.assertIsNone(gas.payload(invalid)['value_ft3'])

    def test_old_record_or_repair_without_paired_level_never_invents_credit(self):
        old = self.crop(self.base)
        del old['paired_register']
        self.assertEqual(self.absolute(old, 7, '101.50')['status'], 'new_baseline')
        repaired = self.crop(dict(self.base, identity=['position_repair','revision']))
        self.assertNotIn('paired_register', repaired)
        changed = self.crop(self.crop(self.base),6,.75,segment='other')
        self.assertNotIn('paired_register', changed)

    def test_failed_or_missing_exposure_on_either_side_blocks_reconciliation(self):
        crop = self.crop(self.base)
        for event in (2, 6):
            for table in ('consumption_segment_links', 'capture_failure_boundaries'):
                with self.subTest(event=event,table=table):
                    with self.fixture.db as db:
                        db.execute(f'INSERT INTO {table} VALUES(?)',(event,))
                    blocked = self.absolute(crop,7,'101.50')
                    self.assertEqual(blocked['total'], crop['total'])
                    self.assertIsNone(gas.payload(blocked)['value_ft3'])
                    with self.fixture.db as db:
                        db.execute(f'DELETE FROM {table}')
            saved = self.samples.pop(event)
            self.assertEqual(self.absolute(crop,7,'101.50')['status'],'new_baseline')
            self.samples[event] = saved

    def test_wrong_source_and_unsupported_turn_decline_the_join(self):
        crop = self.crop(self.base)
        self.assertEqual(self.absolute(crop,7,'106.5')['status'],'new_baseline')
        self.assertIs(self.absolute(crop,7,'101.5',age=91),crop)
        for event in (1, 5, 7):
            for key in ('clock_id','context_id'):
                with patch.dict(self.samples[event][0], {key:'other'}):
                    self.assertEqual(self.absolute(crop,7,'101.5')['status'],'new_baseline')
        for altered in (dict(crop,sha='different'),
                        dict(crop,paired_register=dict(crop['paired_register'],sha='other')),
                        dict(crop,paired_register=dict(crop['paired_register'],identity=[1,'different','time']))):
            self.assertEqual(self.absolute(altered,7,'101.5')['status'],'new_baseline')

    def test_mqtt_restart_and_simultaneous_crop_do_not_replace_reconciled_value(self):
        crop = self.crop(self.base)
        src = self.samples[7][0]
        anchor = self.samples[1][0]
        display = dict(method=gas.METHOD, status='estimated', value_ft3='101.5', event_id=7,
                       source_sha256=src['source_sha256'], measured_at=src['captured_at'],
                       anchor_event_id=1, anchor_source_sha256=anchor['source_sha256'],
                       anchor_measured_at=anchor['captured_at'])
        obs = dict(method='photo_relative_turn_count', format_id=self.fixture.fmt, segment_id='active',
                   anchor_event_id=3, last_reset=self.samples[3][0]['captured_at'], event_id=7,
                   captured_at=src['captured_at'], source_sha256=src['source_sha256'], value=1,
                   minimum=.9, maximum=1.1, basis='committed_dial_crops')
        snap = dict(format=self.fixture.doc, _timing_event_id=7, _publication_segment_id='active',
                    _observed_energy_interval=obs, latest=dict(sha256=src['source_sha256'],
                    captured_at=src['captured_at']))
        class Clock(datetime):
            @classmethod
            def now(cls, zone=None):
                return datetime.fromisoformat(src['captured_at'])
        emitted = []
        out = SimpleNamespace(base='gas',config={'unique_id':'id'},daily=SimpleNamespace(store=self.fixture.store),
                              _publish=lambda topic,value,retain:emitted.append(json.loads(value)['tracked_gas']))
        motion = dict(source=src,display=display)
        with TemporaryDirectory() as tmp:
            path = Path(tmp)/'register.sqlite3'
            with closing(sqlite3.connect(path)) as db, db:
                db.execute('CREATE TABLE nominal_register(identity TEXT PRIMARY KEY, record TEXT)')
                db.execute('INSERT INTO nominal_register VALUES(?,?)',('id',json.dumps(dict(state=None,tracked_gas=crop))))
            with patch('nominal_register.transition',return_value=({'state':None},None)), \
                 patch('nominal_register.photo_projection',return_value=(None,False)), \
                 patch('nominal_register.project',return_value=(motion,True)), patch('nominal_register.datetime',Clock):
                for _ in range(2):
                    publisher = AbsolutePublisher(path)
                    publisher.repair_checked = publisher.position_checked = True
                    publisher.publish(out,None,snap)
            self.assertEqual([Decimal(v['value_ft3']) for v in emitted],[Decimal('87.6')]*2)
