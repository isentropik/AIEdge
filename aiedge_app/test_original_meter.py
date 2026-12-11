import json
import sqlite3
import threading
import unittest
from contextlib import ExitStack, closing
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

import absolute_motion
import compact_capture
import original_meter
from capture import Store
from nominal_register import AbsolutePublisher
from reading_format import validate


class OriginalMeterTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store = Store(tmp.name)
        self.checkpoint = Path(tmp.name) / 'meter.db'
        self.doc, self.fmt = validate(dict(version=1, pipeline_id='a'*64, unit='ft3',
            maximum_rate_per_second=.25, dials=[dict(index=0,value_per_revolution=1000,position_error=.01),
                                                dict(index=1,value_per_revolution=5,position_error=.02)]))
        self.now = datetime.now(timezone.utc)
        self.samples = {}
        self.source(1, 'old', '.00')
        self.source(2, 'new', '.02')
        self.source(3, 'new', '.20')
        self.source(4, 'new', '.30')
        with self.store.connect() as db:
            compact_capture.initialize(db)
            db.execute('CREATE TABLE consumption_segments(segment_id TEXT PRIMARY KEY,format_id TEXT,first_event INTEGER)')
            db.execute('INSERT INTO consumption_segments VALUES(?,?,2)', ('seg', self.fmt))
            db.execute('CREATE TABLE consumption_segment_links(first_event INTEGER,delta REAL)')
            db.execute('INSERT INTO consumption_segment_links VALUES(2,NULL)')
            db.execute('CREATE TABLE IF NOT EXISTS capture_failure_boundaries(after_event_id INTEGER)')
        self.reader = SimpleNamespace(pipeline_id=self.doc['pipeline_id'], read_jpeg=self.read)
        self.rec = SimpleNamespace(reader=self.reader, lock=threading.Lock())
        stack = self.enterContext(ExitStack())
        for module in (absolute_motion, original_meter):
            stack.enter_context(patch.object(module, 'phases', self.phases))
        self.out = SimpleNamespace(config={'unique_id':'gas'}, base='gas', interval=10,
                                   daily=SimpleNamespace(store=self.store), _publish=lambda *args: None)
        self.pub = AbsolutePublisher(self.checkpoint)
        self.pub.originals = original_meter.OriginalMeter(self.store,self.rec)
        first = self.samples[1][0]
        track = absolute_motion.start(first, [(Decimal('100'), Decimal('100.01'))], 0)
        record = dict(state=None, absolute_motion=track, format_id=self.fmt,
                      source_identity=sha256(b'meter').hexdigest())
        with closing(sqlite3.connect(self.checkpoint)) as db, db:
            db.execute('CREATE TABLE nominal_register(identity TEXT PRIMARY KEY,record TEXT NOT NULL)')
            db.execute('INSERT INTO nominal_register VALUES(?,?)', ('gas',json.dumps(record)))

    def source(self, event, clock, pos):
        data = b'photo' + bytes([event])
        digest = sha256(data).hexdigest()
        src = dict(camera='meter', clock_id=clock, context_id='ctx', event_id=event, format_id=self.fmt,
            captured_at=(self.now-timedelta(seconds=(5-event)*10)).isoformat(), source_sha256=digest,
            monotonic_us=10000000*event)
        val = Decimal(pos)
        self.samples[event] = src, (val-Decimal('.01'), val+Decimal('.01'))
        with self.store.connect() as db:
            db.execute('INSERT INTO frames VALUES(?,?,?,?,?,?,0)',('meter',str(event),src['captured_at'],src['captured_at'],digest,len(data)))
            db.execute('INSERT INTO capture_events(camera,frame_id) VALUES(?,?)',('meter',str(event)))
            db.execute('INSERT INTO capture_clocks VALUES(?,?,?,?)',('meter',str(event),clock,src['monotonic_us']))
        (self.store.root/'images'/(digest+'.jpg')).write_bytes(data)

    def phases(self, db, first, last, doc, src, *, same_clock=True, **options):
        return {i:v for i,v in self.samples.items() if first<=i<=last
                and (not same_clock or v[0]['clock_id']==src['clock_id'])}

    def read(self, data):
        return dict(state='estimated',source_sha256=sha256(data).hexdigest(),pipeline_id='a'*64,
                    dial_positions=[dict(state='estimated',position=1),dict(state='estimated',position=.04)])

    def receipt(self, event=2, frame=None, crop_position=None):
        digest = self.samples[event][0]['source_sha256']
        phase = self.samples[event][1]
        scale = Decimal(str(self.doc['dials'][-1]['value_per_revolution'])) / 10
        pos = float(sum(phase) / (2 * scale)) if crop_position is None else crop_position
        result = json.dumps(dict(state='estimated',source_sha256=digest,pipeline_id='a'*64,
            compact_packet_sha256='b'*64,dial_positions=[dict(state='unavailable'),dict(state='estimated',position=pos)],
            observation_support=dict(schema_version=1,source_sha256=digest,pipeline_id='a'*64,observed=[False,True])))
        with self.store.connect() as db:
            db.execute('INSERT INTO compact_exposures VALUES(?,?,?,?,?,?,?,?,?)',
                       (event,'b'*64,b'',digest,1,'a'*64,1,result,sha256(result.encode()).hexdigest()))
            db.execute('INSERT INTO original_receipts VALUES(?,?,?,?,?,?,?)',
                       ('meter',event,frame or str(event),digest,6,'b'*64,event))

    def test_jpeg_anchor_also_intersects_the_saved_crop_on_each_turn(self):
        self.receipt(2, crop_position=.05)
        src, phase = self.samples[2]
        finding = dict(bands_ft3=[['100.01','100.03'],['105.01','105.03']], photo_center_ft3=105)
        with patch('original_dials.measure',return_value=finding):
            options, center = self.pub.originals.read_measurement(self.doc,src,phase)
            self.assertEqual(options,[(Decimal('100.015'),Decimal('100.03')),
                                      (Decimal('105.015'),Decimal('105.03'))])
            self.assertEqual(center,Decimal(105))
            finding['bands_ft3']=[['100.010','100.012']]
            self.assertEqual(self.pub.originals.read_measurement(self.doc,src,phase),([],None))
            finding['bands_ft3']=[['100.01','100.03']]
            with self.store.connect() as db:
                db.execute("UPDATE compact_exposures SET result_sha='' WHERE event_id=2")
            self.assertEqual(self.pub.originals.read_measurement(self.doc,src,phase),([],None))

    def publish(self, event=4):
        src = self.samples[event][0]
        c = dict(event_observation=src,format_id=self.fmt,segment_id='seg',event_id=event,
                 source_sha256=src['source_sha256'],observation_context='ctx',observation_support={'partial':True})
        snap = dict(format=self.doc,consumption=c,_timing_event_id=event,_publication_segment_id='seg',
                    latest=dict(sha256=src['source_sha256'],captured_at=src['captured_at']))
        obs = {k:src[k] for k in ('captured_at','source_sha256','event_id','format_id')}
        self.pub.publish(self.out,obs,snap)
        return self.pub.displayed[1]

    def retained_photo(self):
        from original_dials import preserve
        source, phase = self.samples[2]
        digest = source['source_sha256']
        image = self.store.image(digest)
        faces = SimpleNamespace(setup=SimpleNamespace(status=lambda:dict(revision='cal')))
        self.reader.read_jpeg = lambda data: dict(self.read(data), profile='cal')
        direct = self.pub.originals.read_bands(self.doc, source, phase)
        self.assertTrue(direct)
        self.assertTrue(preserve(self.store,self.rec,faces,self.doc,digest,image))
        self.assertTrue(preserve(self.store,self.rec,faces,self.doc,digest,image))
        with self.store.connect() as db:
            db.execute('INSERT INTO retired_images VALUES(?,0)',(digest,))
        (self.store.root/'images'/(digest+'.jpg')).unlink()
        return source, phase, direct

    def test_expired_evidence_requires_receipt_and_same_phase_format_and_checksum(self):
        source, phase, expected = self.retained_photo()
        meter = self.pub.originals
        self.assertEqual(meter.read_bands(self.doc,source,phase),expected)
        self.assertEqual(meter.read_bands(self.doc,source,(Decimal(2),Decimal(2))),[])
        self.assertEqual(meter.read_bands(self.doc,dict(source,format_id='other'),phase),[])
        self.assertEqual(self.publish()['event_id'],1)
        self.receipt()
        with self.store.connect() as db:
            db.execute("UPDATE original_dial_evidence SET record_sha='damaged'")
        self.assertEqual(self.publish()['event_id'],1)

    def test_expired_evidence_recovers_after_restart_without_filling_failed_capture(self):
        self.receipt()
        self.retained_photo()
        self.pub = AbsolutePublisher(self.checkpoint)
        self.pub.originals = original_meter.OriginalMeter(Store(self.store.root),self.rec)
        shown = self.publish()
        self.assertEqual((shown['event_id'],shown['anchor_event_id'],Decimal(shown['value_ft3'])),
                         (4,2,Decimal('100.29')))
        with self.store.connect() as db:
            self.assertEqual(db.execute('SELECT delta FROM consumption_segment_links WHERE first_event=2').fetchone(),(None,))

    def test_calibration_mismatch_prevents_evidence_commit(self):
        from original_dials import preserve
        digest = self.samples[2][0]['source_sha256']
        self.reader.read_jpeg = lambda data: dict(self.read(data), profile='other')
        faces = SimpleNamespace(setup=SimpleNamespace(status=lambda:dict(revision='cal')))
        with self.assertRaisesRegex(ValueError,'calibration_changed'):
            preserve(self.store,self.rec,faces,self.doc,digest,self.store.image(digest))
        with self.store.connect() as db:
            self.assertEqual(db.execute('SELECT COUNT(*) FROM original_dial_evidence').fetchone(),(0,))

    def test_confirm_held_register_requires_one_reachable_turn_from_two_distinct_photos(self):
        meter = self.pub.originals
        first, second = (self.samples[i][0] for i in (2,3))
        track = {'display': {'event_id':1, 'value_ft3':'100', 'measured_at':self.samples[1][0]['captured_at']}}
        options = [(Decimal(n),Decimal(n)+Decimal('.1')) for n in (101,106)]
        def prove(previous, current, result):
            meter.confirmation_photo = None
            self.assertIsNone(meter.confirm(track, first, previous, self.doc, Decimal('.25')))
            with patch('register_replay.page',side_effect=lambda db,doc,p,band,*_: [(current,band)]):
                return meter.confirm(track, current, result, self.doc, Decimal('.25'))
        self.assertEqual(prove(options,second,options[:1])['source'],second)
        self.assertIsNone(prove(options,second,options))
        self.assertIsNone(prove(options,second,options[1:]))  # 6 ft³ exceeds the 20-second allowance
        self.assertIsNone(prove(options,dict(second,source_sha256=first['source_sha256']),options[:1]))
        self.assertIsNone(prove(options,dict(second,clock_id='other'),options[:1]))

    def test_subsequent_photo_cannot_reintroduce_a_ruled_out_turn(self):
        meter = self.pub.originals
        first, second, third = [self.samples[i][0] for i in (2,3,4)]
        track = {'display': {'event_id':1,'value_ft3':'100','measured_at':self.samples[1][0]['captured_at']}}
        a,b,c = [(Decimal(i),Decimal(i)+Decimal('.1')) for i in (101,106,111)]
        rate = Decimal('.47')
        self.assertIsNone(meter.confirm(track,first,[a,b],self.doc,rate))
        with patch('register_replay.page',side_effect=lambda db,doc,src,band,*_: [(second,band)]):
            self.assertIsNone(meter.confirm(track,second,[a,b,c],self.doc,rate))
        with patch('register_replay.page',side_effect=lambda db,doc,src,band,*_: [(third,band)]):
            self.assertEqual(meter.confirm(track,third,[b,c],self.doc,rate)['band'],list(map(str,b)))

    def test_held_publisher_reanchors_from_new_segment_and_retains_outage(self):
        with closing(sqlite3.connect(self.checkpoint)) as db, db:
            record = json.loads(db.execute('SELECT record FROM nominal_register').fetchone()[0])
            record['absolute_motion']['needs_confirmation'] = True
            db.execute('UPDATE nominal_register SET record=?',(json.dumps(record),))
        self.receipt(2)
        self.receipt(3)
        def full(doc, src, measured):
            # Independently decoded full photos, in the new segment after event 1.
            return [(Decimal(100)+lo, Decimal(100)+hi) for lo,hi in [measured]], None
        with patch.object(self.pub.originals,'read_measurement',full), patch('register_replay.phases',self.phases):
            shown = self.publish()
        self.assertEqual((shown['anchor_event_id'],shown['event_id']), (3,4))
        self.assertEqual(Decimal(shown['value_ft3']),Decimal('100.29'))
        with self.store.connect() as db:
            self.assertEqual(db.execute('SELECT * FROM consumption_segment_links').fetchall(),[(2,None)])

    def test_receipted_photo_center_selects_the_same_turn_after_a_break(self):
        self.receipt(4)
        finding = dict(bands_ft3=[['100.29','100.31'],['105.29','105.31']], photo_center_ft3=105.2)
        with patch('original_dials.measure',return_value=finding):
            shown = self.publish()
        self.assertEqual(shown['event_id'],4)
        self.assertEqual(shown['anchor_event_id'],4)
        self.assertGreaterEqual(Decimal(shown['value_ft3']),105)
        self.assertLess(Decimal(shown['lower_ft3']),101)
        self.assertGreater(Decimal(shown['upper_ft3']),105)
        with self.store.connect() as db:
            self.assertEqual(db.execute('SELECT * FROM consumption_segment_links').fetchall(),[(2,None)])

    def test_photo_bounds_apply_only_to_the_matching_contiguous_meter(self):
        self.receipt(2)
        src = self.samples[4][0]
        bounds = [(Decimal('100'), Decimal('100.04')), (Decimal('105'), Decimal('105.04'))]
        track = absolute_motion.start(src, [(Decimal('100.29'), Decimal('100.31'))], Decimal(0))
        track['anchor'] = self.samples[2][0]
        track['outer'] = ['95','150']
        rate = Decimal('.25')
        meter = self.pub.originals
        with patch.object(meter, 'read_bands', return_value=bounds) as reader, patch('register_replay.phases',self.phases):
            current = meter.constrain_display(self.doc,track,rate)
            self.assertEqual(current['display']['bounds_photo_event_id'],2)
            self.assertEqual(current['display']['value_ft3'],track['display']['value_ft3'])
            self.assertGreaterEqual(Decimal(current['outer'][0]),100)
            self.assertLess(Decimal(current['outer'][1]),110)
            with self.store.connect() as db:
                failed = db.execute('INSERT INTO failures VALUES(?,?)',(src['captured_at'],'camera_timeout')).lastrowid
                db.execute('INSERT INTO capture_failure_boundaries VALUES(?,?,?,?)',(failed,3,'camera_timeout','unknown'))
            self.assertEqual(meter.constrain_display(self.doc,track,rate),track)
            self.assertEqual(reader.call_count,1)

    def test_retry_of_empty_evidence_requires_the_same_original_observations(self):
        import original_dials
        from event_selection import digest as checksum, encoded
        source, phase = self.samples[2]
        sha = source['source_sha256']
        image = self.store.image(sha)
        self.reader.read_jpeg = lambda data: dict(self.read(data), profile='cal')
        faces = SimpleNamespace(setup=SimpleNamespace(status=lambda:dict(revision='cal')))
        empty = dict(original_dials.measure(self.rec,faces,self.doc,sha,image),bands_ft3=[],format_id=self.fmt)
        with self.store.connect() as db:
            db.execute('INSERT INTO original_dial_evidence VALUES(?,?,?,?)',
                       (sha,self.fmt,encoded(empty),checksum(empty)))
        with patch.object(self.reader,'read_jpeg',return_value=dict(self.read(image),profile='other')):
            with self.assertRaisesRegex(ValueError,'calibration_changed'):
                original_dials.preserve(self.store,self.rec,faces,self.doc,sha,image)
        with self.store.connect() as db:
            self.assertEqual(original_dials.saved(db,sha,self.fmt,self.doc['pipeline_id']),empty)
        self.assertTrue(original_dials.preserve(self.store,self.rec,faces,self.doc,sha,image))
        with self.store.connect() as db:
            updated=original_dials.saved(db,sha,self.fmt,self.doc['pipeline_id'])
        self.assertEqual(updated['positions'],empty['positions'])
        self.assertTrue(updated['bands_ft3'])

    def test_late_receipt_reanchors_then_replays_and_survives_restart(self):
        self.assertEqual(self.publish()['event_id'],1)
        self.receipt()
        display=self.publish()
        self.assertEqual((display['event_id'],display['anchor_event_id']),(4,2))
        self.assertEqual(Decimal(display['value_ft3']),Decimal('100.29'))
        self.assertEqual(display['source_sha256'],self.samples[4][0]['source_sha256'])
        self.pub = AbsolutePublisher(self.checkpoint)
        self.assertEqual(self.publish(),display)
        with self.store.connect() as db:
            self.assertEqual(db.execute('SELECT * FROM consumption_segment_links').fetchall(),[(2,None)])

    def test_wrong_frame_wrong_pipeline_and_expired_original_cannot_reanchor(self):
        self.receipt(frame='3')
        self.assertEqual(self.publish()['event_id'],1)
        with self.store.connect() as db:
            db.execute("UPDATE original_receipts SET frame='2'")
        self.reader.pipeline_id='c'*64
        self.assertEqual(self.publish()['event_id'],1)
        self.reader.pipeline_id='a'*64
        (self.store.root/'images'/(self.samples[2][0]['source_sha256']+'.jpg')).write_bytes(b'damaged')
        self.assertEqual(self.publish()['event_id'],1)

    def test_a_second_gap_or_missing_intermediate_phase_stops_replay(self):
        self.receipt()
        del self.samples[3]
        self.assertEqual(self.publish()['event_id'],2)
        with self.store.connect() as db:
            db.execute('INSERT INTO consumption_segment_links VALUES(4,NULL)')
        self.assertEqual(self.publish()['event_id'],2)

    def test_first_install_bootstraps_only_after_receipt(self):
        with closing(sqlite3.connect(self.checkpoint)) as db, db:
            db.execute('DELETE FROM nominal_register')
        self.pub.displayed=None
        self.receipt()
        self.assertEqual((self.publish()['anchor_event_id'],self.publish()['event_id']),(2,4))

    def test_fine_only_tip_requires_fresh_bound_evidence_and_does_not_accept_usage(self):
        src = self.samples[4][0]
        pipeline = self.doc['pipeline_id']
        packet = 'b'*64
        support = dict(schema_version=1,source_sha256=src['source_sha256'],pipeline_id=pipeline)
        mask = [False,True]
        inference = dict(state='estimated',dial_positions=[dict(state='unavailable'),dict(state='estimated',position=.6)],
                         observation_support=dict(support,observed=mask),compact_packet_sha256=packet,
                         source_sha256=src['source_sha256'],pipeline_id=pipeline)
        raw = json.dumps(inference)
        record = dict(event_id=4,event_observation=src,source_sha256=src['source_sha256'],format_id=self.fmt,
                      segment_id='seg',observation_context='ctx',observation_accepted=False,state='unavailable',
                      reason='consumption_partial_requires_full_anchor',
                      observation_support=dict(support,partial=True,reader_observed=mask,document_observed=mask))
        self.rec.observation_context = 'ctx'
        with self.store.connect() as db:
            db.execute('CREATE TABLE consumption_records(segment_id TEXT,event_id INTEGER,result TEXT)')
            db.execute('CREATE TABLE consumption_active(singleton INTEGER,segment_id TEXT)')
            db.execute("INSERT INTO consumption_active VALUES(1,'seg')")
            db.execute("INSERT INTO consumption_records VALUES('seg',4,?)",(json.dumps(record),))
            db.execute('INSERT INTO compact_exposures VALUES(?,?,?,?,?,?,?,?,?)',
                       (4,packet,b'',src['source_sha256'],0,pipeline,1,raw,sha256(raw.encode()).hexdigest()))
        snap = dict(format=self.doc,consumption=record,_timing_event_id=4,_publication_segment_id='seg')
        completed = self.pub.originals.completed
        with patch.object(original_meter,'read_batch',return_value=[{'result':dict(inference,event_observation=src)}]):
            history, tip = completed(snap,self.now,90)
            self.assertEqual(tip,src)
            self.assertIs(history['consumption']['observation_accepted'],False)
            self.assertIsNone(completed(snap,self.now+timedelta(minutes=5),90))
            self.assertIsNone(completed(dict(snap,_publication_segment_id='other'),self.now,90))
            self.rec.observation_context = 'other'
            self.assertIsNone(completed(snap,self.now,90))
            self.rec.observation_context = 'ctx'
            with self.store.connect() as db:
                db.execute("UPDATE consumption_records SET result=?",(json.dumps(dict(record,reason='dial_unavailable')),))
            self.assertIsNone(completed(snap,self.now,90))
            with self.store.connect() as db:
                db.execute('UPDATE consumption_records SET result=?',(json.dumps(record),))
                db.execute("UPDATE compact_exposures SET result_sha='damaged'")
            self.assertIsNone(completed(snap,self.now,90))
