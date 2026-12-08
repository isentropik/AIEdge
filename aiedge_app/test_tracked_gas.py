import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from nominal_register import AbsolutePublisher
from tracked_gas import METHOD, advance, from_measurement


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
