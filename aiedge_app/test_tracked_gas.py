import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from nominal_register import AbsolutePublisher
from tracked_gas import METHOD, advance, from_measurement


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
