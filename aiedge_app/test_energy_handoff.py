import sqlite3
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import tracked_gas as gas
from reading_format import validate


class HandoffTests(unittest.TestCase):
    def setUp(self):
        self.doc = dict(version=1,pipeline_id='a'*64,unit='ft3',maximum_rate_per_second=.47,
                        dials=[dict(index=0,value_per_revolution=5,position_error=.1)])
        self.fmt = validate(self.doc)[1]
        start = datetime.now(timezone.utc)
        self.samples = {}
        for i in range(1,14):
            stamp = (start+timedelta(seconds=10*i)).isoformat()
            src = dict(event_id=i,source_sha256=str(i).zfill(64),captured_at=stamp,clock_id='boot',
                       monotonic_us=10000000*i,camera='cam',context_id='ctx',format_id=self.fmt)
            center = Decimal(i-1)/4
            self.samples[i] = (src,(center,center+Decimal('.1')))
        self.db=sqlite3.connect(':memory:')
        self.addCleanup(self.db.close)
        self.db.executescript('CREATE TABLE capture_events(event_id,camera);'
                              'CREATE TABLE consumption_segment_links(first_event);'
                              'CREATE TABLE capture_failure_boundaries(after_event_id);')
        self.db.executemany("INSERT INTO capture_events VALUES(?,'cam')",[(i,) for i in self.samples])
        self.db.commit()
        @contextmanager
        def connect():
            with self.db: yield self.db
        self.store = SimpleNamespace(connect=connect)
        def phases(db,first,last,*args,**kwargs):
            return {i:s for i,s in self.samples.items() if first<=i<=last}
        self.enterContext(patch.object(gas,'phases',side_effect=phases))
        self.prior = self.absolute(None,1,100)

    def absolute(self,prior,event,value,*,age=0):
        src=self.samples[event][0]
        base=self.samples[1][0]
        display=dict(method=gas.METHOD,status='estimated',value_ft3=str(value),event_id=event,
                     source_sha256=src['source_sha256'],measured_at=src['captured_at'],
                     anchor_event_id=1,anchor_source_sha256=base['source_sha256'],anchor_measured_at=base['captured_at'])
        return gas.advance(prior,dict(display=display,source=src),True,
                           datetime.fromisoformat(src['captured_at'])+timedelta(seconds=age),
                           90,.47,store=self.store,document=self.doc)

    def test_verified_motion_and_open_gaps(self):
        self.assertEqual(Decimal(self.absolute(self.prior,13,103)['total']),3)
        self.assertEqual(self.absolute(self.prior,13,108)['status'],'new_baseline')
        self.assertIs(self.absolute(self.prior,13,103,age=91),self.prior)
        for table in ('capture_failure_boundaries','consumption_segment_links'):
            with self.db: self.db.execute(f'INSERT INTO {table} VALUES(8)')
            self.assertEqual(self.absolute(self.prior,13,103)['total'],'0')
            with self.db: self.db.execute(f'DELETE FROM {table}')
        self.samples.pop(8)
        self.assertEqual(self.absolute(self.prior,13,103)['total'],'0')

    def test_wrong_previous_photo_clock_or_context_never_supports_a_delta(self):
        self.assertEqual(self.absolute(dict(self.prior,sha='other'),13,103)['total'],'0')
        src=self.samples[6][0]
        for key in ('context_id','clock_id'):
            with patch.dict(src,{key:'other'}):
                self.assertEqual(self.absolute(self.prior,13,103)['total'],'0')

    def test_held_crop_and_refinement_count_the_same_edge_once(self):
        prior=self.absolute(self.prior,2,100.25)
        src=self.samples[3][0]
        obs=dict(method='photo_relative_turn_count',format_id=self.fmt,segment_id='s',
                 anchor_event_id=1,last_reset=self.samples[1][0]['captured_at'],event_id=3,
                 captured_at=src['captured_at'],source_sha256=src['source_sha256'],value=.5,minimum=.4,maximum=.6)
        snap=dict(format=self.doc,_timing_event_id=3,_publication_segment_id='s',_observed_energy_interval=obs,
                  latest=dict(sha256=src['source_sha256'],captured_at=src['captured_at']))
        counted=gas.from_interval(prior,snap,datetime.fromisoformat(src['captured_at']),90,store=self.store)
        self.assertEqual(Decimal(counted['total']),Decimal('.50'))
        self.assertIs(gas.from_interval(counted,snap,datetime.fromisoformat(src['captured_at']),90,store=self.store),counted)
        refined=self.absolute(counted,3,'100.50')
        self.assertEqual(refined['total'],counted['total'])
        self.assertEqual(Decimal(self.absolute(refined,4,'100.75')['total']),Decimal('.75'))
        with patch.object(gas,'phases',return_value={}):
            pending=gas.from_interval(prior,snap,datetime.fromisoformat(src['captured_at']),90,store=self.store)
        self.assertEqual(pending['total'],prior['total'])
        late=self.absolute(pending,3,'100.50')
        self.assertEqual(Decimal(late['total']),Decimal('.50'))
        self.assertIs(self.absolute(late,3,'100.50'),late)
        with self.db: self.db.execute('INSERT INTO capture_failure_boundaries VALUES(2)')
        held=gas.from_interval(prior,snap,datetime.fromisoformat(src['captured_at']),90,store=self.store)
        self.assertEqual(held['total'],prior['total'])
        self.assertEqual(self.absolute(held,3,'100.50')['total'],prior['total'])
