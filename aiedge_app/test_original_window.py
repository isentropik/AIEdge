"""Exercise continued JPEG reads through the scheduler and its durable prefix."""
import threading
import unittest
from unittest.mock import patch

import compact_capture as q
import test_compact_capture as fixture


class OriginalWindowTests(unittest.TestCase):
    def setUp(self):
        fixture.CompactTests.setUp(self)
        self.row = (9, q.digest(self.image), len(self.image), self.image[:1024],
                    'a'*32+'-3e8', q.digest(self.data))
        with self.store.connect() as db:
            db.execute('INSERT INTO original_download VALUES(?,?,?,?,?,?,?)',
                       (self.camera.origin, *self.row))
        self.worker.original_pending = True
        self.tick = 100.
        self.stop = threading.Event()
        clock = patch.object(q.time, 'monotonic', side_effect=lambda:self.tick)
        clock.start()
        self.addCleanup(clock.stop)

    def size(self):
        with self.store.connect() as db:
            return db.execute('SELECT length(body) FROM original_download').fetchone()[0]

    def respond(self, camera, path, **kwargs):
        self.assertEqual(path,'/api/v1/original')
        self.assertEqual(kwargs['headers']['X-AIEdge-Original'],self.row[1])
        self.assertEqual(int(kwargs['headers']['X-AIEdge-Offset']),1024)
        part=self.image[1024:2048]
        return fixture.headers({'X-AIEdge-Original':self.row[1], 'X-AIEdge-Frame-Id':self.row[4],
            'X-AIEdge-Proof':self.row[5], 'X-AIEdge-Sequence':'9', 'X-AIEdge-Size':self.row[2],
            'X-AIEdge-Offset':1024, 'X-AIEdge-SHA256':q.digest(part)}),part

    def test_tight_budget_after_lock_and_db_yields_without_dispatch_or_error(self):
        with patch.object(q,'request') as fetch, patch('lifecycle.lifecycle_event') as journal:
            for budget in (1.9,1.96,2.02,2.08,2.49):
                self.worker.idle(self.stop,self.tick+budget+.25)
            with patch.object(self.stop,'wait',return_value=False):
                self.worker._while_settling(self.stop,self.tick-.18)
            self.assertEqual(self.size(),1024)
            self.assertTrue(self.worker.original_pending)
            self.assertIsNone(self.worker.download_error)
            fetch.assert_not_called()
            journal.assert_not_called()

    def test_full_slot_resumes_exact_offset_even_after_restart(self):
        with self.assertRaises(q.OriginalWindowEnded):
            self.worker.download(self.tick+2.02)
        new=q.CompactCapture(self.store,self.camera,self.rec)
        with patch.object(q,'request',side_effect=self.respond) as fetch:
            self.assertTrue(new.download(self.tick+2.5))
            self.assertEqual(fetch.call_args.kwargs['deadline'],102.5)
        self.assertEqual(self.size(),2048)

    def test_only_short_slots_make_progress_and_reset_on_roomy_window(self):
        with patch.object(q,'request',side_effect=self.respond) as fetch:
            for self.tick in (100.,110.,119.9):
                with self.assertRaises(q.OriginalWindowEnded):
                    self.worker.download(self.tick+2.)
            self.tick=120.
            with self.assertRaises(q.OriginalWindowEnded):
                self.worker.download(self.tick+1.89)
            self.assertTrue(self.worker.download(self.tick+2.))
            self.assertEqual(fetch.call_count,1)
            self.assertEqual(fetch.call_args.kwargs['deadline'],122.)
        self.assertEqual(self.size(),2048)
        with patch.object(q,'request',side_effect=TimeoutError()) as fetch:
            with self.assertRaises(TimeoutError) as caught:
                self.worker.download(self.tick+3)
            self.assertNotIsInstance(caught.exception,q.OriginalWindowEnded)
            with self.assertRaises(q.OriginalWindowEnded):
                self.worker.download(self.tick+2.)
            self.assertEqual(fetch.call_count,1)

    def test_network_failure_is_reported_until_verified_progress(self):
        with patch.object(q,'request',side_effect=TimeoutError()),patch('lifecycle.lifecycle_event') as journal:
            self.worker.idle(self.stop,self.tick+3)
            self.assertEqual(self.worker.download_error,'TimeoutError')
            self.worker.idle(self.stop,self.tick+2.3)
            self.assertEqual(self.worker.download_error,'TimeoutError')
            self.assertEqual(self.size(),1024)
            journal.assert_called_once()
        with patch.object(q,'request',side_effect=self.respond):
            self.assertTrue(self.worker._advance_original(self.tick+3))
            self.assertIsNone(self.worker.download_error)

    def test_wrong_digest_still_rejected(self):
        def bad(*args,**kw):
            headers,part=self.respond(*args,**kw)
            return headers,b'X'*len(part)
        with patch.object(q,'request',side_effect=bad):
            with self.assertRaisesRegex(ValueError,'original_chunk_integrity'):
                self.worker.download(self.tick+3)
        self.assertEqual(self.size(),1024)

    def test_two_later_anchors_allow_drain_until_empty_without_extending_slot(self):
        self.worker.retained_frames.extend([self.row[4], 'a'*32+'-3e9'])
        with patch.object(q,'request',side_effect=self.respond) as fetch:
            with self.assertRaises(q.OriginalWindowEnded):
                self.worker.download(102.02)
            # Now this queue head has two newer retained originals behind it.
            self.worker.retained_frames.append('a'*32+'-3ea')
            with self.assertRaises(q.OriginalWindowEnded):
                self.worker.download(101.8)
            self.assertTrue(self.worker.download(102.02))
            self.assertTrue(self.worker.draining_backlog)
            self.assertEqual(fetch.call_count,1)
            self.assertEqual(fetch.call_args.kwargs['deadline'],102.02)
        with self.store.connect() as db:
            db.execute('DELETE FROM original_download')
        with patch.object(q,'request',return_value=(None,None)):
            self.assertFalse(self.worker._advance_original(103))
        self.assertFalse(self.worker.draining_backlog)
        self.assertFalse(self.worker.retained_frames)
        self.assertIsNone(self.worker.short_jpeg_since)

    def test_only_committed_anchors_count_toward_backlog(self):
        self.worker.original_pending=False
        fixture.CompactTests.collect(self,'1')
        self.assertEqual(list(self.worker.retained_frames),[self.row[4]])
