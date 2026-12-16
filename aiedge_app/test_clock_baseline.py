"""Energy continuity while the meter starts a separate UTC segment."""
from contextlib import closing
from datetime import datetime,timedelta,timezone
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from types import SimpleNamespace as NS
import unittest
from unittest.mock import patch

from absolute_motion import METHOD
from nominal_register import AbsolutePublisher
from test_tracked_gas import pending_fixture
import tracked_gas as gas


def seed(folder,doc,frames,context,segment,old_segment):
    sources,originals=pending_fixture(folder,doc,frames)
    originals.recognition.observation_context=context
    originals.completed=lambda *args:None
    first=frames[1]['event_id']
    with originals.store.connect() as db:
        for row in frames:
            epoch,tick=row['frame_id'].split('-')
            source=sources[row['event_id']]
            source.update(clock_id=epoch,monotonic_us=int(tick,16),context_id=context)
            db.execute('UPDATE capture_clocks SET clock_id=?,monotonic_us=? WHERE frame_id=?',(epoch,int(tick,16),row['frame_id']))
        db.execute('UPDATE consumption_active SET segment_id=?',(segment,))
        db.execute('UPDATE consumption_segments SET segment_id=?',(old_segment,))
        db.execute('INSERT INTO consumption_segments VALUES(?,?,?)',(segment,source['format_id'],first))
        db.execute('ALTER TABLE consumption_segment_links ADD COLUMN segment_id TEXT')
        db.execute('ALTER TABLE consumption_segment_links ADD COLUMN unresolved_gap_reason TEXT')
        db.execute('INSERT INTO consumption_segment_links VALUES(?,?,?)',(first,segment,'capture_clock_utc_discontinuity'))
    return sources,originals


def snapshot(doc,photo,source,segment):
    consumption=dict(state='ambiguous',event_id=photo['event_id'],observation_accepted=True,
                     observation_context=source['context_id'],format_id=source['format_id'],
                     segment_id=segment,source_sha256=photo['sha256'])
    return dict(format=doc,latest=photo,consumption=consumption,_publication_segment_id=segment,
                _timing_event_id=photo['event_id'])


def emit(pub,point,snap,now,current=True):
    output=NS(base='meter',interval=10,config={'unique_id':'id'},_publish=lambda *args:None)
    with patch('nominal_register.transition',return_value=({'state':None},None)), \
         patch('nominal_register.photo_projection',return_value=(None,False)), \
         patch('nominal_register.project',return_value=(point,current)), \
         patch('nominal_register.datetime',wraps=datetime) as clock:
        clock.now.return_value=now
        pub.publish(output,{},snap)
    return pub.displayed[1].get('tracked_gas')


class ClockBaselineTests(unittest.TestCase):
    def setUp(self):
        tmp=TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path=Path(tmp.name)/'counter.sqlite'
        self.doc=dict(version=1,pipeline_id='a'*64,unit='ft3',maximum_rate_per_second=.47,
                      dials=[dict(index=0,value_per_revolution=5,position_error=.01)])
        self.now=datetime.now(timezone.utc)
        self.origin=self.now-timedelta(seconds=35)
        frames=[]
        for i,offset in enumerate((0,10.3,20.3),1):
            at=(self.origin+timedelta(seconds=offset)).isoformat()
            frames.append(dict(event_id=i,frame_id='epoch-'+format(i*10000000,'x'),captured_at=at,received_at=at,sha256=str(i)*64))
        self.frames=frames
        sources,self.originals=seed(tmp.name,self.doc,frames,'ctx','next','previous')
        self.track=[]
        for i in (1,3):
            a=frames[0 if i==1 else 1]
            point=dict(event_id=i,source_sha256=str(i)*64,measured_at=frames[i-1]['captured_at'],
                       value_ft3='2500' if i==1 else '2500.5',method=METHOD,status='estimated',
                       anchor_event_id=a['event_id'],anchor_source_sha256=a['sha256'],anchor_measured_at=a['captured_at'])
            self.track.append(dict(display=point,source=sources[i]))
        self.snap=snapshot(self.doc,frames[2],sources[3],'next')
        self.pub=AbsolutePublisher(self.path)
        self.pub.repair_checked=self.pub.position_checked=True
        self.pub.originals=self.originals
        prior=gas.advance(None,self.track[0],True,self.now,90,.47)
        self.prior=dict(prior,total='123.5',status='tracking')
        with closing(sqlite3.connect(self.path)) as db,db:
            db.execute('CREATE TABLE nominal_register(identity TEXT PRIMARY KEY,record TEXT NOT NULL)')
            db.execute('INSERT INTO nominal_register VALUES (?,?)',('id',json.dumps(dict(
                state=None,absolute_motion=self.track[0],tracked_gas=self.prior))))
        self.pub.displayed=('id',dict(self.track[0]['display'],tracked_gas=gas.payload(self.prior)))

    def check(self):
        return emit(self.pub,self.track[1],self.snap,self.now)

    def test_prior_timestamp_and_new_baseline_are_distinct(self):
        counter=self.check()
        self.assertEqual(counter,dict(gas.payload(self.prior),status='held_at_last_reading',reason='capture_clock_utc_discontinuity'))
        self.assertEqual(self.pub.displayed[1]['event_id'],3)
        self.assertEqual(self.check(),counter)
        with closing(sqlite3.connect(self.path)) as db:
            energy=json.loads(db.execute('SELECT record FROM nominal_register').fetchone()[0])['tracked_gas']
        self.assertEqual((energy['total'],energy['event'],energy['status']),('123.5',3,'new_baseline'))
        self.assertIsNone(gas.payload(energy)['value_ft3'])
        self.now=self.origin+timedelta(seconds=91)
        self.assertIsNone(self.check()['value_ft3'])

    def test_no_previous_display(self):
        self.pub.displayed=None
        self.assertIsNone(self.check()['value_ft3'])

    def test_bad_hash_or_rejected_observation(self):
        self.snap['consumption']['source_sha256']='wrong'
        self.assertIsNone(self.check()['value_ft3'])

    def test_rejected_observation(self):
        self.snap['consumption']['observation_accepted']=False
        self.assertIsNone(self.check()['value_ft3'])

    def test_changed_context(self):
        self.originals.recognition.observation_context='changed'
        self.assertIsNone(self.check()['value_ft3'])

    def test_failure_or_other_clock_break(self):
        energy=gas.advance(self.prior,self.track[1],True,self.now,90,.47)
        for sql in ("INSERT INTO capture_failure_boundaries VALUES(1,2,'timeout','unknown')",
                    "UPDATE consumption_segment_links SET unresolved_gap_reason='failed_capture'",
                    "UPDATE capture_clocks SET clock_id='reset' WHERE monotonic_us=20000000",
                    "UPDATE capture_clocks SET monotonic_us=31000000 WHERE monotonic_us=30000000",
                    "DELETE FROM capture_clocks WHERE monotonic_us=20000000",
                    "UPDATE frames SET sha256='wrong' WHERE frame_id='epoch-1312d00'"):
            with self.subTest(sql=sql),self.originals.store.connect() as db,closing(sqlite3.connect(':memory:')) as backup:
                db.backup(backup)
                db.execute(sql)
                db.commit()
                try:
                    self.assertIsNone(gas.clock_baseline_display(self.snap,self.originals,self.track[0],
                        self.prior,self.track[1],energy,gas.payload(self.prior),self.now,90))
                finally:backup.backup(db)

