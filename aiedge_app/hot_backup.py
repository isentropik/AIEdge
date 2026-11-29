"""Supervisor backup hooks. Keep the normal data tree as the stopped-app fallback."""
from contextlib import ExitStack, closing, contextmanager
from hashlib import file_digest, sha256
import json
import mmap
import os
from pathlib import Path
import re
import shutil
import sqlite3
import sys
import time
import uuid

from durable_file import sync_directory

WORK = '.aiedge-backup-work'
SEALED = 'aiedge-rollback-v1'
STATE = 'aiedge-state'
GEN = '.restored-generation'
RESERVE = 512 * 1024**2 + 4 * 1024**2
IMMUTABLE = {'images', 'original-recovery', 'references', 'recovery'}
CHUNK = 1024**2
BYTES_PER_SECOND = 64 * 1024**2
ORIGINAL_BYTES_PER_SECOND = 16 * 1024**2
DIRTY_LIMIT = 16 * 1024**2
# The collector publishes one of these phases through the shared byte.
CAPTURE_STORAGE, CAMERA_ONLY, CAMERA_AND_ORIGINAL = 1, 2, 3


@contextmanager
def activity_map(work):
    # The collector is the sole writer. The hook reads one shared byte without
    # acquiring a lock or adding any disk operations to the capture cycle.
    path = work / 'capture-active'
    with path.open('a+b') as handle:
        if handle.tell() == 0:
            handle.write(b'\0')
            handle.flush()
        with mmap.mmap(handle.fileno(), 1) as flag:
            yield flag


class SnapshotIO:
    def __init__(self, flag):
        self.flag = flag
        self.bytes = 0
        self.last = time.monotonic()
        self.wait_seconds = 0.0
        self.pace_seconds = 0.0

    def idle(self):
        if self.flag[0] == CAPTURE_STORAGE:
            start = time.monotonic()
            while self.flag[0] == CAPTURE_STORAGE:
                if time.monotonic()-start > 120:
                    raise TimeoutError('capture did not release the backup window')
                time.sleep(.025)
            self.wait_seconds += time.monotonic()-start

    def account(self, size):
        self.bytes += size
        if self.bytes >= 1024**2:
            rate = ORIGINAL_BYTES_PER_SECOND if self.flag[0] == CAMERA_AND_ORIGINAL else BYTES_PER_SECOND
            period = self.bytes / rate
            now = time.monotonic()
            # Count time already spent waiting for the destination to flush.
            # Cap earned bandwidth at one dirty batch. An overlapping original
            # download retains the smaller one-chunk allowance.
            credit = period if rate == ORIGINAL_BYTES_PER_SECOND else DIRTY_LIMIT/rate
            self.last = max(now - credit, self.last) + period
            delay = self.last - now
            if delay > 0:
                before = time.monotonic()
                time.sleep(delay)
                self.pace_seconds += time.monotonic() - before
            self.bytes = 0
        self.idle()

    def copy(self, source, target):
        self.idle()
        with source.open('rb') as src, target.open('wb') as dst:
            while chunk := src.read(CHUNK):
                self.account(len(chunk))
                dst.write(chunk)

    def digest(self, path):
        # A large sequential read should yield while the collector recognizes
        # and commits a photo. Small files can use the normal one-pass digest.
        self.idle()
        if path.stat().st_size < 8*1024**2:
            return checksum(path)
        digest = sha256()
        with path.open('rb') as src:
            if hasattr(os, 'posix_fadvise'):
                os.posix_fadvise(src.fileno(), 0, 0, os.POSIX_FADV_SEQUENTIAL)
                os.posix_fadvise(src.fileno(), 0, 0, os.POSIX_FADV_NOREUSE)
            while chunk := src.read(1024**2):
                self.idle()
                digest.update(chunk)
        return digest.hexdigest()


def checksum(path):
    with path.open('rb') as f:
        return file_digest(f, 'sha256').hexdigest()


@contextmanager
def serialized(root):
    work = root / WORK
    work.mkdir(mode=0o700, exist_ok=True)
    with (work / 'lock').open('ab') as f:
        if os.name == 'posix':
            import fcntl
            fcntl.flock(f, fcntl.LOCK_EX)
        yield work


def durable_text(path, value):
    temp = path.with_suffix('.tmp')
    with temp.open('w', encoding='utf8') as f:
        f.write(value)
        f.flush()
        os.fsync(f.fileno())
    os.replace(temp, path)
    sync_directory(path.parent)


def identity(path):
    s = path.stat(follow_symlinks=False)
    return s.st_ino, s.st_size, s.st_mtime_ns


def inventory(root, *, databases_only=False):
    directories, mutable, originals, databases = {}, {}, [], []
    pending = [root]
    while pending:
        directory = pending.pop()
        if directory.is_symlink():
            raise ValueError('symlink in app state')
        directories[directory] = identity(directory)
        with os.scandir(directory) as entries:
            for entry in entries:
                name = entry.name
                if entry.is_symlink():
                    raise ValueError('symlink in app state')
                p = directory / name
                if entry.is_dir(follow_symlinks=False):
                    if not (databases_only and directory == root and name in IMMUTABLE):
                        pending.append(p)
                    continue
                if name == GEN or name.endswith(('.tmp', '-wal', '-journal', '-shm')):
                    continue
                if not entry.is_file(follow_symlinks=False):
                    raise ValueError('unexpected special file in app state')
                rel = p.relative_to(root)
                if rel.parts[0] in IMMUTABLE:
                    originals.append(rel)
                elif name.endswith('.sqlite3'):
                    databases.append(rel)
                else:
                    with p.open('rb') as f:
                        is_db = f.read(16) == b'SQLite format 3\x00'
                    if is_db:
                        databases.append(rel)
                    else:
                        mutable[rel] = identity(p)
    return directories, mutable, originals, sorted(databases)


def free_for(path, size):
    if shutil.disk_usage(path).free < size + RESERVE:
        raise OSError('insufficient space for backup and capture reserve')


def pin_original(src, dst, io):
    try:
        os.link(src, dst)
    except FileNotFoundError:
        raise
    except OSError:
        free_for(dst.parent, src.stat().st_size)
        io.copy(src, dst)


class Changed(Exception):
    pass


def settled_capture(db):
    latest = db.execute('SELECT attempt_id FROM continuous_capture_attempts ORDER BY rowid DESC LIMIT 1').fetchone()
    return not latest or db.execute('SELECT 1 FROM continuous_capture_outcomes WHERE attempt_id=?',latest).fetchone() is not None


def wait_for_outcome(db):
    # The durable outcome stays visible during the next readiness request even
    # when there was no scheduling break between consecutive capture cycles.
    deadline = time.monotonic() + 45
    while not settled_capture(db):
        if time.monotonic() >= deadline:
            raise TimeoutError('no settled capture boundary for backup')
        time.sleep(.025)


def snapshot(source, dest, io, on_cut=None):
    db_names = inventory(source, databases_only=True)[3]
    io.idle()
    with ExitStack() as readers:
        views = {}
        for rel in db_names:
            db = readers.enter_context(closing(sqlite3.connect((source/rel).as_uri()+'?mode=rw', uri=True, timeout=.1)))
            if db.execute('PRAGMA journal_mode=WAL').fetchone() != ('wal',):
                raise ValueError('unable to pin database without blocking capture')
            # Keep WAL and SHM handles open during the file inventory.
            db.execute('SELECT count(*) FROM sqlite_schema').fetchone()
            views[rel] = db
        capture = views[Path('captures.sqlite3')]
        wait_for_outcome(capture)
        dirs, mutable, originals, found = inventory(source)
        if found != db_names:
            raise Changed()
        free_for(dest, sum((source/p).stat().st_size for p in db_names))
        for d in dirs:
            (dest / d.relative_to(source)).mkdir(parents=True, exist_ok=True)
        for rel in originals:
            pin_original(source/rel, dest/rel, io)
        for rel in mutable:
            io.copy(source/rel, dest/rel)
        wait_for_outcome(capture)
        with ExitStack() as writers:
            for rel in db_names:
                db = writers.enter_context(closing(sqlite3.connect((source/rel).as_uri()+'?mode=rw', uri=True, timeout=0)))
                db.execute('BEGIN IMMEDIATE')
            for db in views.values():
                db.execute('BEGIN')
                db.execute('SELECT count(*) FROM sqlite_schema').fetchone()
            if not settled_capture(capture):
                raise Changed()
        # The WAL views already hold the cut. Files changed at or after it can
        # cause a conservative retry without holding a capture database writer.
        if any(identity(d) != old for d, old in dirs.items()) or any(identity(source/p) != old for p, old in mutable.items()):
            raise Changed()
        if on_cut:
            on_cut()
        for rel, db in views.items():
            path = dest / rel
            page_size = db.execute('PRAGMA page_size').fetchone()[0]
            pages = max(1, CHUNK//page_size)
            with closing(sqlite3.connect(path)) as out, path.open('r+b') as staged:
                dirty = 0
                previous_remaining = None
                def copied(status, remaining, total):
                    nonlocal dirty, previous_remaining
                    if status in (sqlite3.SQLITE_OK, sqlite3.SQLITE_DONE):
                        prior = total if previous_remaining is None else previous_remaining
                        copied_bytes = (prior-remaining)*page_size
                        previous_remaining = remaining
                        dirty += copied_bytes
                        io.account(copied_bytes)
                        if dirty >= DIRTY_LIMIT:
                            free_for(dest, 0)
                            os.fsync(staged.fileno())
                            dirty = 0
                db.backup(out, pages=pages, progress=copied)
                out.execute('PRAGMA journal_mode=DELETE')
    # A shared inode becomes a tar hard link. Supervisor reads encrypted members
    # as a forward-only stream and cannot seek back to extract that link.
    # Retain the pins until the database cut is durable, then detach them with
    # the database locks released so capture can continue throughout the copy.
    scratch = dest.parent / 'detached-original'
    for rel in originals:
        pinned = dest / rel
        info = pinned.stat()
        if info.st_nlink > 1:
            free_for(dest, info.st_size)
            io.copy(pinned, scratch)
            os.replace(scratch, pinned)
    return db_names


def check(data, manifest, io=None):
    paths = set()
    for path in data.rglob('*'):
        if path.is_file() and path.name != GEN:
            paths.add(path.relative_to(data).as_posix())
    building = 'files' not in manifest and io is not None
    if not building and paths != set(manifest['files']):
        raise ValueError('rollback file list mismatch')
    hashes = {}
    for name in paths:
        path = data / name
        if path.is_symlink():
            raise ValueError('rollback hash mismatch: '+name)
        actual = io.digest(path) if io else checksum(path)
        if building:
            hashes[name] = actual
        elif actual != manifest['files'][name]:
            raise ValueError('rollback hash mismatch: '+name)
        if path.parent.name in {'images','references','original-recovery'} and path.suffix in {'.image','.jpg'} and path.stem != actual:
            raise ValueError('content-addressed file mismatch')
    for name in manifest['databases']:
        if name not in paths:
            raise ValueError('missing rollback database')
        with closing(sqlite3.connect((data/name).as_uri()+'?mode=ro&immutable=1', uri=True)) as db:
            # Keep index pages for the integrity and reference checks. The
            # private read-only connection releases this cache after each DB.
            db.execute('PRAGMA cache_size=-65536')
            db.execute('PRAGMA mmap_size=2147418112')
            if io is not None:
                db.set_progress_handler(io.idle, 16384)
            if db.execute('PRAGMA integrity_check').fetchall() != [('ok',)] or db.execute('PRAGMA foreign_key_check').fetchone():
                raise ValueError('rollback database invalid: '+name)
            if name != 'captures.sqlite3':
                continue
            tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            compact = 'AND NOT EXISTS (SELECT 1 FROM compact_exposures c WHERE c.event_id=e.event_id)' if 'compact_exposures' in tables else ''
            # Merge the two SHA indexes, then visit frame metadata only for
            # surviving hashes. A shared hash still requires a JPEG if even one
            # of its events is a full-frame capture.
            photos = db.execute('WITH retained(sha) AS (SELECT sha256 FROM frames EXCEPT '
                                'SELECT sha256 FROM retired_images WHERE sha256 IS NOT NULL ORDER BY 1) '
                                'SELECT sha FROM retained WHERE EXISTS (SELECT 1 FROM frames f '
                                'CROSS JOIN capture_events e USING(camera,frame_id) WHERE f.sha256 IS retained.sha '+compact+')')
            if any(f'images/{sha}.jpg' not in paths for sha, in photos):
                raise ValueError('ledger photo missing')
            if 'original_receipts' in tables:
                for sha, event in db.execute('SELECT DISTINCT sha,event_id FROM original_receipts r WHERE NOT EXISTS '
                                             '(SELECT 1 FROM retired_images i WHERE i.sha256=r.sha)'):
                    folder = 'original-recovery' if event is None else 'images'
                    if f'{folder}/{sha}.jpg' not in paths:
                        raise ValueError('receipted original missing')
    config = data / 'calibration.json'
    if config.is_file():
        ref = json.loads(config.read_bytes()).get('reference_sha256')
        if ref and f'references/{ref}.image' not in paths:
            raise ValueError('calibration reference missing')
    if building:
        manifest['files'] = hashes


def prepare(root, on_cut=None):
    with serialized(root) as work, activity_map(work) as flag:
        io = SnapshotIO(flag)
        source = root / STATE
        if not (source/'captures.sqlite3').is_file():
            raise ValueError('capture store unavailable for hot backup')
        # A failed hook must never leave an old sealed generation available.
        cleanup(root, work)
        temp = work/'building'
        try:
            began = time.monotonic()
            deadline = began+45
            while True:
                if temp.exists():
                    shutil.rmtree(temp)
                data = temp/'state'
                data.mkdir(parents=True)
                try:
                    dbs = snapshot(source, data, io, on_cut)
                    break
                except (Changed, FileNotFoundError, sqlite3.OperationalError) as exc:
                    if isinstance(exc, sqlite3.OperationalError) and exc.sqlite_errorcode not in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
                        raise
                    if time.monotonic() >= deadline:
                        raise
                    time.sleep(.25)
            generation = uuid.uuid4().hex
            manifest = dict(version=1, generation=generation, databases=[p.as_posix() for p in dbs])
            copied = time.monotonic()
            check(data, manifest, io)
            durable_text(temp/'manifest.json', json.dumps(manifest, separators=(',',':')))
            durable_text(work/'owner', generation)
            os.replace(temp, root/SEALED)
            sync_directory(root)
            print(json.dumps(dict(event='hot_backup_prepared',capture_yield_seconds=round(io.wait_seconds,3),
                                  write_pacing_seconds=round(io.pace_seconds,3),snapshot_seconds=round(copied-began,3),
                                  verify_and_seal_seconds=round(time.monotonic()-copied,3))), flush=True)
            return generation
        finally:
            if temp.exists():
                shutil.rmtree(temp)


def cleanup(root, work):
    sealed = root / SEALED
    if sealed.exists():
        if not (work/'owner').is_file() or (work/'owner').read_text() != json.loads((sealed/'manifest.json').read_bytes())['generation']:
            raise ValueError('unapplied restore cannot be discarded')
        # Removing the sealed marker first also makes cleanup restartable.
        discard = work/'discard'
        if discard.exists():
            shutil.rmtree(discard)
        os.replace(sealed, discard)
        sync_directory(root)
        shutil.rmtree(discard)
    (work/'owner').unlink(missing_ok=True)


def startup(root):
    root.mkdir(exist_ok=True, parents=True)
    with serialized(root) as work:
        with activity_map(work) as flag:
            flag[0] = 0  # A previous process may have stopped inside a capture.
        state, sealed = root/STATE, root/SEALED
        if sealed.exists():
            manifest = json.loads((sealed/'manifest.json').read_bytes())
            gen = manifest['generation']
            if manifest.get('version') != 1 or not isinstance(gen,str) or not re.fullmatch('[0-9a-f]{32}',gen):
                raise ValueError('invalid rollback manifest')
            owner = work/'owner'
            if not owner.exists() or owner.read_text() != gen:
                if not (state/GEN).is_file() or (state/GEN).read_text() != gen:
                    staged = sealed/'state'
                    check(staged, manifest)
                    durable_text(staged/GEN, gen)
                    if state.exists():
                        os.replace(state, work/('before-'+gen))
                        sync_directory(root)
                    os.replace(staged, state)
                    sync_directory(root)
                durable_text(owner, gen)
            cleanup(root, work)
            old = work/('before-'+gen)
            if old.exists():
                shutil.rmtree(old)
        state.mkdir(exist_ok=True)
        # First run after a dev158 update or a restore of its native layout.
        for item in root.iterdir():
            if item.name in {STATE, WORK, SEALED, 'options.json','lost+found'}:
                continue
            if (state/item.name).exists():
                raise ValueError('legacy data collision: '+item.name)
            os.replace(item, state/item.name)
        sync_directory(state)
        sync_directory(root)
        return state


if __name__ == '__main__':
    root = Path('/data')
    if sys.argv[1:] == ['prepare']:
        print('Sealed AIEdge rollback', prepare(root), flush=True)
    elif sys.argv[1:] == ['finish']:
        with serialized(root) as work:
            cleanup(root, work)
    else:
        raise SystemExit(2)
