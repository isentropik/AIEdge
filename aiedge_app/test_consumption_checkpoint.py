"""A checkpoint may skip verified decisions, including after an interrupted write."""
import json
import sqlite3
import unittest
from unittest.mock import patch

from consumption import Consumption
from consumption_checkpoint import Checkpoints, digest
import test_consumption as fixture
import test_event_consumption as event_fixture


class SegmentInvalidationTests(unittest.TestCase):
    def test_source_and_boundary_corrections_only_invalidate_the_affected_segments(self):
        db = sqlite3.connect(':memory:')
        self.addCleanup(db.close)
        db.executescript('CREATE TABLE consumption_segments(segment_id PRIMARY KEY,first_event);'
                         'CREATE TABLE capture_events(event_id INTEGER PRIMARY KEY,camera,frame_id);'
                         'CREATE TABLE capture_clocks(camera,frame_id,monotonic_us);'
                         'CREATE TABLE capture_failure_boundaries(failure_id,after_event_id);'
                         'CREATE TABLE failures(reason);'
                         "INSERT INTO consumption_segments VALUES('old',1),('active',101);"
                         "INSERT INTO capture_events VALUES(40,'camera','a'),(100,'camera','b'),(101,'camera','c');"
                         "INSERT INTO capture_clocks VALUES('camera','a',10);")
        schema = Checkpoints.__new__(Checkpoints)
        schema.schema(db)
        db.executescript("INSERT INTO consumption_checkpoints VALUES('old',100,0,'ok','sha',0),"
                         "('active',200,0,'ok','sha',0);"
                         "DROP TRIGGER checkpoint_capture_clocks_UPDATE;"
                         "CREATE TRIGGER checkpoint_capture_clocks_UPDATE AFTER UPDATE ON capture_clocks "
                         "BEGIN UPDATE consumption_checkpoints SET body=NULL; END;")
        schema.schema(db)  # Upgrade a database with the old, unscoped definition.
        def affected(sql):
            db.execute("UPDATE consumption_checkpoints SET body='ok',generation=0,input_generation=0")
            db.execute(sql)
            return db.execute("SELECT segment_id,generation,input_generation FROM consumption_checkpoints "
                              "WHERE body IS NULL ORDER BY segment_id").fetchall()
        old, active = ('old',1,1), ('active',1,1)
        self.assertEqual(affected('UPDATE capture_clocks SET monotonic_us=11'), [old])
        self.assertEqual(affected("INSERT INTO capture_clocks VALUES('camera','b',12)"), [old])
        self.assertEqual(affected("UPDATE capture_clocks SET frame_id='c' WHERE frame_id='b'"), [active,old])
        self.assertEqual(affected("DELETE FROM capture_clocks WHERE frame_id='c'"), [active])
        self.assertEqual(affected('INSERT INTO capture_failure_boundaries VALUES(1,99)'), [old])
        self.assertEqual(affected('UPDATE capture_failure_boundaries SET after_event_id=100'), [active,old])
        db.execute("INSERT INTO failures VALUES('unknown')")
        self.assertEqual(affected("UPDATE failures SET reason='corrected'"), [active])
        self.assertEqual(affected('DELETE FROM capture_failure_boundaries'), [active])
        self.assertEqual(affected('INSERT INTO capture_failure_boundaries VALUES(2,200)'), [])


@unittest.skipUnless(fixture.LIBRARY,'accounting library required')
class CheckpointTests(unittest.TestCase):
    def setUp(self):
        self.case=fixture.AccountingTests()
        self.case.setUp()
        self.addCleanup(self.case.tearDown)
        self.assertIsNotNone(self.case.worker.checkpoints.codec)

    def worker(self):
        case=self.case
        return Consumption(case.store,case.recognition,case.formats,fixture.LIBRARY)

    def input(self,quantity,**options):
        self.case.event(quantity,**options)
        return self.case.consume()

    def test_resumed_native_and_temporal_state_matches_full_replay_on_next_photo(self):
        for rate in (.05,None):
            with self.subTest(rate=rate):
                if rate is None:
                    self.case.formats.save(fixture.document(rate=None),self.case.saved['revision'])
                    while self.case.worker.once():pass
                for quantity in (0,1,.99,1.01):
                    self.input(quantity)
                self.input(1.02,rejected=True)
                cut=self.case.worker.cursor
                self.case.event(1.3)
                warm=self.worker()
                with patch.object(warm,'_persist',wraps=warm._persist) as write:
                    self.assertTrue(warm.once())
                    self.assertEqual([call.args[1] for call in write.call_args_list],[cut+1])
                state=warm.status()
                warm._drop()
                reference=self.worker()
                # Saving stays enabled so both methods exercise the identical
                # commit path. Force the reference to reconstruct every state.
                with patch.object(Checkpoints,'restore',return_value=False):
                    while reference.once():pass
                self.assertEqual(reference.status(),state)
                reference._drop()
                self.assertTrue(self.case.worker.once())

    def test_damaged_checksum_and_incompatible_codec_replay_from_ledger(self):
        self.input(0)
        expected=self.input(1)
        for damage in ('checksum','codec','native','incomplete'):
            with self.subTest(damage=damage),self.case.store.connect() as db:
                body=json.loads(db.execute('SELECT body FROM consumption_checkpoints').fetchone()[0])
                if damage=='codec':body['codec']='wrong'
                if damage=='native':body['native']='AAAA'
                if damage=='incomplete':del body['observations']
                raw=json.dumps(body)
                db.execute('UPDATE consumption_checkpoints SET body=?,sha=?',
                           (raw,'broken' if damage=='checksum' else digest(raw.encode())))
            restart=self.worker()
            with patch.object(restart,'_persist',wraps=restart._persist) as write:
                while restart.once():pass
            self.assertEqual([call.args[1] for call in write.call_args_list],[1,2])
            self.assertEqual(restart.status(),expected)
            restart._drop()

    def test_failed_checkpoint_write_rolls_back_decision_and_retries_once(self):
        self.input(0)
        self.case.event(1)
        with self.case.store.connect() as db:
            db.execute("CREATE TRIGGER reject_cp BEFORE UPDATE ON consumption_checkpoints BEGIN SELECT RAISE(ABORT,'fixture failure'); END")
        with self.assertRaises(sqlite3.IntegrityError):
            self.case.worker.once()
        with self.case.store.connect() as db:
            self.assertEqual(db.execute('SELECT max(event_id) FROM consumption_records').fetchone(),(1,))
            self.assertEqual(db.execute('SELECT event_id FROM consumption_checkpoints').fetchone(),(1,))
            db.execute('DROP TRIGGER reject_cp')
        self.assertTrue(self.case.worker.once())
        self.assertEqual(self.case.worker.status()['value'],1)

    def test_anchored_legacy_segment_replays_once_then_adopts_its_checkpoint(self):
        for q in (0,1,2):self.input(q)
        with self.case.store.connect() as db:
            db.execute('DELETE FROM consumption_checkpoints')
        for expected in ([1,2,3],[]):
            restarted=self.worker()
            with patch.object(restarted,'_persist',wraps=restarted._persist) as writes:
                while restarted.once():pass
            self.assertEqual([call.args[1] for call in writes.call_args_list],expected)
            self.assertEqual(restarted.status(),self.case.worker.status())
            restarted._drop()

    @unittest.skipUnless(event_fixture.READING,'reading library required')
    def test_restart_after_partial_observation_preserves_mask_and_full_anchor(self):
        fixture_case=event_fixture.EventConsumptionTests()
        fixture_case.setUp()
        self.addCleanup(fixture_case.tearDown)
        fixture_case.recognize_consume(100.2)
        state=fixture_case.recognize_consume(100.3)
        self.assertTrue(state['observation_support']['partial'])
        fixture_case.event(100.4)
        self.assertTrue(fixture_case.recognition.once())
        warm=Consumption(fixture_case.store,fixture_case.recognition,fixture_case.formats,fixture.LIBRARY)
        with patch.object(warm,'_persist',wraps=warm._persist) as writes:
            self.assertTrue(warm.once())
            self.assertEqual([call.args[1] for call in writes.call_args_list],[3])
        self.assertEqual(warm.status(),fixture_case.consume())
        warm._drop()

    def test_edited_selector_feedback_does_not_reinstate_checkpoint(self):
        for q in (0,1):self.input(q)
        with self.case.store.connect() as db:
            db.execute("UPDATE consumption_records SET result=json_remove(result,'$.observation_accepted') WHERE event_id=2")
        self.assertEqual(self.input(2)['event_id'],3)
        with self.case.store.connect() as db:
            self.assertEqual(db.execute('SELECT event_id,body FROM consumption_checkpoints').fetchone(),(2,None))

    def test_corrected_source_clock_invalidates_running_worker(self):
        from consumption import SegmentChanged
        for q in (0,1):self.input(q)
        with self.case.store.connect() as db:
            db.execute('UPDATE capture_clocks SET monotonic_us=monotonic_us+1')
        self.case.event(2)
        with self.assertRaises(SegmentChanged):self.case.worker.once()
        with self.case.store.connect() as db:
            self.assertIsNone(db.execute('SELECT body FROM consumption_checkpoints').fetchone()[0])
            self.assertEqual(db.execute('SELECT max(event_id) FROM consumption_records').fetchone(),(2,))

    def test_earlier_ledger_edit_invalidates_later_checkpoint(self):
        for q in (0,1,2):self.input(q)
        with self.case.store.connect() as db:
            db.execute("UPDATE consumption_records SET result='{}' WHERE event_id=2")
            self.assertIsNone(db.execute('SELECT body FROM consumption_checkpoints').fetchone()[0])
        worker=self.worker()
        self.assertTrue(worker.once())
        with self.assertRaisesRegex(ValueError,'consumption_saved_result_invalid'):worker.once()
        worker._drop()
