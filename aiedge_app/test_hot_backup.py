import json
from pathlib import Path
import shutil
import tarfile
import tempfile
import threading
import unittest

import hot_backup as hot
from capture import Store, now
from hashlib import sha256


class HotBackupTests(unittest.TestCase):
    def setUp(self):
        self.scratch = tempfile.TemporaryDirectory()
        self.addCleanup(self.scratch.cleanup)
        self.root = Path(self.scratch.name)/'source'
        self.root.mkdir()
        self.options = b'{"capture_enabled":true}'
        (self.root/'options.json').write_bytes(self.options)
        self.store = Store(self.root)
        self.photo(1)
        self.store.fail('camera_timeout')
        state = hot.startup(self.root)
        self.store = Store(state)

    def photo(self, n):
        blob=b'\xff\xd8'+bytes([n])+b'\xff\xd9'
        self.assertTrue(self.store.add('test',blob,{'X-AIEdge-Frame-Id':str(n),'X-AIEdge-Captured-At':now(),
                                                  'X-AIEdge-SHA256':sha256(blob).hexdigest()}))

    def extracted(self):
        dest=self.root.parent/'restore'
        shutil.copytree(self.root,dest,ignore=shutil.ignore_patterns(hot.WORK))
        return dest

    def test_live_writes_and_isolated_restore(self):
        hot.prepare(self.root, lambda:self.photo(2))
        self.assertEqual(self.store.publication_frame()[0],2)
        restore=self.extracted()
        restored=Store(hot.startup(restore))
        self.assertEqual(restored.publication_frame()[0],1)
        with restored.connect() as db:
            self.assertEqual(db.execute('SELECT after_event_id,error,outcome FROM capture_failure_boundaries').fetchall(),
                             [(1,'camera_timeout','unknown')])
        self.assertEqual((restore/'options.json').read_bytes(),self.options)
        self.assertEqual(Store(hot.startup(self.root)).publication_frame()[0],2)
        self.store=restored
        self.photo(3)
        self.assertEqual(Store(hot.startup(restore)).publication_frame()[0],2)

    def test_corruption_refuses_to_start_and_preserves_raw_fallback(self):
        hot.prepare(self.root)
        restore=self.extracted()
        photo,=(restore/hot.SEALED/'state/images').glob('*.jpg'); photo.unlink()
        with self.assertRaisesRegex(ValueError,'file list'):
            hot.startup(restore)
        self.assertTrue((restore/hot.STATE/'captures.sqlite3').is_file())
        self.assertTrue((restore/hot.SEALED/'manifest.json').is_file())

    def test_supervisor_tar_contains_independent_photo_members(self):
        hot.prepare(self.root)
        live, = (self.root/hot.STATE/'images').glob('*.jpg')
        sealed = self.root/hot.SEALED/'state/images'/live.name
        self.assertFalse(live.samefile(sealed))
        archive = self.root.parent/'backup.tar'
        with tarfile.open(archive, 'w|') as writer:
            writer.add(sealed, 'sealed.jpg')
            writer.add(live, 'live.jpg')
        with tarfile.open(archive, 'r|') as reader:
            photos = []
            for member in reader:
                self.assertTrue(member.isfile())
                photos.append(reader.extractfile(member).read())
            self.assertEqual(photos, [live.read_bytes(), live.read_bytes()])

    def test_raw_stopped_backup_and_partial_migration(self):
        (self.root/'extra-setting.json').write_text('{}')
        hot.startup(self.root)
        self.assertEqual((self.root/hot.STATE/'extra-setting.json').read_text(),'{}')
        self.assertEqual(Store(hot.startup(self.extracted())).publication_frame()[0],1)

    def test_retry_after_rename_before_restored_state_installed(self):
        gen=hot.prepare(self.root)
        restore=self.extracted()
        work=restore/hot.WORK; work.mkdir()
        (restore/hot.STATE).rename(work/('before-'+gen))
        self.assertEqual(Store(hot.startup(restore)).publication_frame()[0],1)
        self.assertFalse((work/('before-'+gen)).exists())

    def test_one_shot_restore_after_install_before_cleanup(self):
        gen=hot.prepare(self.root)
        restore=self.extracted()
        manifest=json.loads((restore/hot.SEALED/'manifest.json').read_text())
        self.assertEqual(manifest['generation'],gen)
        old=restore/hot.WORK/('before-'+gen); old.parent.mkdir()
        (restore/hot.STATE).rename(old)
        (restore/hot.SEALED/'state').rename(restore/hot.STATE)
        (restore/hot.STATE/hot.GEN).write_text(gen)
        self.assertEqual(Store(hot.startup(restore)).publication_frame()[0],1)

    def test_short_disk_fails_hook_and_capture_can_continue(self):
        from unittest.mock import patch
        hot.prepare(self.root)
        with patch('hot_backup.free_for',side_effect=OSError('insufficient space')):
            with self.assertRaisesRegex(OSError,'insufficient'):
                hot.prepare(self.root)
        self.assertFalse((self.root/hot.SEALED).exists())
        self.photo(2)

    def test_capture_commits_while_backup_is_waiting(self):
        from concurrent.futures import ThreadPoolExecutor
        from unittest.mock import patch
        import time

        paused = threading.Event()
        sleep = time.sleep
        def pause(seconds):
            paused.set()
            sleep(seconds)

        with ThreadPoolExecutor(max_workers=1) as worker, hot.activity_map(self.root/hot.WORK) as active:
            with patch('hot_backup.time.sleep', side_effect=pause):
                active[0] = 1
                future = worker.submit(hot.prepare, self.root)
                try:
                    self.assertTrue(paused.wait(5))
                    self.photo(2)
                    self.assertFalse(future.done())
                finally:
                    active[0] = 0
                future.result(timeout=10)
        self.assertEqual(Store(hot.startup(self.extracted())).publication_frame()[0], 2)

    def test_capture_exception_releases_snapshot_and_startup_clears_stale_flag(self):
        from capture import Collector
        collector = Collector(self.store, None, 10)
        collector.backup_work = self.root/hot.WORK
        with hot.activity_map(collector.backup_work) as observer:
            def fail():
                self.assertEqual(observer[0], 1)
                raise RuntimeError('test capture interruption')
            collector.once = fail
            with self.assertRaisesRegex(RuntimeError, 'test capture interruption'):
                collector.run()
            self.assertEqual(observer[0], 0)
            observer[0] = 1
            hot.startup(self.root)
            self.assertEqual(observer[0], 0)

    def test_build_hashes_once_and_restore_rechecks_the_recorded_hash(self):
        from collections import Counter
        from unittest.mock import patch
        digested = Counter()
        digest = hot.SnapshotIO.digest
        def count(io, path):
            digested[path] += 1
            return digest(io, path)
        (self.root/hot.STATE/'setting.json').write_bytes(b'{"setting":1}')
        with patch.object(hot.SnapshotIO, 'digest', count):
            hot.prepare(self.root)
        manifest = json.loads((self.root/hot.SEALED/'manifest.json').read_bytes())
        self.assertEqual(len(digested), len(manifest['files']))
        self.assertEqual(set(digested.values()), {1})
        restore = self.extracted()
        (restore/hot.SEALED/'state/setting.json').write_bytes(b'{"setting":2}')
        with self.assertRaisesRegex(ValueError, 'hash mismatch'):
            hot.startup(restore)

    def test_retained_hash_shared_by_compact_and_full_event_requires_photo(self):
        self.photo(2)
        with self.store.connect() as db:
            sha = db.execute('SELECT sha256 FROM frames WHERE frame_id=?',('1',)).fetchone()[0]
            db.execute('UPDATE frames SET sha256=? WHERE frame_id=?',(sha,'2'))
            db.execute('CREATE TABLE compact_exposures(event_id INTEGER PRIMARY KEY)')
            db.execute('INSERT INTO compact_exposures VALUES(1)')
        (self.store.root/'images'/(sha+'.jpg')).unlink()
        with self.assertRaisesRegex(ValueError, 'ledger photo missing'):
            hot.prepare(self.root)
        with self.store.connect() as db:
            db.execute('INSERT INTO compact_exposures VALUES(2)')
        hot.prepare(self.root)

    def test_camera_wait_distinguishes_concurrent_original_and_restores_storage_priority(self):
        from types import SimpleNamespace
        from unittest.mock import patch
        import time
        from compact_capture import CompactCapture

        worker = CompactCapture(self.store, SimpleNamespace(origin='replay',require_capture=lambda: None), None)
        active = bytearray([1, 0])
        worker.backup_activity = active
        for pending in (False, True):
            worker.original_pending = pending
            def fail_request(*args, **kwargs):
                self.assertEqual(active[0], hot.CAMERA_ONLY)
                raise ValueError('test interrupted transfer')
            with patch('compact_capture.request', side_effect=fail_request), patch.object(worker, '_while_settling'):
                with self.assertRaisesRegex(ValueError, 'interrupted transfer'):
                    worker.collect(time.monotonic())
            self.assertEqual(active[0], 1)

    def test_snapshot_only_sleeps_when_storage_is_claimed(self):
        from unittest.mock import patch
        active = bytearray(2)
        io = hot.SnapshotIO(active)
        for state in (0, hot.CAMERA_ONLY):
            active[0] = state
            with patch('hot_backup.time.sleep') as sleep:
                io.idle()
                sleep.assert_not_called()
        for state in ((hot.CAPTURE_STORAGE, 0), (hot.CAMERA_ONLY, 1), (0, 1)):
            active[:] = bytes(state)
            def release(_):
                active[:] = bytes(2)
            with patch('hot_backup.time.sleep', side_effect=release) as sleep:
                io.idle()
                sleep.assert_called_once_with(.025)

    def test_existing_one_byte_file_retains_capture_priority(self):
        path = self.root / hot.WORK / 'capture-active'
        path.write_bytes(bytes([hot.CAPTURE_STORAGE]))
        with hot.activity_map(path.parent) as flag:
            self.assertEqual(flag[:], bytes([hot.CAPTURE_STORAGE, 0]))
            flag[1] = 1
        hot.startup(self.root)
        self.assertEqual(path.read_bytes(), bytes(2))

    def test_original_releases_disk_during_network_and_after_error(self):
        import time
        from types import SimpleNamespace
        from unittest.mock import patch
        from compact_capture import CompactCapture
        worker = CompactCapture(self.store, SimpleNamespace(origin='replay'), None)
        active = bytearray([hot.CAPTURE_STORAGE, 0])
        worker.backup_activity = active
        def transfer(*args, **kwargs):
            self.assertEqual(active, bytearray([hot.CAPTURE_STORAGE, 0]))
            raise TimeoutError('fixture')
        def download(deadline):
            self.assertEqual(active[1], 1)
            try:
                worker._original_request('original', deadline)
            finally:
                self.assertEqual(active[1], 1)
        with patch('compact_capture.request', side_effect=transfer), patch.object(worker, 'download', download):
            with self.assertRaises(TimeoutError):
                worker._advance_original(time.monotonic() + 5)
        self.assertEqual(active, bytearray([hot.CAPTURE_STORAGE, 0]))

    def test_backup_waits_for_photo_outcome_without_making_a_gap(self):
        attempt = 'f'*32
        with self.store.connect() as db:
            db.execute('INSERT INTO continuous_capture_attempts VALUES(?,?,?,?)',(attempt,1,1,now()))
        def finish():
            self.photo(2)
            with self.store.connect() as db:
                db.execute('INSERT INTO continuous_capture_outcomes VALUES(?,?,?,?,?)',(attempt,'committed',2,None,now()))
        from unittest.mock import patch
        with patch('hot_backup.time.sleep', side_effect=lambda _:finish()) as delay:
            hot.prepare(self.root)
        delay.assert_called_once()
        restored = Store(hot.startup(self.extracted()))
        self.assertEqual(restored.publication_frame()[0],2)
