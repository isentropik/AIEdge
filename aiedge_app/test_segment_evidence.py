from datetime import timedelta
from hashlib import sha256
import json
import unittest
import test_pending_range
from reading_format import validate
from segment_evidence import confirmed_range, constrained_upper


def absolute(*lows):
    return dict(unit='ft3', provenance='temporal_consumption_bounds',
                bounds=dict(state='bounded', wraps_register=False,
                            ranges=[dict(lower=x, upper=x+.1) for x in lows]))


class EvidenceTests(unittest.TestCase):
    def setUp(self):
        f=test_pending_range.PendingRangeTests()
        f.setUp()
        self.addCleanup(f.doCleanups)
        self.store,self.time=f.store,f.origin
        self.doc=f.snapshot['format']
        self.doc['dials'].insert(0,dict(index=1,value_per_revolution=1000,position_error=.1))
        fmt=validate(self.doc)[1]
        self.obs=dict(event_id=3,segment_id=f.segment,format_id=fmt,source_sha256='3'*64,
                      captured_at=(self.time+timedelta(seconds=20)).isoformat(),
                      segment_started_at=self.time.isoformat(),unresolved_gap=f.record['unresolved_gap'])
        with self.store.connect() as db:
            db.execute('UPDATE consumption_segments SET format_id=?',(fmt,))
            db.execute('CREATE TABLE consumption_accepted_full_observations(segment_id,event_id,result_sha256)')
            db.execute('DELETE FROM consumption_records')
            for e in (1,2):
                stamp=(self.time+timedelta(seconds=10*(e-1))).isoformat()
                q=dict(f.record,format_id=fmt,event_id=e,source_sha256=str(e)*64,through_captured_at=stamp,
                       anchor_captured_at=self.time.isoformat(),observation_support=dict(partial=False),
                       observation_full_anchor_event_id=1,observation_latest_full_event_id=e,
                       minimum=e-1,maximum=e-1,absolute=absolute(10+e))
                s=json.dumps(q)
                db.execute('INSERT INTO consumption_accepted_full_observations VALUES(?,?,?)',
                           (f.segment,e,sha256(s.encode()).hexdigest()))
                db.execute('INSERT INTO consumption_records VALUES(?,?,?)',(f.segment,e,s))

    def get(self,age=30):
        return confirmed_range(self.store,self.obs,self.doc,90,self.time+timedelta(seconds=age))

    def test_keeps_own_time_and_expires(self):
        full=self.get()
        self.assertEqual(full['event_id'],2)
        self.assertEqual(full['captured_at'],(self.time+timedelta(seconds=10)).isoformat())
        self.assertEqual(full['maximum'],1)
        self.assertIsNone(self.get(100))
        self.assertIsNone(self.get(9))

    def test_reject_mixed_hash(self):
        self.obs['source_sha256']='a'*64
        self.assertIsNone(self.get())

    def test_reject_damaged_evidence(self):
        with self.store.connect() as db:
            db.execute("UPDATE consumption_records SET result='{}' WHERE event_id=2")
        self.assertIsNone(self.get())

    def test_reject_gap_inside_segment(self):
        with self.store.connect() as db:
            db.execute("INSERT INTO capture_failure_boundaries VALUES(1,1,'timeout','unknown')")
        self.assertIsNone(self.get())

    def test_reject_clock_break(self):
        with self.store.connect() as db:
            db.execute("UPDATE capture_clocks SET clock_id='changed' WHERE frame_id='3'")
        self.assertIsNone(self.get())

    def test_reject_unrelated_segment(self):
        self.obs['segment_id']='4'*32
        self.assertIsNone(self.get())

    def test_early_evidence_eliminates_an_anchor_band(self):
        records=[dict(maximum=0,absolute=absolute(19.4,24.4,29.4)),
                 dict(maximum=.55,absolute=absolute(24.85,29.85)),
                 dict(minimum=6.2,maximum=26.6,absolute=absolute(30.9,45.9))]
        self.assertAlmostEqual(constrained_upper(records,1000),21.6)
        # A register rollover, missing evidence or a contradiction keeps the broader result.
        self.assertEqual(constrained_upper(records,50),26.6)
        records[1].pop('absolute')
        self.assertEqual(constrained_upper(records,1000),26.6)
        records[1]['absolute']=absolute(40)
        self.assertEqual(constrained_upper(records,1000),26.6)

