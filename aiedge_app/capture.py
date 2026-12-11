"""Remote camera transport and capture provenance. Never infers training labels."""
import base64,hashlib,json,os,re,shutil,sqlite3,threading,time,urllib.request,urllib.parse,urllib.error,uuid,socket,ssl,math
from datetime import datetime,timezone
from contextlib import contextmanager
from pathlib import Path
import capture_clock
from performance import Timings
from camera_transport import DeadlineHTTPHandler,DeadlineHTTPSHandler
from durable_file import sync_directory
MAX_IMAGE=4*1024*1024
CAPTURE_IO_DEADLINE=20
# Allow the failed passive check to be recorded before the next scheduled cycle.
READINESS_COMMIT_RESERVE_SECONDS = 0.25
# A delayed JPEG may still be advancing when the header/request budget expires.
# Count substantial byte progress and bound the entire operation, including headers.
BODY_PROGRESS_BYTES=512
BODY_PROGRESS_SECONDS=10
MIN_FREE_BYTES=512*1024*1024

def now():return datetime.now(timezone.utc).isoformat()

def io_deadline(limit,deadline=None):
    current=time.monotonic()
    if deadline is None:return current+limit
    if type(deadline) not in (int,float) or not math.isfinite(deadline):raise ValueError('camera_deadline_invalid')
    if deadline<=current:raise ValueError('capture_deadline_exceeded')
    return min(current+limit,deadline)

def verified_image(path,digest):
    with path.open('rb') as stream:blob=stream.read(MAX_IMAGE+1)
    if len(blob)>MAX_IMAGE or hashlib.sha256(blob).hexdigest()!=digest:
        raise ValueError('stored_image_corrupt')
    return blob

def camera_header(headers,name):
    """A capture field has one meaning; repeated values are never silently chosen."""
    entries=headers.get_all(name) if hasattr(headers,'get_all') else ([headers[name]] if name in headers else [])
    if entries and len(entries)!=1:raise ValueError('duplicate_camera_header')
    value=entries[0] if entries else ''
    if not isinstance(value,str):raise ValueError('invalid_camera_header')
    return value

def validate(blob,headers):
    if not 4<=len(blob)<=MAX_IMAGE or not blob.startswith(b'\xff\xd8') or not blob.endswith(b'\xff\xd9'):raise ValueError('invalid_jpeg_envelope')
    frame=camera_header(headers,'X-AIEdge-Frame-Id')
    if not re.fullmatch(r'[A-Za-z0-9_.-]{1,128}',frame):raise ValueError('invalid_frame_id')
    raw_stamp=camera_header(headers,'X-AIEdge-Captured-At')
    if len(raw_stamp)>64:raise ValueError('invalid_capture_time')
    stamp=datetime.fromisoformat(raw_stamp.replace('Z','+00:00'))
    if stamp.tzinfo is None or stamp.year<2020 or stamp.timestamp()>time.time()+60:raise ValueError('invalid_capture_time')
    digest=hashlib.sha256(blob).hexdigest()
    if camera_header(headers,'X-AIEdge-SHA256')!=digest:raise ValueError('image_hash_mismatch')
    return frame,stamp.astimezone(timezone.utc).isoformat(),digest

class PhotoCoverage:
    """Completed UTC intervals with an evidenced exposure during this collector run."""
    def __init__(self, camera, interval, started):
        self.camera = camera
        self.interval = interval
        self.first = math.ceil(started / interval)
        # A bit per occupied interval also handles late and duplicate receipts.
        self.blocks = {}
        self.lock = threading.Lock()

    def observe(self, camera, stamp):
        if camera != self.camera:
            return
        slot = math.floor(datetime.fromisoformat(stamp).timestamp() / self.interval) - self.first
        if slot >= 0:
            block, bit = divmod(slot, 1024)
            with self.lock:
                self.blocks[block] = self.blocks.get(block, 0) | (1 << bit)

    def missing(self, until):
        total = max(0, math.floor(until / self.interval) - self.first)
        full, remainder = divmod(total, 1024)
        with self.lock:
            occupied = sum(bits.bit_count() for block,bits in self.blocks.items() if block < full)
            occupied += (self.blocks.get(full, 0) & ((1 << remainder) - 1)).bit_count()
        return total - occupied


class Store:
    def __init__(self,directory):
        self.photo_coverage = None
        self.root=Path(directory);(self.root/'images').mkdir(parents=True,exist_ok=True);self.lock=threading.Lock()
        self.performance=Timings()
        sync_directory(self.root)
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            db.execute('CREATE TABLE IF NOT EXISTS frames(camera TEXT,frame_id TEXT,captured_at TEXT,received_at TEXT,sha256 TEXT,bytes INTEGER,training_allowed INTEGER NOT NULL DEFAULT 0,PRIMARY KEY(camera,frame_id))')
            db.execute('CREATE TABLE IF NOT EXISTS failures(received_at TEXT,error TEXT)')
            import capture_recovery
            capture_recovery.initialize(db)
            self.admission=capture_recovery.AdmissionHistory()
            # Check the existing schema before committing any initialization writes.
            db.execute('SELECT camera,frame_id,captured_at,received_at,sha256,bytes,training_allowed FROM frames LIMIT 0')
            db.execute('SELECT received_at,error FROM failures LIMIT 0')
            if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='inference'").fetchone():
                db.execute('SELECT sha256,pipeline,processed_at,result FROM inference LIMIT 0')
            db.execute('CREATE TABLE IF NOT EXISTS capture_events(event_id INTEGER PRIMARY KEY AUTOINCREMENT,camera TEXT NOT NULL,frame_id TEXT NOT NULL,UNIQUE(camera,frame_id),FOREIGN KEY(camera,frame_id) REFERENCES frames(camera,frame_id))')
            db.execute('CREATE TABLE IF NOT EXISTS capture_clocks(camera TEXT NOT NULL,frame_id TEXT NOT NULL,clock_id TEXT NOT NULL,monotonic_us INTEGER NOT NULL CHECK(monotonic_us>=0),PRIMARY KEY(camera,frame_id),FOREIGN KEY(camera,frame_id) REFERENCES frames(camera,frame_id))')
            db.execute('SELECT camera,frame_id,clock_id,monotonic_us FROM capture_clocks LIMIT 0')
            db.execute('CREATE INDEX IF NOT EXISTS capture_events_camera ON capture_events(camera,event_id)')
            db.execute('CREATE INDEX IF NOT EXISTS frames_sha256 ON frames(sha256)')
            db.execute('CREATE TABLE IF NOT EXISTS retired_images(sha256 TEXT PRIMARY KEY,pending INTEGER NOT NULL CHECK(pending IN (0,1)))')
            db.execute('CREATE TABLE IF NOT EXISTS original_dial_evidence (source_sha TEXT NOT NULL, '
                       'format_id TEXT NOT NULL, record TEXT NOT NULL, record_sha TEXT NOT NULL, '
                       'PRIMARY KEY(source_sha,format_id))')
            db.execute('CREATE TABLE IF NOT EXISTS register_photo_anchors (event_id INTEGER NOT NULL, '
                       'format_id TEXT NOT NULL, calibration TEXT NOT NULL, source_sha TEXT NOT NULL, '
                       'context TEXT NOT NULL, level TEXT NOT NULL, lower_ft3 TEXT NOT NULL, upper_ft3 TEXT NOT NULL, '
                       'PRIMARY KEY(event_id,format_id,calibration))')
            db.execute('CREATE INDEX IF NOT EXISTS ordinary_capture_event ON continuous_capture_outcomes(event_id,outcome)')
            # Add durable IDs without changing any original capture or image bytes.
            # Existing implicit frame rowids are used only for this one-time ordering.
            db.execute('INSERT INTO capture_events(camera,frame_id) SELECT f.camera,f.frame_id FROM frames f WHERE NOT EXISTS (SELECT 1 FROM capture_events e WHERE e.camera=f.camera AND e.frame_id=f.frame_id) ORDER BY f.rowid')
            if db.execute('SELECT 1 FROM capture_events e LEFT JOIN frames f ON f.camera=e.camera AND f.frame_id=e.frame_id WHERE f.camera IS NULL LIMIT 1').fetchone():
                raise sqlite3.DatabaseError('capture_event_without_frame')
            if db.execute('SELECT 1 FROM capture_clocks c LEFT JOIN frames f ON f.camera=c.camera AND f.frame_id=c.frame_id WHERE f.camera IS NULL LIMIT 1').fetchone():
                raise sqlite3.DatabaseError('capture_clock_without_frame')
            # Changing journal mode rewrites the file header, even if a later
            # schema check fails. Finish validation before enabling WAL.
            db.commit()
            if db.execute('PRAGMA journal_mode=WAL').fetchone() != ('wal',):
                raise sqlite3.OperationalError('capture_ledger_requires_wal')
    @contextmanager
    def connect(self):
        db=sqlite3.connect(self.root/'captures.sqlite3',timeout=10)
        try:
            with db:yield db
        finally:db.close()
    def storage_status(self):
        try:
            free=shutil.disk_usage(self.root).free
            return dict(state='low_space' if free<MIN_FREE_BYTES+MAX_IMAGE else 'ready',
                        free_bytes=free,reserve_bytes=MIN_FREE_BYTES)
        except OSError:
            return dict(state='unavailable',free_bytes=None,reserve_bytes=MIN_FREE_BYTES)
    def require_space(self,incoming=MAX_IMAGE):
        state=self.storage_status()
        if state['state']=='unavailable':raise ValueError('storage_unavailable')
        if state['free_bytes']<MIN_FREE_BYTES+incoming:raise StorageLowSpace()
    def add(self,camera,blob,headers,*,request_started=None):
        with self.performance.measure('storage') as sample:
            added=self._add(camera,blob,headers,request_started=request_started)
            sample.outcome='success' if added else 'duplicate'
            return added
    def _add(self,camera,blob,headers,*,request_started=None):
        with self.performance.measure('image_validation'):
            frame,stamp,digest=validate(blob,headers)
            clock=capture_clock.parse(headers)
        with self.lock,self.connect() as db:
            # Serialize file+ledger admission even if another process opened this store.
            db.execute('BEGIN IMMEDIATE')
            target=self.root/'images'/(digest+'.jpg')
            if target.exists():verified_image(target,digest)
            prior=db.execute('SELECT captured_at,sha256 FROM frames WHERE camera=? AND frame_id=?',(camera,frame)).fetchone()
            if prior:
                prior_clock=db.execute('SELECT clock_id,monotonic_us FROM capture_clocks WHERE camera=? AND frame_id=?',(camera,frame)).fetchone()
                if prior!=(stamp,digest) or prior_clock!=clock:raise ValueError('frame_identity_conflict')
                if not target.exists() and not db.execute('SELECT 1 FROM retired_images WHERE sha256=?',(digest,)).fetchone():raise ValueError('stored_image_missing')
                return False
            self.require_space(0 if target.exists() else len(blob))
            if not target.exists():
                temp=target.with_name(uuid.uuid4().hex+'.tmp')
                try:
                    with temp.open('xb') as f:f.write(blob);f.flush();os.fsync(f.fileno())
                    os.replace(temp,target)
                finally:
                    if temp.exists():temp.unlink()
            # Persist the image directory entry before committing its ledger row.
            sync_directory(target.parent)
            db.execute('DELETE FROM retired_images WHERE sha256=?',(digest,))
            db.execute('INSERT INTO frames VALUES(?,?,?,?,?,?,0)',(camera,frame,stamp,now(),digest,len(blob)))
            event=db.execute('INSERT INTO capture_events(camera,frame_id) VALUES(?,?)',(camera,frame)).lastrowid
            if clock is not None:db.execute('INSERT INTO capture_clocks VALUES(?,?,?,?)',(camera,frame,*clock))
        self.note_exposure(camera, stamp)
        self.performance.admit(event,digest,request_started)
        return True
    def note_exposure(self,camera,stamp):
        if self.photo_coverage is not None:
            self.photo_coverage.observe(camera,stamp)
    def fail(self,error,*,outcome='unknown',attempt=None,transfer=None,context=None,request_timeout=False,http_status=None,replay=None,readiness_probe=False):
        if outcome not in ('rejected','unknown'):raise ValueError('capture_failure_outcome_invalid')
        with self.lock,self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            after=db.execute('SELECT COALESCE(MAX(event_id),0) FROM capture_events').fetchone()[0]
            at=now()
            if readiness_probe:
                if attempt is not None or outcome!='unknown' or error not in ('camera_busy','camera_connection_failed'):
                    raise ValueError('invalid_readiness_probe')
                import capture_recovery
                if capture_recovery.record_busy_probe(db,after,at,error):
                    return True
            ident=db.execute('INSERT INTO failures VALUES(?,?)',(at,error)).lastrowid
            db.execute('INSERT INTO capture_failure_boundaries VALUES(?,?,?,?)',(ident,after,error,outcome))
            if attempt is not None:
                import capture_recovery
                capture_recovery.finish_transaction(db,attempt,outcome,error=error)
                if http_status is not None:
                    if (http_status not in capture_recovery.TRANSIENT_HTTP or error!=f'camera_http_{http_status}' or
                            outcome!='unknown' or context is None or transfer is not None or request_timeout):
                        raise ValueError('http_response_evidence_invalid')
                    db.execute('INSERT INTO capture_http_responses VALUES(?,?,?,?)',(attempt,http_status,
                        capture_recovery.digest(capture_recovery.continuation_binding(db,attempt)),capture_recovery.digest(context)))
                if request_timeout:
                    if outcome!='unknown' or error not in ('camera_timeout','camera_connection_reset') or context is None or transfer is not None:raise ValueError('request_timeout_invalid')
                    db.execute('INSERT INTO capture_request_timeouts VALUES(?,?,?)',(attempt,capture_recovery.digest(capture_recovery.continuation_binding(db,attempt)),capture_recovery.digest(context)))
                if transfer is not None:
                    if outcome!='unknown' or error not in ('camera_timeout','camera_connection_reset') or context is None:raise ValueError('transfer_failure_invalid')
                    capture_recovery.validate_transfer_evidence(transfer)
                    db.execute('INSERT INTO capture_transfer_timeouts VALUES(?,?,?,?)',(attempt,
                        capture_recovery.canonical(transfer),capture_recovery.digest(capture_recovery.continuation_binding(db,attempt)),
                        capture_recovery.digest(context)))
                    if replay is not None:
                        db.execute('INSERT INTO compact_replay_failures(attempt_id,reason,offset,requests) VALUES(?,?,?,?)',
                                   (attempt,*replay))
    def recent(self):
        with self.lock,self.connect() as db:
            rows=db.execute('SELECT f.captured_at,f.received_at,f.sha256,f.bytes FROM capture_events e JOIN frames f ON f.camera=e.camera AND f.frame_id=e.frame_id ORDER BY e.event_id DESC LIMIT 50').fetchall()
        return [dict(zip(('captured_at','received_at','sha256','bytes'),row)) for row in rows]
    def history(self,before=None,limit=50):
        if type(limit) is not int or not 1<=limit<=100 or (before is not None and (type(before) is not int or not 1<=before<=9223372036854775807)):
            raise ValueError('invalid_history_cursor')
        condition="WHERE e.event_id<?" if before is not None else ""
        parameters=(before,limit+1) if before is not None else (limit+1,)
        with self.lock,self.connect() as db:
            rows=db.execute("""SELECT e.event_id,f.captured_at,f.received_at,f.sha256,f.bytes,f.frame_id,
                EXISTS(SELECT 1 FROM capture_events prior JOIN frames p ON p.camera=prior.camera AND p.frame_id=prior.frame_id
                       WHERE prior.event_id<e.event_id AND p.sha256=f.sha256),
                EXISTS(SELECT 1 FROM retired_images r WHERE r.sha256=f.sha256)
                FROM capture_events e JOIN frames f ON f.camera=e.camera AND f.frame_id=e.frame_id
                """+condition+" ORDER BY e.event_id DESC LIMIT ?",parameters).fetchall()
            compact={}
            recovered={}
            if rows and db.execute("SELECT 1 FROM sqlite_master WHERE name='compact_exposures'").fetchone():
                ids=[row[0] for row in rows[:limit]]
                compact=dict(db.execute('SELECT event_id,anchor FROM compact_exposures WHERE event_id IN ('+
                                        ','.join('?' for _ in ids)+')',ids))
                for after, in db.execute("SELECT DISTINCT after_event_id FROM capture_failure_boundaries WHERE after_event_id BETWEEN ? AND ? "
                                         "AND error IN ('camera_timeout','camera_connection_reset')",(ids[-1],ids[0])):
                    from compact_capture import original_brackets,recovered_request_original
                    brackets=original_brackets(db,after)
                    if len(brackets)!=2:continue
                    for attempt, in db.execute('SELECT attempt_id FROM continuous_capture_attempts WHERE rowid>? AND rowid<? AND after_event_id=?',
                                               (brackets[0][4],brackets[1][4],after)):
                        original=recovered_request_original(db,attempt)
                        if original:recovered.setdefault(after,[]).append(dict(attempt_id=attempt,**original))
        more=len(rows)>limit;rows=rows[:limit]
        names=('event_id','captured_at','received_at','sha256','bytes','frame_id','duplicate_image','image_expired')
        items=[dict(zip(names,row)) for row in rows]
        for item in items:
            item['duplicate_image']=bool(item['duplicate_image']);item['training_allowed']=False
            eid=item['event_id']
            if eid in recovered:item['recovered_originals_after']=recovered[eid]
            if eid in compact and not item['image_expired'] and not (self.root/'images'/(item['sha256']+'.jpg')).is_file():
                item['compact_preview']='anchor_pending' if compact[eid] else 'fine_dial'
        return {'items':items,'next_before':rows[-1][0] if more else None}

    def publication_frame(self):
        # One coherent private publication snapshot; no extra persistent state.
        with self.lock,self.connect() as db:
            row=db.execute('SELECT e.event_id,f.captured_at,f.received_at,f.sha256 FROM capture_events e JOIN frames f ON f.camera=e.camera AND f.frame_id=e.frame_id ORDER BY e.event_id DESC LIMIT 1').fetchone()
        if not row:return None,None
        return row[0],dict(zip(('captured_at','received_at','sha256'),row[1:]))
    def publication_blocked(self,event):
        import capture_recovery
        with self.connect() as db:
            with self.lock:
                db.execute('BEGIN')
                if capture_recovery.boundary(db,(event or 0)+1):
                    return True
                active = getattr(self,'active_capture_attempt',None)
                revision = self.admission.clock(db)
                if revision is not None and (revision == self.admission.checked or
                        active is not None and self.admission.inflight == (active,revision)):
                    return False
            # An unverified revision needs a ledger scan. The read snapshot is
            # pinned, so the scan can release the capture worker's Python lock.
            return capture_recovery.unresolved(db,active)
    def capture_timing(self):
        """Newest acquisition and immediately preceding acquisition of that camera.

        Missing clock metadata is not skipped over. Receive times and the text of
        frame IDs are deliberately excluded from the continuity decision.
        """
        with self.lock,self.connect() as db:
            latest=db.execute('SELECT camera,event_id FROM capture_events ORDER BY event_id DESC LIMIT 1').fetchone()
            if not latest:return capture_clock.interval(None,None)
            rows=db.execute("""SELECT e.camera,f.captured_at,c.clock_id,c.monotonic_us
                FROM capture_events e JOIN frames f ON f.camera=e.camera AND f.frame_id=e.frame_id
                LEFT JOIN capture_clocks c ON c.camera=e.camera AND c.frame_id=e.frame_id
                WHERE e.camera=? AND e.event_id<=? ORDER BY e.event_id DESC LIMIT 2""",latest).fetchall()
        names=('camera','captured_at','clock_id','monotonic_us')
        current=dict(zip(names,rows[0]));previous=dict(zip(names,rows[1])) if len(rows)>1 else None
        return capture_clock.interval(previous,current)

    def image(self,digest):
        if not re.fullmatch(r'[a-f0-9]{64}',digest):raise ValueError('invalid_image_id')
        with self.lock,self.connect() as db:
            if not db.execute('SELECT 1 FROM frames WHERE sha256=? LIMIT 1',(digest,)).fetchone():raise FileNotFoundError(digest)
            if db.execute('SELECT 1 FROM retired_images WHERE sha256=?',(digest,)).fetchone():raise FileNotFoundError('image_expired')
        return verified_image(self.root/'images'/(digest+'.jpg'),digest)
    def status(self):
        with self.lock,self.connect() as db:
            total,unique=db.execute('SELECT COUNT(*),COUNT(DISTINCT sha256) FROM frames').fetchone()
            row=db.execute('SELECT f.captured_at,f.received_at,f.sha256 FROM capture_events e JOIN frames f ON f.camera=e.camera AND f.frame_id=e.frame_id ORDER BY e.event_id DESC LIMIT 1').fetchone()
            failure=db.execute('SELECT received_at,error FROM failures ORDER BY rowid DESC LIMIT 1').fetchone()
            failed=db.execute('SELECT COUNT(*) FROM failures').fetchone()[0]
        return dict(captures=total,unique_images=unique,duplicate_images=total-unique,failures=failed,latest=dict(zip(('captured_at','received_at','sha256'),row)) if row else None,last_error=dict(zip(('at','error'),failure)) if failure else None,recognition='not_connected',training_allowed=False,storage=self.storage_status(),retention_error=getattr(self,'retention_error',None),retention_evidence=getattr(self,'retention_evidence',None))

class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self,*args,**kwargs):raise ValueError('camera_redirect_rejected')

# Only recognized firmware messages leave this boundary. Never expose response
# bodies, authentication headers, URLs containing secrets, or arbitrary exceptions.
CAMERA_FAILURES={
    'Camera busy; retry shortly':'camera_busy',
    'Camera unavailable; connect it with power off, then restart':'camera_unavailable',
    'Camera clock is not synchronized':'camera_clock_unsynchronized',
    'Frame is stale or clock changed during capture':'camera_clock_changed',
    'Camera settings are not ready':'camera_settings_unavailable',
    'Saved camera settings could not be applied':'camera_settings_unavailable',
    'Illumination failed':'camera_lighting_failed',
    'Light off failed; image rejected':'camera_lighting_failed',
    'Live capture unavailable in demo mode':'camera_demo_mode',
    'Capture worker unavailable':'camera_worker_unavailable',
}

class Camera:
    def __init__(self,url,token='',username='',password='',*,performance=None):
        self.performance=performance if performance is not None else Timings()
        p=urllib.parse.urlsplit(url)
        if p.scheme not in ('http','https') or not p.hostname or p.username or p.password or p.query or p.fragment or p.path not in ('','/') or any(c.isspace() or ord(c)<32 for c in url) or (p.port is not None and not 1<=p.port<=65535):raise ValueError('camera_url_must_be_an_http_origin')
        if any(ord(c)<33 or ord(c)>126 for c in token):raise ValueError('invalid_camera_token')
        if token and (username or password):raise ValueError('choose_one_camera_auth_method')
        if bool(username)!=bool(password) or ':' in username or any(c in username+password for c in ('\r','\n')):raise ValueError('invalid_camera_credentials')
        self.origin=url.rstrip('/');self.token=token
        self.operation_lock=threading.RLock();self.lighting=None;self.image_controls=None
        self.fast_readiness=False
        self.basic=base64.b64encode((username+':'+password).encode('utf-8')).decode('ascii') if username else None
        self.opener=urllib.request.build_opener(urllib.request.ProxyHandler({}),NoRedirect(),DeadlineHTTPHandler(),DeadlineHTTPSHandler())
    @contextmanager
    def operation(self):
        if not self.operation_lock.acquire(blocking=False):raise ValueError('camera_busy')
        try:yield
        finally:self.operation_lock.release()
    def require_capture(self,reference=False):
        if getattr(self,'auto_control',None) is not None:self.auto_control.require_capture(reference=reference)
        if self.lighting is not None:self.lighting.require_capture()
        if self.image_controls is not None:self.image_controls.require_capture(reference=reference)
    def readiness(self,deadline=None,*,scheduled_stop=None):
        from camera_status import probe
        return probe(self,deadline=deadline,scheduled_stop=scheduled_stop)
    def scheduled_readiness(self,stop,*,deadline=None):
        return self.readiness(deadline=deadline,scheduled_stop=stop)
    def reference_capture(self):
        return self.capture(reference=True)
    def capture(self,reference=False,*,deadline=None):
        stage='reference_capture' if reference else 'capture'
        with self.performance.measure(stage):
            return self._capture(reference=reference,deadline=deadline)
    def _capture(self,reference=False,*,deadline=None):
        absolute=io_deadline(CAPTURE_IO_DEADLINE,deadline)
        body_cap=absolute if reference else absolute+BODY_PROGRESS_SECONDS
        if deadline is not None:
            body_cap=min(body_cap,deadline)
        self.require_capture(reference=reference)
        headers={'Content-Type':'application/json'}
        if self.token:headers['Authorization']='Bearer '+self.token
        elif self.basic:headers['Authorization']='Basic '+self.basic
        request=urllib.request.Request(self.origin+'/api/v1/capture',data=b'{}',headers=headers,method='POST')
        request.aiedge_deadline=absolute
        if time.monotonic()>=absolute:raise ValueError('capture_deadline_exceeded')
        awaiting_response=True
        try:
            with self.performance.measure('reference_headers' if reference else 'camera_headers'):
                response=self.opener.open(request,timeout=5)
            awaiting_response=False
            with response as r:
                camera_header(r.headers,'Content-Type')
                if r.status!=200 or r.headers.get_content_type()!='image/jpeg':raise ValueError('invalid_camera_response')
                raw_length=camera_header(r.headers,'Content-Length')
                if not re.fullmatch('[1-9][0-9]{0,7}',raw_length) or r.headers.get_all('Transfer-Encoding'):
                    raise ValueError('invalid_image_length')
                length=int(raw_length)
                if not 4<=length<=MAX_IMAGE:raise ValueError('invalid_image_length')
                with self.performance.measure('reference_download' if reference else 'camera_download'):
                    parts=[];remaining=length
                    body_deadline=absolute
                    progress_bytes=0
                    try:
                        with self.performance.transfer_reads(length,reference=reference) as reads:
                            while remaining:
                                if time.monotonic()>=body_deadline:raise TimeoutError('camera_io_deadline')
                                block=reads.read1(r,min(65536,remaining))
                                if not block:raise ValueError('truncated_image')
                                parts.append(block);remaining-=len(block)
                                progress_bytes+=len(block)
                                if remaining and progress_bytes>=BODY_PROGRESS_BYTES:
                                    progress_bytes=0
                                    extended=min(body_cap,time.monotonic()+BODY_PROGRESS_SECONDS)
                                    if extended>body_deadline:
                                        body_deadline=extended
                                        r.set_body_deadline(extended)
                    except (TimeoutError,ConnectionResetError) as exc:
                        # No image is admitted, and no POST is repeated. Only
                        # well-formed response provenance qualifies for the
                        # explicit body-timeout gap policy in the collector.
                        from capture_recovery import BodyTimeout
                        try:
                            clock=capture_clock.parse(r.headers)
                            if clock is None:raise ValueError('capture_clock_missing')
                            failure=BodyTimeout(dict(stage='jpeg_body',expected_bytes=length,received_bytes=length-remaining,
                                frame_id=camera_header(r.headers,'X-AIEdge-Frame-Id'),
                                captured_at=camera_header(r.headers,'X-AIEdge-Captured-At'),
                                expected_sha256=camera_header(r.headers,'X-AIEdge-SHA256'),clock_id=clock[0],monotonic_us=clock[1]),reset=isinstance(exc,ConnectionResetError))
                        except ValueError:raise ValueError('camera_connection_reset' if isinstance(exc,ConnectionResetError) else 'camera_timeout') from None
                        raise failure from None
                    return b''.join(parts),r.headers
        except urllib.error.HTTPError as exc:
            try:
                try:body=exc.read(257).decode('utf-8',errors='replace').strip()
                except OSError:body=''
                code={401:'camera_authentication_failed',403:'camera_authentication_failed',
                      404:'camera_api_unavailable',405:'camera_api_unavailable',
                      409:'camera_busy',429:'camera_busy',503:'camera_unavailable'}.get(exc.code,f'camera_http_{exc.code}')
                if exc.code==503 and len(body)<=256:code=CAMERA_FAILURES.get(body,code)
            finally:exc.close()
            from capture_recovery import TRANSIENT_HTTP,TransientHTTPResponse
            if exc.code in TRANSIENT_HTTP:raise TransientHTTPResponse(exc.code) from None
            if code=='camera_clock_changed':
                from capture_recovery import FreshnessRejected
                raise FreshnessRejected() from None
            raise ValueError(code) from None
        except urllib.error.URLError as exc:
            if isinstance(exc.reason,ssl.SSLCertVerificationError):code='camera_certificate_invalid'
            elif isinstance(exc.reason,(TimeoutError,ConnectionResetError)):
                if not awaiting_response:raise ValueError('camera_connection_reset' if isinstance(exc.reason,ConnectionResetError) else 'camera_timeout') from None
                from capture_recovery import RequestTimeout
                raise RequestTimeout(reset=isinstance(exc.reason,ConnectionResetError)) from None
            elif isinstance(exc.reason,socket.gaierror):code='camera_name_unresolved'
            else:code='camera_connection_failed'
            raise ValueError(code) from None
        except (TimeoutError,ConnectionResetError) as exc:
            if not awaiting_response:raise ValueError('camera_connection_reset' if isinstance(exc,ConnectionResetError) else 'camera_timeout') from None
            from capture_recovery import RequestTimeout
            raise RequestTimeout(reset=isinstance(exc,ConnectionResetError)) from None

class StorageLowSpace(ValueError):
    def __init__(self):super().__init__('storage_low_space')


class Collector:
    def __init__(self,store,camera,interval,*,recovery_floor=1):
        self.backup_work=None
        self.store,self.camera,self.interval=store,camera,interval;self.stop=threading.Event();self.missed_slots=0;self.last_error=None;self.camera_state={'state':'not_checked'}
        self.schedule_lock=threading.Lock();self.late_cycles=0;self.overruns=[];self.last_cycle_attempt=None
        self.cycle_phases={}
        self.control_lock=threading.RLock();self.shutdown=threading.Event();self.continuation_context=None
        if type(recovery_floor) is not int or recovery_floor<1:raise ValueError('invalid_recovery_floor')
        self.recovery_floor=recovery_floor;self.recovery_state='ready'
        self.admission_retry=False
        self.first_admission=True
        self.database_gap_file=store.root/'pending-admission-gap.json'
        self.database_gap_pending=self.database_gap_file.exists()
        self.readiness_failures=0;self.readiness_retry_delay=0
        self.transfer_attempt=None;self.transfer_failures=0;self.transfer_not_before=0
        self.storage_attempt=None;self.storage_wait=False
        import capture_recovery
        with store.lock,store.connect() as db:
            db.execute('BEGIN')
            reason,self.rejections=capture_recovery.readiness(db,recovery_floor,store.admission)
        if reason:self.recovery_state='held';self.last_error={'error':reason};self.stop.set()
        if reason=='unknown_capture_outcome':
            try:
                with store.connect() as db:ident=capture_recovery.recoverable_timeout(db)
                if ident:
                    self.transfer_attempt=ident;self.recovery_state='waiting_for_transfer_recovery'
                    self.readiness_retry_delay=6;self.transfer_not_before=time.monotonic()+max(6,self.interval)
                    self.stop.clear()
            except (OSError,sqlite3.Error,ValueError):pass
            if self.stop.is_set():
                try:
                    with store.connect() as db:self.storage_attempt=capture_recovery.recoverable_storage(db)
                    if self.storage_attempt:
                        self.storage_wait=True;self.recovery_state='waiting_for_storage';self.stop.clear()
                except (OSError,sqlite3.Error,ValueError):pass

    def recover_interrupted_startup(self):
        """Service calls once before worker launch; performs no camera I/O."""
        import capture_recovery as recovery
        if self.shutdown.is_set() or not self.stop.is_set() or self.recovery_state!='held':return
        try:
            self.store.require_space()
            ident=recovery.seal_interrupted_startup(self.store,self.recovery_floor,self.continuation_context())
            if ident:
                self.transfer_attempt=ident;self.recovery_state='waiting_for_transfer_recovery'
                self.readiness_retry_delay=6;self.transfer_not_before=time.monotonic()+max(6,self.interval)
                self.stop.clear()
        except (OSError,sqlite3.Error,ValueError,TypeError):
            # Fail closed; never clear a hold on uncertain local bookkeeping.
            pass

    def once(self):
        with self.control_lock:
            if self.shutdown.is_set():return
            self._controlled_once()
    def _controlled_once(self):
        if self.stop.is_set():return
        if self.database_gap_pending and not self._flush_database_gap():return
        # While storage is low, inspect only the local filesystem. Do not
        # contact the camera or fill a nearly-full disk with repeated failures.
        if self.storage_wait:
            self.readiness_retry_delay=max(30,self.interval)
            if self.store.storage_status()['state']!='ready':return
        # Serialize the whole status/capture pair against camera-setting jobs.
        from contextlib import nullcontext
        try:
            with self.camera.operation() if hasattr(self.camera,'operation') else nullcontext():
                if hasattr(self.camera,'require_capture'):self.camera.require_capture()
                self._once()
        except ValueError as error:
            self.last_error={'error':str(error) if str(error) in ('camera_busy','camera_lighting_unverified','camera_image_unverified','camera_image_reference_required','auto_restore_unverified') else 'camera_connection_failed'}
            try:self.store.fail(self.last_error['error'])
            except (AttributeError,OSError,sqlite3.Error):pass
            self.recovery_state='held';self.stop.set()
    def request_stop(self):
        # Shutdown is irrevocable for this worker; continuation can only release
        # a fault hold, never a service stop or SIGTERM.
        self.shutdown.set();self.stop.set()
    def continuation_review(self):
        import capture_recovery
        with self.control_lock:
            if self.shutdown.is_set() or not self.stop.is_set() or self.recovery_state!='held':raise ValueError('continuation_requires_held_collector')
            if self.continuation_context is None:raise ValueError('continuation_context_unavailable')
            if getattr(self.store,'active_capture_attempt',None):raise ValueError('continuation_capture_active')
            context=self.continuation_context()
            with self.store.lock,self.store.connect() as db:
                db.execute('BEGIN')
                return capture_recovery.continuation_review(db,self.recovery_floor,context)
    def continue_after_gap(self,request):
        import capture_recovery
        with self.control_lock:
            # Validate before any passive I/O. Revalidate in the write transaction
            # after the fresh camera check; a stale review never admits a POST.
            review=self.continuation_review()
            self.store.require_space()
            if not isinstance(request,dict) or request.get('review_sha256')!=review['review_sha256']:raise ValueError('continuation_review_changed')
            with self.camera.operation():
                self.camera.require_capture()
                ready=self.camera.readiness()
                context=self.continuation_context()
                self.store.require_space()
                with self.store.lock,self.store.connect() as db:
                    db.execute('BEGIN IMMEDIATE')
                    if self.shutdown.is_set() or getattr(self.store,'active_capture_attempt',None):raise ValueError('continuation_stopping_or_active')
                    result=capture_recovery.accept_continuation(db,self.recovery_floor,context,request,ready)
                # Commit the durable acceptance before waking the existing worker.
                # If shutdown raced the commit, leave it stopped. A future normal
                # startup reads the acceptance without erasing the original fault.
                if self.transfer_attempt==result['attempt_id']:
                    self.transfer_attempt=None
                    self.transfer_not_before=0
                    self.transfer_failures=0
                if self.storage_attempt==result['attempt_id']:
                    self.storage_attempt=None
                    self.storage_wait=False
                if not self.shutdown.is_set():
                    self.camera_state=dict(ready,checked_at=now())
                    self.readiness_retry_delay=0;self.readiness_failures=0
                    self.recovery_state='waiting_for_next_slot';self.last_error=None;self.stop.clear()
                return result
    def recovery_status(self):
        import capture_recovery
        with self.store.lock,self.store.connect() as db:
            db.execute('BEGIN');result=capture_recovery.snapshot(db,self.recovery_floor)
            active=getattr(self.store,'active_capture_attempt',None)
            pending=[a for a in result['recent_attempts'] if a['outcome'] is None]
            if len(pending)==1 and pending[0]['attempt_id']==active and result['hold_reason']=='unknown_capture_outcome':result['state']='capturing'
            elif (self.transfer_attempt and not self.storage_wait and not self.stop.is_set() and self.recovery_state=='waiting_for_transfer_recovery'
                  and result['hold_reason']=='unknown_capture_outcome'):result['state']='waiting_for_transfer_recovery'
            elif self.storage_wait and not self.stop.is_set():result['state']='waiting_for_storage'
            elif result['hold_reason']:result['state']='held'
            else:result['state']=self.recovery_state
            result['storage_recovery_attempt']=self.storage_attempt
            if getattr(self,'compact',None):
                issue=self.compact.download_issue
                result['original_download_error']=issue['error'] if issue else None
                result['original_download_issue']=issue
                result['compact_timing']=self.compact.timing
            result['storage_recovery_policy']=capture_recovery.STORAGE_POLICY
            result['readiness_failures']=self.readiness_failures
            result['readiness_retry_delay_seconds']=self.readiness_retry_delay
            result['transfer_recovery_attempt']=self.transfer_attempt
            result['transfer_failures']=self.transfer_failures
            result['transfer_recovery_policy']=capture_recovery.TRANSFER_POLICY
            result['request_timeout_recovery_policy']=capture_recovery.REQUEST_POLICY
            if self.transfer_attempt:
                evidence,_=capture_recovery.transfer_record(db,self.transfer_attempt)
                result['transfer_failure_evidence']=evidence
            with self.schedule_lock:
                result['schedule']={'mode':'minimum_start_interval','interval_seconds':self.interval,
                                    'uncovered_photo_slots':self.store.photo_coverage.missing(time.time()) if self.store.photo_coverage else None,
                                    'missed_nominal_slots':self.missed_slots,'late_cycles':self.late_cycles,
                                    'recent_overruns':[dict(x) for x in self.overruns]}
        return result
    def _once(self):
        import capture_recovery
        from camera_status import ReadinessTransportError
        attempt=None;retry_readiness=False;busy_probe=False;self.last_cycle_attempt=None;context=None
        phase='storage_check'
        try:
            self.store.require_space()
            if self.storage_attempt:
                phase='storage_recovery'
                self._recover_storage()
                return
            self.storage_wait=False
            recovered_ready = None
            if self.transfer_attempt:
                phase='transfer_recovery'
                recovered_ready = self._recover_transfer()
                if recovered_ready is None:
                    return
            # Only an actual ready response can admit the capture request.
            phase='camera_readiness'
            self.camera_state={'state':'checking','checked_at':now()}
            ready_started=time.monotonic()
            try:
                with self.store.performance.measure('camera_readiness'):
                    scheduled=getattr(self.camera,'scheduled_readiness',None)
                    if recovered_ready is not None:
                        readiness = recovered_ready
                    else:
                        deadline = ready_started + self.interval - READINESS_COMMIT_RESERVE_SECONDS
                        readiness=scheduled(self.shutdown,deadline=deadline) if scheduled else self.camera.readiness()
            except Exception as error:
                self.camera_state={'state':'unavailable','checked_at':now()}
                retry_readiness=isinstance(error,ReadinessTransportError)
                raise
            finally:
                ready_elapsed=time.monotonic()-ready_started
                self.cycle_phases['readiness_s']=round(ready_elapsed,3)
            self.camera_state=dict(readiness,checked_at=now())
            state=readiness.get('state')
            if state!='ready':
                busy_probe=state=='busy'
                code={'busy':'camera_busy','camera_unavailable':'camera_unavailable',
                      'settings_unavailable':'camera_settings_unavailable',
                      'startup_recovery':'camera_startup_recovery',
                      'clock_unsynchronized':'camera_clock_unsynchronized',
                      'demo_mode':'camera_demo_mode'}.get(state,'camera_status_invalid')
                raise ValueError(code)
            request_started=self.store.performance.clock()
            if self.shutdown.is_set():return
            phase='capture_context'
            context_started=time.monotonic()
            if self.continuation_context is not None:context=self.continuation_context()
            self.cycle_phases['capture_context_s']=round(time.monotonic()-context_started,3)
            phase='capture_admission'
            if self.first_admission:
                attempt,after=capture_recovery.begin(self.store,self.recovery_floor,self.cycle_phases,startup_interval=self.interval)
                self.first_admission=False
            else:
                attempt,after=capture_recovery.begin(self.store,self.recovery_floor,self.cycle_phases)
            phase='capture_and_store'
            self.last_cycle_attempt=attempt
            self.store.active_capture_attempt=attempt
            compact=getattr(self,'compact',None)
            if compact and compact.available(readiness):
                from camera_status import FAST_HEADER_SECONDS
                self.cycle_phases['admission_s']=round(time.monotonic()-ready_started-ready_elapsed,3)
                added=compact.collect(request_started,reserve_link=ready_elapsed>=FAST_HEADER_SECONDS,
                                      interval=self.interval,phases=self.cycle_phases)
            else:
                blob,headers=self.camera.capture()
                added=self.store.add(self.camera.origin,blob,headers,request_started=request_started)
            if not added:raise ValueError('capture_duplicate_response')
            phase='capture_completion'
            stored=time.monotonic()
            event,_=self.store.publication_frame()
            located=time.monotonic()
            if event!=after+1:raise ValueError('capture_event_ownership_conflict')
            capture_recovery.finish(self.store,attempt,'committed',event)
            self.cycle_phases.update(publication_lookup_s=round(located-stored,3),outcome_commit_s=round(time.monotonic()-located,3))
            self.last_error=None
            self.admission_retry=False
            self.recovery_state='ready'
            self.readiness_failures=0;self.readiness_retry_delay=0
            self.transfer_failures=0
        except Exception as e:
            if getattr(self,'compact',None):self.compact.force_anchor=True
            if isinstance(e,StorageLowSpace) and (self.storage_wait or self.transfer_attempt):
                # An existing unresolved boundary already covers this wait.
                # Do not append a later fault that invalidates its recovery.
                self.storage_wait=True;self.recovery_state='waiting_for_storage'
                self.readiness_retry_delay=max(30,self.interval)
                return
            self.last_error={'at':now(),'error':str(e) if isinstance(e,ValueError) else type(e).__name__}
            if isinstance(e,sqlite3.Error):
                self.last_error.update(phase=phase,sqlite_errorname=getattr(e,'sqlite_errorname',None))
                from lifecycle import lifecycle_event
                try:
                    lifecycle_event('capture_database_failure',attempt_id=attempt,**self.last_error)
                except OSError:
                    pass
            rejected=attempt is not None and isinstance(e,capture_recovery.FreshnessRejected)
            outcome='rejected' if rejected else 'unknown'
            if attempt is None and phase in ('capture_context','capture_admission') and self._database_locked(e):
                # No photo request has been issued. Preserve the missed exposure
                # even if the SQLite writer is unavailable for the whole backup.
                try:
                    from durable_file import replace_json
                    replace_json(self.database_gap_file,self.last_error['at'])
                    self.database_gap_pending=True
                except OSError:
                    self.recovery_state='held';self.stop.set()
                    return
                self._flush_database_gap()
                return
            try:
                typed_request=isinstance(e,capture_recovery.RequestTimeout)
                response=isinstance(e,capture_recovery.TransientHTTPResponse)
                qualified=attempt is not None and (typed_request or response or isinstance(e,capture_recovery.BodyTimeout)) and context is not None
                if qualified:
                    self.store.fail(self.last_error['error'],outcome=outcome,attempt=attempt,context=context,
                                    transfer=e.evidence if isinstance(e,capture_recovery.BodyTimeout) else None,
                                    request_timeout=typed_request,http_status=e.status if response else None,
                                    replay=getattr(e,'replay',None))
                elif busy_probe or retry_readiness:
                    busy_probe=self.store.fail(self.last_error['error'],readiness_probe=True)
                else:self.store.fail(self.last_error['error'],outcome=outcome,attempt=attempt)
                with self.store.connect() as db:reason,self.rejections=capture_recovery.readiness(db,self.recovery_floor)
                if qualified:
                    retained = isinstance(e,capture_recovery.BodyTimeout) and e.evidence.get('original_retained') is True
                    if not retained:
                        with self.store.connect() as db:capture_recovery.transfer_review(db,self.recovery_floor,self.continuation_context(),attempt)
                    self.transfer_attempt=attempt
                    self.transfer_failures+=1
                    if retained:
                        # The next scheduled cycle checks readiness and may take
                        # one new exposure. The original worker owns the old JPEG.
                        self.readiness_retry_delay=0
                        self.transfer_not_before=0
                    else:
                        self.readiness_retry_delay=min(60,6*2**min(self.transfer_failures-1,4))
                        self.transfer_not_before=time.monotonic()+max(self.interval,self.readiness_retry_delay)
                    self.recovery_state='waiting_for_transfer_recovery'
                    return
            except (OSError,sqlite3.Error,ValueError) as commit_error:
                reason='capture_failure_commit_unknown'
                from lifecycle import lifecycle_event
                lifecycle_event('capture_failure_commit_unknown',attempt_id=attempt,
                                error_type=type(commit_error).__name__,
                                sqlite_errorname=getattr(commit_error,'sqlite_errorname',None))
            if isinstance(e,StorageLowSpace) and reason in (None,'unknown_capture_outcome'):
                try:
                    with self.store.connect() as db:ident=capture_recovery.recoverable_storage(db)
                    if (attempt is None and reason is None) or ident==attempt and ident is not None:
                        self.storage_attempt=ident;self.storage_wait=True
                        self.readiness_retry_delay=max(30,self.interval)
                        self.recovery_state='waiting_for_storage'
                        return
                except (OSError,sqlite3.Error,ValueError):pass
            # No photo request can precede begin() returning. A fresh failure
            # row and a complete ledger check must both succeed; an ambiguous
            # committed intent, a second failure, or a storage fault holds.
            transient=((getattr(e,'sqlite_errorcode',0) or 0)&255) in (sqlite3.SQLITE_BUSY,sqlite3.SQLITE_LOCKED,sqlite3.SQLITE_INTERRUPT)
            if (phase in ('capture_context','capture_admission') and isinstance(e,sqlite3.OperationalError)
                    and transient and attempt is None and reason is None and not self.admission_retry):
                self.admission_retry=True
                self.last_error['error']='capture_database_retry'
                self.readiness_retry_delay=max(self.interval,10)
                self.recovery_state='waiting_for_next_slot'
            elif busy_probe and reason is None:
                # A known busy period includes a brief loss of contact during reboot.
                self.readiness_failures=0
                self.readiness_retry_delay=0
                self.recovery_state='waiting_for_camera'
            elif retry_readiness and attempt is None and reason is None:
                self.readiness_failures+=1
                # Only a passive GET failed. Check again on the normal cadence.
                # An uncertain photo request goes through transfer recovery instead.
                self.readiness_retry_delay=self.interval
                self.recovery_state='waiting_for_camera'
            elif rejected and reason is None:self.recovery_state='waiting_for_next_slot'
            else:self.recovery_state='held';self.stop.set()
        finally:self.store.active_capture_attempt=None

    @staticmethod
    def _database_locked(error):
        return isinstance(error,sqlite3.OperationalError) and (
            (getattr(error,'sqlite_errorcode',0) or 0)&255) in (sqlite3.SQLITE_BUSY,sqlite3.SQLITE_LOCKED)

    def _flush_database_gap(self):
        import capture_recovery
        try:
            stamp=json.loads(self.database_gap_file.read_bytes())
            at=datetime.fromisoformat(stamp)
            if at.tzinfo is None:raise ValueError('capture_gap_time_invalid')
            with self.store.lock,self.store.connect() as db:
                # A durable file already marks the failed slot. A second writer
                # wait here would consume the next slot before it even starts.
                db.execute('PRAGMA busy_timeout=0')
                db.execute('BEGIN IMMEDIATE')
                reason=capture_recovery.admission_reason(db,self.recovery_floor,history=self.store.admission)
                if reason:raise ValueError(reason)
                row=db.execute('SELECT e.event_id,f.received_at FROM capture_events e JOIN frames f USING(camera,frame_id) '
                               'ORDER BY e.event_id DESC LIMIT 1').fetchone()
                if row and datetime.fromisoformat(row[1])>at:raise ValueError('capture_gap_head_changed')
                after=row[0] if row else 0
                if not db.execute("SELECT 1 FROM capture_failure_boundaries WHERE after_event_id=? "
                                  "AND error='capture_database_busy' AND outcome='unknown'",(after,)).fetchone():
                    capture_recovery.record_schedule_gap(db,after,stamp,'capture_database_busy')
            self.database_gap_file.unlink()
            sync_directory(self.database_gap_file.parent)
            self.database_gap_pending=False
        except (sqlite3.Error,OSError,TypeError,ValueError) as error:
            if not self._database_locked(error):
                self.last_error={'error':str(error) if isinstance(error,ValueError) else type(error).__name__}
                self.recovery_state='held';self.stop.set()
                return False
        self.last_error=dict(self.last_error or {},error='capture_database_wait' if self.database_gap_pending else 'capture_database_retry')
        self.recovery_state='waiting_for_next_slot';self.readiness_retry_delay=max(10,self.interval)
        return not self.database_gap_pending
    def _recover_storage(self):
        """Resume new captures only after accepting the durable unknown boundary."""
        import capture_recovery as recovery
        from camera_status import ReadinessTransportError,validate
        context=self.continuation_context()
        with self.store.lock,self.store.connect() as db:
            db.execute('BEGIN')
            review=recovery.storage_review(db,self.recovery_floor,context,self.storage_attempt)
        try:ready=validate(self.camera.readiness())
        except ReadinessTransportError:return
        if ready['state']=='busy':return
        if ready['state']!='ready':raise ValueError('storage_recovery_camera_not_ready')
        # Recheck capacity and the complete review immediately before acceptance.
        self.store.require_space()
        current=self.continuation_context()
        with self.store.lock,self.store.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            if self.shutdown.is_set() or getattr(self.store,'active_capture_attempt',None):raise ValueError('storage_recovery_stopping_or_active')
            if recovery.storage_review(db,self.recovery_floor,current,self.storage_attempt)!=review:raise ValueError('storage_recovery_review_changed')
            request=dict(action='accept-gap-and-continue',attempt_id=self.storage_attempt,
                         review_sha256=review['review_sha256'],approval_reference=recovery.STORAGE_POLICY)
            recovery.accept_continuation(db,self.recovery_floor,current,request,ready,storage_policy=True)
        self.storage_attempt=None;self.storage_wait=False
        self.recovery_state='waiting_for_next_slot';self.last_error=None;self.readiness_retry_delay=0

    def _recover_transfer(self):
        """Accept one evidenced missing-image gap under the deployed policy.

        Called with collector/camera locks. Return readiness for the next
        scheduled exposure only when the failed exposure was retained.
        Typed body and response timeouts restore identity from their durable
        evidence; pending or unclassified attempts remain held.
        """
        import capture_recovery as recovery
        from camera_status import ReadinessTransportError,validate
        context=self.continuation_context()
        with self.store.lock,self.store.connect() as db:
            db.execute('BEGIN')
            evidence,context_hash=recovery.transfer_record(db,self.transfer_attempt)
            retained=evidence.get('original_retained') is True
            if recovery.digest(context)!=context_hash:
                raise ValueError('transfer_context_changed')
            if not retained:
                review=recovery.transfer_review(db,self.recovery_floor,context,self.transfer_attempt)
        retry_started=None
        probe_started=time.monotonic()
        try:
            with self.store.performance.measure('camera_readiness'):
                try:
                    ready=validate(self.camera.readiness())
                except ReadinessTransportError as first:
                    if (first.stage!='waiting_for_headers' or not first.header_timeout or
                            self.readiness_failures or self.shutdown.is_set()):
                        raise
                    # This recovery cycle owns no capture POST. Spend the
                    # upcoming idle interval on one fresh passive status GET.
                    from lifecycle import lifecycle_event
                    try:
                        lifecycle_event('recovery_readiness_retry',stage=first.stage,cause=first.cause)
                    except OSError:
                        pass  # A closed journal cannot change the capture decision.
                    retry_started=time.monotonic()
                    ready=validate(self.camera.readiness(deadline=retry_started+self.interval))
        except ReadinessTransportError:
            self.store.fail('camera_connection_failed')
            self.readiness_failures+=1
            self.readiness_retry_delay=min(60,6*2**min(self.readiness_failures-1,4))
            # The retry already occupied this portion of the normal backoff.
            wait_from=retry_started if retry_started is not None else time.monotonic()
            self.transfer_not_before=wait_from+max(self.interval,self.readiness_retry_delay)
            self.camera_state={'state':'unavailable','checked_at':now()}
            return
        self.cycle_phases['recovery_readiness_s']=round(time.monotonic()-probe_started,3)
        self.camera_state=dict(ready,checked_at=now())
        if ready['state']=='busy':
            # The old request may still own the device. Probe only; no POST.
            self.readiness_failures+=1
            self.readiness_retry_delay=min(60,6*2**min(self.readiness_failures-1,4))
            self.transfer_not_before=time.monotonic()+max(self.interval,self.readiness_retry_delay)
            return
        if ready['state']!='ready':raise ValueError('transfer_camera_not_ready')
        review_started=time.monotonic()
        current=self.continuation_context()
        with self.store.lock,self.store.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            if self.shutdown.is_set() or getattr(self.store,'active_capture_attempt',None):raise ValueError('transfer_stopping_or_active')
            # accept_continuation recomputes the full qualified review under
            # this write lock and compares the pre-probe token before writing.
            if retained:
                recovery.accept_retained_original(db,self.recovery_floor,current,self.transfer_attempt,ready)
            else:
                request=dict(action='accept-gap-and-continue',attempt_id=self.transfer_attempt,
                             review_sha256=review['review_sha256'],approval_reference=recovery.transfer_policy_for(evidence))
                recovery.accept_continuation(db,self.recovery_floor,current,request,ready,transfer_policy=True)
        self.cycle_phases['recovery_review_s']=round(time.monotonic()-review_started,3)
        self.transfer_attempt=None
        self.recovery_state='waiting_for_next_slot';self.last_error=None
        self.readiness_failures=0
        # Backoff was already paid before this successful readiness probe.
        # Keep consecutive transfer failures for the NEXT failure, but do not
        # charge its delay again after durable gap acceptance. Separate cycles
        # and the configured minimum interval still prevent overlapping POSTs.
        self.readiness_retry_delay=0
        if retained:
            self.transfer_not_before=0
            return ready
        self.transfer_not_before=time.monotonic()+self.interval
    def run(self):
        if self.backup_work is None:
            return self._run(None)
        from hot_backup import activity_map
        with activity_map(self.backup_work) as active:
            return self._run(active)

    def _run(self, active):
        self.store.photo_coverage = PhotoCoverage(getattr(self.camera,'origin',None), self.interval, time.time())
        planned_light_start=None
        while not self.shutdown.is_set():
            if self.stop.is_set():
                if self.recovery_state!='held':break
                # No polling of the camera, no retry, and no additional runner.
                # A reviewed continuation wakes this same lifecycle-owned worker.
                self.shutdown.wait(.2);continue
            if self.transfer_attempt and self.transfer_not_before>time.monotonic():
                if self.shutdown.wait(self.transfer_not_before-time.monotonic()):break
            started=time.monotonic()
            self.cycle_phases={}
            self.last_cycle_attempt=None
            compact=getattr(self,'compact',None)
            if compact:
                from compact_capture import LIGHT_SETTLE_SECONDS
                # Start lighting before the desired exposure. Never change the time
                # stored on a frame to match the planned slot.
                compact.nominal_slot=(planned_light_start if planned_light_start is not None else started)+LIGHT_SETTLE_SECONDS
                if active is not None:
                    compact.backup_activity = active
            if active is not None:active[0]=1
            try:
                self.once()
            finally:
                if active is not None:active[0]=0
                if compact and active is not None:
                    compact.backup_activity = None
            current=time.monotonic()
            if self.stop.is_set():continue
            due=started+self.interval
            if current>due:
                # A completed slow request must not add another whole idle slot.
                # Record missed nominal deadlines; never overlap or replay a POST.
                missed=int((current-due)//self.interval)+1
                with self.schedule_lock:
                    self.missed_slots+=missed;self.late_cycles+=1
                    self.overruns.append({'cycle':self.late_cycles,'attempt_id':self.last_cycle_attempt,
                                          'duration_seconds':current-started,'missed_nominal_slots':missed})
                    self.overruns=self.overruns[-10:]
                from lifecycle import lifecycle_event
                try:
                    lifecycle_event('capture_overrun',attempt_id=self.last_cycle_attempt,
                                    duration_s=round(current-started,3),missed_nominal_slots=missed,**self.cycle_phases)
                except OSError:
                    pass  # A closed journal stream must not interrupt scheduled capture.
                due=current
            due=max(due,started+self.readiness_retry_delay,self.transfer_not_before)
            # Re-anchor on the actual start, so a late cycle cannot cause a burst.
            planned_light_start=due
            compact=getattr(self,'compact',None)
            if compact and compact.available(self.camera_state) and not self.transfer_attempt:
                next_exposure=planned_light_start+LIGHT_SETTLE_SECONDS
                compact.backup_activity = active
                try:
                    compact.idle(self.stop,min(due,next_exposure-LIGHT_SETTLE_SECONDS))
                finally:
                    compact.backup_activity = None
            self.stop.wait(max(0,due-time.monotonic()))
