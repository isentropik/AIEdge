import json
from datetime import datetime, timedelta, timezone
from decimal import Decimal as D
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from capture import Store
from observed_gas import ObservedGas, advance, receipted
from reading_format import validate


class RelativeTurns(unittest.TestCase):
    doc = dict(version=1,pipeline_id='a'*64,unit='ft3',maximum_rate_per_second=.47,
               dials=[dict(index=i,value_per_revolution=p,position_error=.1) for i,p in enumerate((1000,100,5))])
    fmt = validate(doc)[1]
    start = datetime(2026,12,7,tzinfo=timezone.utc)
    segment = 'b'*32

    def source(self, event, sec):
        return dict(event_id=event,context_id='c'*64, format_id=self.fmt, camera='fixture',
                    source_sha256=f'{event:064x}',captured_at=(self.start+timedelta(seconds=sec)).isoformat(),
                    request_sha256=f'{event+70:064x}',clock_id='clock',monotonic_us=sec*1_000_000)

    def phase(self, center):
        return D(center)-D('.05'), D(center)+D('.05')

    def step(self, prior, event, sec, center, options=(), reason=None):
        return advance(prior,self.source(event,sec),self.phase(center),options,D(5),D('.47'),reason)

    def test_distinct_absolute_positions_same_usage_through_rollover(self):
        options = [self.phase('104.8'),self.phase('109.8')]
        track = self.step(None,1,0,'4.8',options)
        track = self.step(track,2,10,'.2')
        self.assertEqual(list(map(D,track['amount'])),[D('.4'),D('.3'),D('.5')])
        track = self.step(track,3,20,'.6',[self.phase('105.6')])
        self.assertEqual(list(map(D,track['amount'])),[D('.8'),D('.7'),D('.9')])
        self.assertEqual(len(track['paths']),1)

    def test_ambiguous_turn_is_unknown_then_new_interval(self):
        track = self.step(None,1,0,'1',[self.phase('101')])
        track = self.step(track,2,12,'1.1')
        self.assertIsNone(track['amount'])
        self.assertEqual(track['reason'],'ambiguous_turn_count')
        self.assertEqual(len(track['paths']),2)
        track = self.step(track,3,22,'1.2')
        self.assertEqual(track['start']['event_id'],2)
        self.assertEqual(D(track['amount'][0]),D('.1'))

    def test_stationary_and_partial_turn_never_charge_a_turn(self):
        track = self.step(None,1,0,'2',[self.phase('102')])
        for e in range(2,19):
            track=self.step(track,e,(e-1)*10,'2')
        self.assertEqual(list(map(D,track['amount'])),[D(0),D(0),D('.1')])

    def test_relative_rollover_and_later_absolute_aliases_keep_interval(self):
        track = self.step(None,1,0,'4.8')
        self.assertTrue(track['relative'])
        self.assertIsNone(track['amount'])
        track = self.step(track,2,10,'.2')
        self.assertEqual(list(map(D,track['amount'])),[D('.4'),D('.3'),D('.5')])
        track = self.step(track,3,20,'.6',[self.phase('105.6'),self.phase('110.6')])
        self.assertFalse(track['relative'])
        self.assertEqual(track['start']['event_id'],1)
        self.assertEqual(len(track['paths']),2)
        self.assertEqual(list(map(D,track['amount'])),[D('.8'),D('.7'),D('.9')])
        track = self.step(track,4,30,'.9',[self.phase('105.9')])
        self.assertEqual(len(track['paths']),1)
        self.assertEqual(D(track['amount'][0]),D('1.1'))

    def test_stationary_relative_dial_and_ambiguous_extra_turn(self):
        track = self.step(None,1,0,'1')
        track = self.step(track,2,10,'1')
        self.assertEqual(list(map(D,track['amount'])),[D('0'),D('0'),D('.1')])
        track = self.step(track,3,22,'1.1')
        self.assertTrue(track['relative'])
        self.assertEqual(track['reason'],'ambiguous_turn_count')
        self.assertIsNone(track['amount'])
        track = self.step(track,4,32,'1.2',[self.phase('201.2')])
        self.assertEqual(track['start']['event_id'],3)
        self.assertEqual(D(track['amount'][0]),D('.1'))

    def test_queued_jpeg_cannot_invent_a_turn_between_two_parked_crops(self):
        src=self.source(2,10)
        full=dict(state='estimated',event_observation=src,
                  dial_positions=[dict(state='estimated',position=p) for p in (2,5,4)])
        data=([dict(result=full)],{2:(src,'consumption_positions_contradict_bounds')},{},{2:self.phase('.06')})
        raw=dict(source=src,bands_ft3=[['101.95','102.05']])
        pub=ObservedGas(None,None)
        _,phase,options,basis=pub.samples(self.doc,data,raw)[2]
        self.assertEqual((basis,phase,options),('compact',self.phase('.06'),[]))
        track=self.step(None,1,0,'.06',[self.phase('100.06')])
        track=advance(track,src,phase,options,D(5),D('.47'))
        track=self.step(track,3,20,'.06')
        self.assertEqual(list(map(D,track['amount'])),[D(0),D(0),D('.1')])

    def test_late_original_refines_pending_or_finalized_crops_at_same_timestamp(self):
        from compact_capture import initialize, digest
        from event_selection import encoded
        with TemporaryDirectory() as tmp:
            store = Store(tmp)
            sources = {i:self.source(i,i) for i in range(1,72)}
            originals = SimpleNamespace(store=store,recognition=SimpleNamespace(observation_context='c'*64),
                                        read_bands=lambda doc,src,phase:[(D('101'),D('101'))])
            def capture_snapshot(e):
                src = sources[e]
                c = dict(reason='consumption_partial_requires_full_anchor',state='unavailable',observation_accepted=False,
                         segment_id=self.segment,format_id=self.fmt,event_observation=src,event_id=e,
                         observation_context=src['context_id'],source_sha256=src['source_sha256'])
                return dict(format=self.doc,consumption=c,_timing_event_id=e,_publication_segment_id=self.segment,
                            latest=dict(sha256=src['source_sha256'],captured_at=src['captured_at']))
            with store.connect() as db:
                initialize(db)
                db.execute('CREATE TABLE consumption_active(segment_id TEXT)')
                db.execute('CREATE TABLE consumption_segments(segment_id TEXT,format_id TEXT,first_event INTEGER)')
                db.execute('CREATE TABLE consumption_accepted_full_observations(segment_id TEXT)')
                db.execute('CREATE TABLE consumption_records(segment_id TEXT,event_id INTEGER,result TEXT)')
                db.execute('CREATE TABLE event_recognition_bindings(event_id INTEGER,pipeline TEXT,context TEXT,source_sha TEXT,request_sha TEXT)')
                db.execute('INSERT INTO consumption_active VALUES(?)',(self.segment,))
                db.execute('INSERT INTO consumption_segments VALUES(?,?,1)',(self.segment,self.fmt))
                for e,src in sources.items():
                    sha,pipeline = src['source_sha256'],self.doc['pipeline_id']
                    db.execute('INSERT INTO frames VALUES(?,?,?,?,?,?,0)',('fixture',str(e),src['captured_at'],src['captured_at'],sha,1))
                    db.execute('INSERT INTO capture_events VALUES(?,?,?)',(e,'fixture',str(e)))
                    db.execute('INSERT INTO capture_clocks VALUES(?,?,?,?)',('fixture',str(e),'clock',src['monotonic_us']))
                    db.execute('INSERT INTO event_recognition_bindings VALUES(?,?,?,?,?)',(e,pipeline,src['context_id'],sha,src['request_sha256']))
                    rows = [dict(state='unavailable',position=None) for i in range(2)]+[dict(state='estimated',position=2)]
                    raw = encoded(dict(state='estimated',source_sha256=sha,pipeline_id=pipeline,compact_packet_sha256=sha,
                                       dial_positions=rows,observation_support=dict(schema_version=1,source_sha256=sha,
                                                            pipeline_id=pipeline,observed=[False,False,True])))
                    db.execute('INSERT INTO compact_exposures VALUES(?,?,?,?,?,?,?,?,?)',(e,sha,b'x',sha,int(e==3),pipeline,2,raw,digest(raw.encode())))
            def bindings(_,db,doc,head,segment,first,last):
                receipts = receipted(db,doc,head,first,last)
                return {i:(sources[i],self.phase('1'),originals.read_bands(doc,sources[i],None) if i in receipts else [],'compact')
                        for i in range(first,last+1)}
            def check(out,e,pending=False):
                snap=capture_snapshot(e)
                if pending:
                    snap.update(consumption=None,_observed_publication_pending=True)
                return out.state(snap,90,datetime.fromisoformat(sources[e]['captured_at']))
            with patch.object(ObservedGas,'bindings',bindings),patch.object(ObservedGas,'samples',lambda _,doc,b,p:b):
                preview=ObservedGas(originals,Path(tmp)/'preview.sqlite')
                finalized=ObservedGas(originals,Path(tmp)/'finalized.sqlite')
                self.assertIsNone(check(preview,1,True))
                self.assertEqual(check(preview,2,True)['anchor_event_id'],1)
                with store.connect() as db:
                    db.execute('INSERT INTO consumption_records VALUES(?,?,?)',(self.segment,2,encoded(capture_snapshot(2)['consumption'])))
                self.assertEqual(check(preview,3,True)['maximum'],.1)
                self.assertEqual(check(finalized,3)['maximum'],.1)
                # A second publisher is already over one replay page ahead when the original arrives.
                long=ObservedGas(originals,Path(tmp)/'long.sqlite')
                check(long,2)
                check(long,65)
                self.assertEqual(check(long,70)['maximum'],.1)
                sha=sources[3]['source_sha256']
                with store.connect() as db:
                    db.execute('INSERT INTO original_receipts VALUES(?,?,?,?,?,?,?)',('fixture',1,'wrong',sha,1,sha,3))
                self.assertEqual(check(preview,3,True)['maximum'],.1)
                with store.connect() as db:
                    db.execute('INSERT INTO original_receipts VALUES(?,?,?,?,?,?,?)',('fixture',2,'3',sha,1,sha,3))
                for out,pending in ((preview,True),(finalized,False)):
                    value=check(out,3,pending)
                    self.assertEqual((value['value'],value['minimum'],value['maximum']),(0,0,.05))
                    self.assertEqual((value['event_id'],value['captured_at']),(3,sources[3]['captured_at']))
                    self.assertEqual(check(ObservedGas(originals,out.path),3,pending),value)
                self.assertEqual(check(long,70)['event_id'],70)
                self.assertEqual(check(long,71)['event_id'],71)
                self.assertIsNone(long.refinement)
                with store.connect() as db:
                    db.execute("INSERT INTO capture_failure_boundaries VALUES(1,3,'body_timeout','unknown')")
                self.assertIsNone(check(preview,4,True))
                resumed=check(preview,5,True)
                self.assertEqual(resumed['anchor_event_id'],4)
                self.assertIsNone(resumed['unresolved_gap']['delta'])

    def test_missing_event_clock_discontinuity_and_capture_failure(self):
        seed = self.step(None,1,0,'1',[self.phase('101')])
        for source in (self.source(3,10),dict(self.source(2,10),clock_id='changed'),
                       dict(self.source(2,10),captured_at=self.source(2,20)['captured_at'])):
            resumed=advance(seed,source,self.phase('1.2'),[],D(5),D('.47'))
            self.assertIsNone(resumed['amount'])
            self.assertEqual(resumed['start'],source)
        track = self.step(seed,2,10,'1.2',[self.phase('101.2')],'capture_failure')
        self.assertIsNone(track['amount'])
        self.assertEqual(track['start']['event_id'],2)

    def test_publisher_uses_current_proof_and_keeps_real_boundary_through_restart(self):
        with TemporaryDirectory() as tmp:
            store = Store(tmp)
            originals = SimpleNamespace(store=store, recognition=SimpleNamespace(observation_context='c'*64))
            checkpoint=Path(tmp)/'mqtt-register.sqlite3'
            pub = ObservedGas(originals,checkpoint)
            sources = {e:self.source(e,e*10) for e in range(1,7)}
            with store.connect() as db:
                db.execute('CREATE TABLE consumption_active(segment_id TEXT)')
                db.execute('CREATE TABLE consumption_segments(segment_id TEXT,format_id TEXT,first_event INTEGER)')
                db.execute('CREATE TABLE consumption_accepted_full_observations(segment_id TEXT)')
                db.execute('CREATE TABLE consumption_records(segment_id TEXT,event_id INTEGER,result TEXT)')
                db.execute('CREATE TABLE event_recognition_bindings(event_id INTEGER,pipeline TEXT,context TEXT,source_sha TEXT,request_sha TEXT)')
                db.execute('INSERT INTO consumption_active VALUES(?)',(self.segment,))
                db.execute('INSERT INTO consumption_segments VALUES(?,?,1)',(self.segment,self.fmt))
                for e,s in sources.items():
                    db.execute('INSERT INTO frames VALUES(?,?,?,?,?,?,0)',('fixture',str(e),s['captured_at'],s['captured_at'],s['source_sha256'],1))
                    db.execute('INSERT INTO capture_events VALUES(?,?,?)',(e,'fixture',str(e)))
                    db.execute('INSERT INTO capture_clocks VALUES(?,?,?,?)',('fixture',str(e),'clock',s['monotonic_us']))
                    db.execute('INSERT INTO event_recognition_bindings VALUES(?,?,?,?,?)',
                               (e,self.doc['pipeline_id'],s['context_id'],s['source_sha256'],s['request_sha256']))
                db.execute("INSERT INTO capture_failure_boundaries VALUES(1,3,'body_timeout','unknown')")
            def snap(e):
                src=sources[e]
                return dict(format=self.doc, _publication_segment_id=self.segment,_timing_event_id=e,
                            latest=dict(sha256=src['source_sha256'],captured_at=src['captured_at']),
                            consumption=dict(event_observation=src,event_id=e,observation_accepted=False,state='unavailable',
                                reason='consumption_partial_requires_full_anchor',observation_context=src['context_id'],
                                segment_id=self.segment,format_id=self.fmt,source_sha256=src['source_sha256']))
            def bindings(_,db,doc,head,segment,first,last):
                return {e:(sources[e],self.phase(str(e/10)),[self.phase(str(100+e/10))] if e in (1,5) else [],'compact')
                        for e in range(first,last+1)}
            def state(pub,e):
                return pub.state(snap(e),90,self.start+timedelta(seconds=e*10))
            # Exercise the real ledger boundary, segment gate, clock, SQLite
            # checkpoint and publisher. Only the calibrated measurements are fixtures.
            with patch.object(ObservedGas,'bindings',bindings),patch.object(ObservedGas,'samples',lambda _,doc,b,p:b):
                self.assertIsNone(state(pub,1))
                self.assertEqual(state(pub,3)['value'],.2)
                self.assertIsNone(state(pub,4))
                self.assertEqual(state(pub,5)['value'],.1)
                self.assertFalse(pub.state(snap(6),1,self.start+timedelta(seconds=70)))
                result=state(pub,6)
                self.assertEqual((result['anchor_event_id'],result['value']), (4,.2))
                self.assertEqual(result['unresolved_gap'],dict(reason='capture_failure',first_event=4,delta=None))
                self.assertEqual(state(ObservedGas(originals,checkpoint),6),result)
                self.assertIsNone(state(pub,5))
                pending=dict(snap(6),consumption=None,_observed_publication_pending=True)
                delayed=ObservedGas(originals,Path(tmp)/'delayed.sqlite')
                with store.connect() as db:
                    db.execute('INSERT INTO consumption_records VALUES(?,?,?)',(self.segment,2,json.dumps(snap(2)['consumption'])))
                self.assertIsNone(delayed.state(pending,90,self.start+timedelta(seconds=61)))
                with store.connect() as db:
                    db.execute('INSERT INTO consumption_records VALUES(?,?,?)',(self.segment,5,json.dumps(snap(5)['consumption'])))
                resumed=delayed.state(pending,90,self.start+timedelta(seconds=61))
                self.assertEqual((resumed['event_id'],resumed['value'],resumed['captured_at']),
                                 (5,.1,sources[5]['captured_at']))
                self.assertIsNone(delayed.state(pending,10,self.start+timedelta(seconds=61)))
                self.assertIsNone(delayed.state(dict(pending,latest=snap(3)['latest']),90,self.start+timedelta(seconds=61)))
                with store.connect() as db:
                    db.execute("UPDATE capture_clocks SET clock_id='changed' WHERE frame_id='6'")
                self.assertIsNone(delayed.state(pending,90,self.start+timedelta(seconds=61)))
                with store.connect() as db:
                    db.execute("UPDATE capture_clocks SET clock_id='clock' WHERE frame_id='6'")
                with store.connect() as db:
                    db.execute('INSERT INTO consumption_records VALUES(?,?,?)',(self.segment,6,json.dumps(snap(6)['consumption'])))
                self.assertEqual(pub.state(pending,90,self.start+timedelta(seconds=61)),result)
                self.assertIsNone(pub.state(dict(pending,_observed_publication_pending=False),90))
                with store.connect() as db:
                    db.execute('INSERT INTO consumption_accepted_full_observations VALUES(?)',(self.segment,))
                self.assertIsNone(state(pub,6))
                self.assertIsNone(pub.state(pending,90,self.start+timedelta(seconds=61)))


if __name__=='__main__':
    unittest.main()
