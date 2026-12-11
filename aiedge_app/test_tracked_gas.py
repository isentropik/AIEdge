import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from nominal_register import AbsolutePublisher
from tracked_gas import METHOD, advance, from_measurement, from_interval


def pending_fixture(directory, document, photos):
    from capture import Store
    from reading_format import validate
    store = Store(directory)
    revision = validate(document)[1]
    with store.connect() as db:
        db.execute('CREATE TABLE consumption_segments(segment_id TEXT PRIMARY KEY,format_id TEXT,first_event INTEGER)')
        db.execute('CREATE TABLE consumption_active(singleton INTEGER PRIMARY KEY,segment_id TEXT)')
        db.execute('CREATE TABLE consumption_segment_links(first_event INTEGER PRIMARY KEY)')
        db.execute('INSERT INTO consumption_segments VALUES(?,?,?)', ('segment', revision, photos[0]['event_id']))
        db.execute("INSERT INTO consumption_active VALUES(1,'segment')")
        sources = {}
        for p in photos:
            event, frame, stamp = p['event_id'], p['frame_id'], p['captured_at']
            tick = round(datetime.fromisoformat(stamp).timestamp()*1000000)
            db.execute('INSERT INTO frames VALUES(?,?,?,?,?,?,0)', ('cam',frame,stamp,p['received_at'],p['sha256'],1))
            db.execute('INSERT INTO capture_events VALUES(?,?,?)', (event,'cam',frame))
            db.execute('INSERT INTO capture_clocks VALUES(?,?,?,?)', ('cam',frame,'clock',tick))
            sources[event] = dict(event_id=event,camera='cam',clock_id='clock',monotonic_us=tick,captured_at=stamp,
                                  source_sha256=p['sha256'],format_id=revision,context_id='ctx')
    originals = SimpleNamespace(store=store,recognition=SimpleNamespace(observation_context='ctx'))
    return sources, originals


class TrackedGasTests(unittest.TestCase):
    def setUp(self):
        self.start = datetime.now(timezone.utc) - timedelta(seconds=80)

    def measurement(self, event, seconds, value, anchor=1):
        return dict(method=METHOD, status="estimated", value_ft3=str(value),
                    source_sha256=str(event).zfill(64), event_id=event,
                    measured_at=(self.start+timedelta(seconds=seconds)).isoformat(),
                    anchor_event_id=anchor, anchor_source_sha256=str(anchor).zfill(64),
                    anchor_measured_at=self.start.isoformat())

    def step(self, previous, doc, age=0):
        return from_measurement(previous, doc, datetime.fromisoformat(doc["measured_at"])+timedelta(seconds=age),90,0.47)

    def test_relative_interval_counts_only_after_its_origin_and_resumes_once(self):
        from test_event_recognition import DOC
        from reading_format import validate
        doc,fmt=validate(dict(DOC,maximum_rate_per_second=.47))
        prior=self.step(None,self.measurement(1,0,260000))
        def sample(event,seconds,amount,origin=3,offset=20):
            at=(self.start+timedelta(seconds=seconds)).isoformat()
            sha=str(event).zfill(64)
            obs=dict(method='photo_relative_turn_count',format_id=fmt,event_id=event,captured_at=at,source_sha256=sha,
                     segment_id='after',last_reset=(self.start+timedelta(seconds=offset)).isoformat(),
                     anchor_event_id=origin,value=amount,minimum=0,maximum=amount+.1)
            return dict(format=doc,latest=dict(sha256=sha,captured_at=at),_timing_event_id=event,
                        _publication_segment_id='after',_observed_energy_interval=obs)
        def apply(old,snap):
            return from_interval(old,snap,self.start+timedelta(seconds=80),90)
        first=sample(4,30,.25)
        one=apply(prior,first)
        self.assertEqual(one['total'],'0.25')
        self.assertIs(apply(one,first),one)
        self.assertIs(apply(one,dict(sample(5,40,.4),_publication_segment_id='other')),one)
        self.assertIs(apply(one,sample(5,40,80)),one)
        two=apply(one,sample(5,40,.4))
        self.assertEqual(float(two['total']),.4)
        refined=self.step(two,self.measurement(5,40,260100,anchor=5))
        self.assertEqual(refined['total'],two['total'])
        self.assertEqual(float(self.step(refined,self.measurement(6,50,260101,anchor=5))['total']),1.4)
        overlap=apply(two,sample(6,50,12,origin=2,offset=10))
        self.assertEqual(overlap['total'],two['total'])
        absolute=self.step(overlap,self.measurement(7,60,260100,anchor=7))
        self.assertEqual(absolute['total'],two['total'])
        self.assertEqual(float(self.step(absolute,self.measurement(8,70,260101,anchor=7))['total']),1.4)

    def test_normal_mqtt_poll_passes_only_this_polls_observed_interval(self):
        from test_mqtt_consumption import ConsumptionPublicationTests
        fixture=ConsumptionPublicationTests()
        fixture.setUp()
        snapshot=fixture.s
        raw=dict(snapshot['consumption'])
        raw.update(state='unavailable',observation_accepted=False,value=None)
        snapshot['consumption']=raw
        sample=dict(method='photo_relative_turn_count',value=.2,minimum=0,maximum=.3,
                    format_id=raw['format_id'],segment_id=raw['segment_id'],event_id=8,
                    source_sha256=raw['source_sha256'],captured_at=raw['through_captured_at'],
                    last_reset=raw['anchor_captured_at'],anchor_event_id=7)
        with TemporaryDirectory() as temp:
            output=fixture.worker(temp)
            self.addCleanup(output.close)
            output.observed_gas=SimpleNamespace(state=lambda *args:sample)
            with patch.object(output.gas_sensors.absolute,'publish') as meter:
                output.publish_snapshot(snapshot)
                self.assertEqual(meter.call_args.args[2]['_observed_energy_interval'],sample)
                output.observed_gas=SimpleNamespace(state=lambda *args:None)
                output.publish_snapshot(snapshot)
                self.assertIsNone(meter.call_args.args[2]['_observed_energy_interval'])
                self.assertNotIn('_observed_energy_interval',snapshot)

    def test_replayed_readings_gaps_and_unconfirmed_motion(self):
        first=self.measurement(1,0,260000)
        self.assertIsNone(self.step(None,first,age=86400))
        point=self.step(None,first)
        self.assertIs(self.step(point,dict(first,value_ft3="260500")),point)
        self.assertIs(self.step(point,dict(first,status="held_at_last_reading")),point)
        self.assertIs(advance(point,{"needs_confirmation":True,"display":first},True,self.start,90,.47),point)
        good=self.step(point,self.measurement(2,10,260001))
        self.assertEqual(good["total"],"1")
        for candidate in (self.measurement(3,20,260011,anchor=3),self.measurement(3,20,260501),
                          self.measurement(3,200,260002),self.measurement(3,20,260000)):
            baseline=self.step(good,candidate)
            self.assertEqual((baseline["status"],baseline["total"]),("new_baseline","1"))

    def test_processing_hold_requires_the_same_uninterrupted_capture_stream(self):
        from tracked_gas import awaiting_accounting
        document = dict(version=1,pipeline_id='a'*64,unit='ft3',maximum_rate_per_second=.47,
                        dials=[dict(index=0,value_per_revolution=5,position_error=.01)])
        points = [self.measurement(i,10*i,200+i) for i in (1,2,3)]
        photos = [dict(event_id=p['event_id'],frame_id=str(p['event_id']),captured_at=p['measured_at'],
                       received_at=p['measured_at'],sha256=p['source_sha256']) for p in points]
        with TemporaryDirectory() as tmp:
            sources, originals = pending_fixture(tmp,document,photos)
            snapshot = dict(format=document, _pending_energy_head=3, _publication_segment_id='segment')
            motion = dict(source=sources[1],display=points[0])
            self.assertTrue(awaiting_accounting(snapshot,motion,originals))
            self.assertFalse(awaiting_accounting(dict(snapshot,_pending_energy_head=None),motion,originals))
            self.assertFalse(awaiting_accounting(dict(snapshot,_pending_energy_head=2),motion,originals))
            self.assertFalse(awaiting_accounting(dict(snapshot,_publication_segment_id='other'),motion,originals))
            self.assertFalse(awaiting_accounting(snapshot,dict(motion,needs_confirmation=True),originals))
            for change in ("INSERT INTO capture_failure_boundaries VALUES(1,1,'camera_timeout','unknown')",
                           "INSERT INTO capture_failure_boundaries VALUES(1,3,'camera_timeout','unknown')",
                           "INSERT INTO consumption_segment_links VALUES(2)",
                           "UPDATE capture_clocks SET clock_id='rebooted' WHERE frame_id='2'",
                           "UPDATE capture_clocks SET monotonic_us=0 WHERE frame_id='2'",
                           "DELETE FROM capture_events WHERE event_id=2",
                           "UPDATE frames SET sha256='changed' WHERE frame_id='1'"):
                with self.subTest(change=change), originals.store.connect() as db:
                    from tracked_gas import uninterrupted
                    db.execute('SAVEPOINT test_change')
                    db.execute(change)
                    self.assertFalse(uninterrupted(db,sources[1],3,'segment'))
                    db.execute('ROLLBACK TO test_change')

    def test_ambiguous_origin_preserves_only_an_adjacent_verified_counter(self):
        from decimal import Decimal
        from observed_gas import advance as follow, publication
        from tracked_gas import at_relative_origin
        doc = dict(version=1,pipeline_id='a'*64,unit='ft3',maximum_rate_per_second=.47,
                   dials=[dict(index=0,value_per_revolution=5,position_error=.1)])
        photos = [dict(event_id=i,frame_id=str(i),captured_at=(self.start+timedelta(seconds=12*i)).isoformat(),
                       received_at=self.start.isoformat(),sha256=str(i).zfill(64)) for i in (1,2)]
        with TemporaryDirectory() as tmp:
            sources, originals = pending_fixture(tmp,doc,photos)
            prev, src = sources[1], sources[2]
            phase = (Decimal('.95'),Decimal('1.05'))
            def step(track, source, reason=None):
                return follow(track,source,phase,[],Decimal(5),Decimal('.47'),reason)
            last = step(None,prev)
            ambiguous = step(last,src)
            self.assertIsNone(publication(ambiguous,None,'segment',False))
            origin = publication(ambiguous,None,'segment',True)
            for cause in ('capture_failure','observation_discontinuity','inconsistent_observations'):
                self.assertIsNone(publication(step(last,src,cause),None,'segment',True))
            snapshot = dict(format=doc,_publication_segment_id='segment',_timing_event_id=2,
                            latest=photos[1],_observed_energy_origin=origin)
            energy = dict(event=1,at=prev['captured_at'],sha=prev['source_sha256'],
                          identity=['relative',prev['format_id'],'segment',0,self.start.isoformat()])
            self.assertTrue(at_relative_origin(snapshot,energy,originals))
            absolute = dict(energy,level='263801.64',identity=[1,'anchor',self.start.isoformat()])
            self.assertTrue(at_relative_origin(snapshot,absolute,originals))
            for field, value in [('source_sha256','x'),('clock_id','other'),('monotonic_us',0),('context_id','other')]:
                counterfeit = dict(origin,source=dict(src,**{field:value}))
                self.assertFalse(at_relative_origin(dict(snapshot,_observed_energy_origin=counterfeit),energy,originals))
            with originals.store.connect() as db:
                db.execute("INSERT INTO capture_failure_boundaries VALUES(1,1,'camera_timeout','unknown')")
            self.assertFalse(at_relative_origin(snapshot,energy,originals))

    def test_mqtt_retry_and_restart_count_a_photo_once(self):
        with TemporaryDirectory() as folder:
            path=Path(folder)/"mqtt.sqlite3"
            messages=[]
            fail_next=False
            def send(topic,data,retain):
                nonlocal fail_next
                if topic=="meter/absolute_nominal":
                    if fail_next:
                        fail_next=False
                        raise OSError("disconnected")
                    messages.append(json.loads(data)["tracked_gas"])
            output=SimpleNamespace(base="meter",config={"unique_id":"fixture"},_publish=send)
            snapshot={"format":{"maximum_rate_per_second":.47}}
            def publish(publisher,doc):
                source=dict(event_id=doc["event_id"],source_sha256=doc["source_sha256"],captured_at=doc["measured_at"])
                motion={"display":doc,"source":source}
                publisher.repair_checked=True
                with patch("nominal_register.transition",return_value=({"state":None},None)), \
                     patch("nominal_register.photo_projection",return_value=(None,False)), \
                     patch("nominal_register.project",return_value=(motion,True)):
                    publisher.publish(output,None,snapshot)
            first=AbsolutePublisher(path)
            publish(first,self.measurement(1,0,260000))
            next_photo=self.measurement(2,10,260002)
            fail_next=True
            with self.assertRaises(OSError):
                publish(first,next_photo)
            restarted=AbsolutePublisher(path)
            publish(restarted,next_photo)
            publish(restarted,next_photo)
            publish(restarted,self.measurement(3,20,260102,anchor=3))
            publish(restarted,self.measurement(4,30,260103,anchor=3))
            self.assertEqual([p["value_ft3"] for p in messages],["0","2",None,"3"])

    def test_relative_hold_checks_every_committed_photo_and_original_checkpoint(self):
        from tracked_gas import holding_relative_counter
        doc=dict(version=1,pipeline_id='a'*64,unit='ft3',maximum_rate_per_second=.47,
                 dials=[dict(index=0,value_per_revolution=5,position_error=.1)])
        photos=[dict(event_id=i,frame_id=str(i),captured_at=(self.start+timedelta(seconds=i*10)).isoformat(),
                     received_at=self.start.isoformat(),sha256=str(i).zfill(64)) for i in (1,2,3)]
        with TemporaryDirectory() as directory:
            sources, originals=pending_fixture(directory,doc,photos)
            with originals.store.connect() as db:
                db.execute('CREATE TABLE IF NOT EXISTS event_recognition_bindings(event_id,pipeline,context)')
                db.execute('CREATE TABLE IF NOT EXISTS compact_exposures(event_id PRIMARY KEY,original_sha,pipeline)')
                db.executemany('INSERT INTO compact_exposures(event_id,original_sha,pipeline) VALUES(?,?,?)',
                               [(i,s['source_sha256'],doc['pipeline_id']) for i,s in sources.items()])
            source=sources[1]
            energy=dict(event=1,at=source['captured_at'],sha=source['source_sha256'],relative_value='0',
                        identity=['relative',source['format_id'],'segment'])
            def origin(n):
                return dict(format=doc,latest=photos[n-1],_timing_event_id=n,_publication_segment_id='segment',
                            _observed_energy_origin=dict(method='photo_relative_interval_origin',segment_id='segment',
                                                         previous=sources[n-1],source=sources[n]))
            self.assertTrue(holding_relative_counter(origin(2),energy,originals))
            self.assertTrue(holding_relative_counter(origin(3),energy,originals))
            pending=dict(format=doc,_publication_segment_id='segment',_pending_energy_head=3)
            self.assertTrue(holding_relative_counter(pending,energy,originals))
            self.assertFalse(holding_relative_counter(dict(pending,_pending_energy_head=None),energy,originals))
            self.assertFalse(holding_relative_counter(pending,dict(energy,sha='wrong'),originals))
            self.assertFalse(holding_relative_counter(dict(pending,_publication_segment_id='other'),energy,originals))
            changes = [
                ("UPDATE capture_clocks SET clock_id='different' WHERE frame_id='2'", "UPDATE capture_clocks SET clock_id='clock'"),
                ("UPDATE compact_exposures SET pipeline='different' WHERE event_id=2", "UPDATE compact_exposures SET pipeline=?"),
                ("INSERT INTO event_recognition_bindings(event_id,context,pipeline) VALUES(2,'different','different')",
                 "DELETE FROM event_recognition_bindings"),
                ("INSERT INTO consumption_segment_links VALUES(2)", "DELETE FROM consumption_segment_links"),
                ("INSERT INTO capture_failure_boundaries VALUES(1,1,'timeout','unknown')", "DELETE FROM capture_failure_boundaries"),
            ]
            for change, undo in changes:
                with self.subTest(change=change):
                    with originals.store.connect() as db:
                        db.execute(change)
                    self.assertFalse(holding_relative_counter(pending,energy,originals))
                    with originals.store.connect() as db:
                        db.execute(undo,(doc['pipeline_id'],) if '?' in undo else ())
