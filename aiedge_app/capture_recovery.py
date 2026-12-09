"""Durable capture boundaries and bounded recovery of explicit rejections.

Never retries a request: a terminal freshness rejection permits a later slot.
Unclassified attempts hold; qualified startup interruptions retain unknown gaps.
Typed response timeouts may
resume a readiness-gated recovery with the original unknown gap intact.
"""
import hashlib,json,re,sqlite3,time,uuid
from datetime import datetime,timezone
from functools import lru_cache

# Only consecutive acknowledged freshness rejections consume this allowance.
# Lifetime rejections remain in the immutable ledger and status diagnostics.
MAX_REJECTIONS=3
FRESHNESS='camera_clock_changed'
TRANSFER_POLICY='dev42-body-timeout-gap-policy-v1'
REQUEST_POLICY='dev50-request-timeout-gap-policy-v1'
STORAGE_POLICY='dev56-storage-gap-policy-v1'
INTERRUPTION_POLICY='dev68-interrupted-capture-gap-policy-v1'

RESET_POLICY='dev99-connection-reset-gap-v1'
HTTP_POLICY='transient-http-gap-v1'
TRANSIENT_HTTP=frozenset((408,500,502,504))
TRANSIENT_ERRORS=frozenset(f'camera_http_{code}' for code in TRANSIENT_HTTP)

class TransientHTTPResponse(ValueError):
    def __init__(self,status):
        if status not in TRANSIENT_HTTP:raise ValueError('invalid_transient_http_status')
        self.status=status
        super().__init__(f'camera_http_{status}')

class RequestTimeout(ValueError):
    """Transport timeout while awaiting the response; execution remains unknown."""
    def __init__(self, *, reset=False):
        self.evidence={'stage':'awaiting_response'}
        super().__init__('camera_connection_reset' if reset else 'camera_timeout')

def request_record(db,ident,*,binding=None):
    row=db.execute('SELECT binding_sha256,context_sha256 FROM capture_request_timeouts WHERE attempt_id=?',(ident,)).fetchone()
    if not row:raise ValueError('request_timeout_evidence_missing')
    if binding is None:binding=continuation_binding(db,ident)
    if row[0]!=binding_digest(binding):raise ValueError('request_timeout_binding_changed')
    evidence={'stage':'awaiting_response'}
    if binding['attempt'][6]=='camera_connection_reset':
        evidence['transport_error']='connection_reset'
    return evidence,row[1]

def http_table_exists(db):
    return db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='capture_http_responses'").fetchone() is not None

def http_response(db,ident):
    # Read-only inspection of an older rollback ledger does not run migrations.
    if http_table_exists(db):
        return db.execute('SELECT status,binding_sha256,context_sha256 FROM capture_http_responses WHERE attempt_id=?',(ident,)).fetchone()

def recoverable_timeout(db):
    # Only a newly typed, durably committed timeout may rearm after restart.
    accepted=accepted_continuations(db)
    unknown=[r[0] for r in db.execute("SELECT a.attempt_id FROM continuous_capture_attempts a LEFT JOIN continuous_capture_outcomes o USING(attempt_id) WHERE o.attempt_id IS NULL OR o.outcome='unknown'") if r[0] not in accepted]
    if len(unknown)!=1:return None
    ident=unknown[0]
    request = db.execute('SELECT 1 FROM capture_request_timeouts WHERE attempt_id=?',(ident,)).fetchone()
    body = db.execute('SELECT 1 FROM capture_transfer_timeouts WHERE attempt_id=?',(ident,)).fetchone()
    # Exactly one typed record is required. Never promote an old string error,
    # pending request, or conflicting evidence into permission to continue.
    interrupted = db.execute('SELECT 1 FROM capture_interruptions WHERE attempt_id=?',(ident,)).fetchone()
    response=http_response(db,ident)
    if sum(map(bool,(request,body,interrupted,response))) != 1:return None
    transfer_record(db,ident)
    failure=continuation_binding(db,ident)['failure_boundary'][0]
    # A later hard fault must not be cleared by restarting the app. Only the
    # passive readiness transport outage handled by recovery may follow it.
    if db.execute("SELECT 1 FROM failures WHERE rowid>? AND error!='camera_connection_failed'",(failure,)).fetchone():return None
    return ident


class BodyTimeout(ValueError):
    """Only a timed-out JPEG body with complete, validated response metadata."""
    def __init__(self,evidence, *, reset=False):
        validate_transfer_evidence(evidence)
        self.evidence=dict(evidence)
        super().__init__('camera_connection_reset' if reset else 'camera_timeout')

def validate_transfer_evidence(value):
    if isinstance(value,dict) and value.get('stage')=='compact_body':
        fields = {'stage','expected_bytes','received_bytes','expected_sha256'}
        if (set(value) not in (fields, fields | {'original_retained'}) or
                ('original_retained' in value and value['original_retained'] is not True) or
                type(value['expected_bytes']) is not int or not 5<=value['expected_bytes']<=32768 or
                type(value['received_bytes']) is not int or not 0<=value['received_bytes']<value['expected_bytes'] or
                not isinstance(value['expected_sha256'],str) or not re.fullmatch('[0-9a-f]{64}',value['expected_sha256'])):
            raise ValueError('transfer_evidence_invalid')
        return
    fields={'stage','expected_bytes','received_bytes','frame_id','captured_at','expected_sha256','clock_id','monotonic_us'}
    if not isinstance(value,dict) or set(value)!=fields or value['stage']!='jpeg_body':raise ValueError('transfer_evidence_invalid')
    if (type(value['expected_bytes']) is not int or not 4<=value['expected_bytes']<=4*1024*1024
            or type(value['received_bytes']) is not int or not 0<=value['received_bytes']<value['expected_bytes']):raise ValueError('transfer_evidence_invalid')
    for key in ('frame_id','clock_id'):
        if not isinstance(value[key],str) or not re.fullmatch(r'[A-Za-z0-9_.-]{1,128}',value[key]):raise ValueError('transfer_evidence_invalid')
    if not isinstance(value['expected_sha256'],str) or not re.fullmatch('[0-9a-f]{64}',value['expected_sha256']):raise ValueError('transfer_evidence_invalid')
    if type(value['monotonic_us']) is not int or not 0<=value['monotonic_us']<=9223372036854775807:raise ValueError('transfer_evidence_invalid')
    try:
        if not isinstance(value['captured_at'],str) or len(value['captured_at'])>64:raise ValueError()
        stamp=datetime.fromisoformat(value['captured_at'].replace('Z','+00:00'))
        if stamp.tzinfo is None or stamp.year<2020:raise ValueError()
    except (TypeError,ValueError):raise ValueError('transfer_evidence_invalid') from None

def transfer_record(db,ident,*,saved=None):
    response=http_response(db,ident)
    if response:
        status,binding,context=response
        if saved is None:saved=continuation_binding(db,ident)
        if status not in TRANSIENT_HTTP or saved['attempt'][6]!=f'camera_http_{status}' or binding_digest(saved)!=binding:
            raise ValueError('http_response_binding_changed')
        return {'stage':'http_response','status':status},context
    row=db.execute('SELECT evidence_json,binding_sha256,context_sha256 FROM capture_transfer_timeouts WHERE attempt_id=?',(ident,)).fetchone()
    if not row:
        interrupted=db.execute('SELECT binding_sha256,context_sha256 FROM capture_interruptions WHERE attempt_id=?',(ident,)).fetchone()
        if interrupted:
            if saved is None:saved=continuation_binding(db,ident)
            if interrupted[0]!=binding_digest(saved):raise ValueError('interrupted_capture_binding_changed')
            return {'stage':'interrupted_capture'},interrupted[1]
        return request_record(db,ident,binding=saved)
    try:evidence=json.loads(row[0]);validate_transfer_evidence(evidence)
    except (TypeError,ValueError):raise ValueError('transfer_evidence_invalid') from None
    binding=continuation_binding(db,ident) if saved is None else saved
    if row[1]!=binding_digest(binding):raise ValueError('transfer_binding_changed')
    if binding['attempt'][6]=='camera_connection_reset':
        evidence['transport_error']='connection_reset'
    return evidence,row[2]

def transfer_review(db,first,context,ident,*,atomic=False):
    evidence,context_hash=transfer_record(db,ident)
    if digest(context)!=context_hash:raise ValueError('transfer_context_changed')
    review=continuation_review(db,first,context,atomic=atomic)
    if review['attempt_id']!=ident:raise ValueError('transfer_attempt_changed')
    return review

class FreshnessRejected(ValueError):
    """Only constructed after the exact acknowledged firmware HTTP 503 body."""
    def __init__(self):super().__init__(FRESHNESS)

BUSY_REBOOT_GRACE_SECONDS = 60

def record_busy_probe(db, after, at, error):
    """Record passive replies on one boundary, without inferring why the camera is busy."""
    last_attempt = db.execute('SELECT COALESCE(MAX(rowid),0) FROM continuous_capture_attempts').fetchone()[0]
    prior = db.execute('SELECT p.failure_id,p.last_busy_at FROM capture_busy_periods p '
                       'JOIN capture_failure_boundaries b USING(failure_id) '
                       'WHERE p.failure_id=(SELECT MAX(rowid) FROM failures) AND b.after_event_id=? '
                       'AND p.last_attempt_rowid=?',(after,last_attempt)).fetchone()
    if error=='camera_connection_failed':
        if not prior:
            return False
        elapsed = (datetime.fromisoformat(at)-datetime.fromisoformat(prior[1])).total_seconds()
        if not 0 <= elapsed <= BUSY_REBOOT_GRACE_SECONDS:
            return False
        db.execute('UPDATE capture_busy_periods SET unreachable_probes=unreachable_probes+1,last_probe_at=? '
                   'WHERE failure_id=?',(at,prior[0]))
    elif prior:
        db.execute('UPDATE capture_busy_periods SET busy_probes=busy_probes+1,last_busy_at=?,last_probe_at=? '
                   'WHERE failure_id=?',(at,at,prior[0]))
    else:
        # A new photo, capture intent, or different failure ends the previous period.
        ident = db.execute('INSERT INTO failures VALUES(?,?)',(at,error)).lastrowid
        db.execute('INSERT INTO capture_failure_boundaries VALUES(?,?,?,?)',(ident,after,error,'unknown'))
        db.execute('INSERT INTO capture_busy_periods VALUES(?,?,?,?,1,0)',(ident,last_attempt,at,at))
    return True

def initialize(db):
    db.execute('CREATE TABLE IF NOT EXISTS capture_busy_periods('
               'failure_id INTEGER PRIMARY KEY, last_attempt_rowid INTEGER NOT NULL, '
               'last_busy_at TEXT NOT NULL, last_probe_at TEXT NOT NULL, busy_probes INTEGER NOT NULL CHECK(busy_probes>=1),'
               'unreachable_probes INTEGER NOT NULL CHECK(unreachable_probes>=0))')
    db.execute('CREATE TABLE IF NOT EXISTS capture_http_responses(attempt_id TEXT PRIMARY KEY,status INTEGER NOT NULL,binding_sha256 TEXT NOT NULL,context_sha256 TEXT NOT NULL,FOREIGN KEY(attempt_id) REFERENCES continuous_capture_attempts(attempt_id))')
    db.execute('CREATE TABLE IF NOT EXISTS capture_failure_boundaries(failure_id INTEGER PRIMARY KEY,after_event_id INTEGER NOT NULL,error TEXT NOT NULL,outcome TEXT NOT NULL)')
    db.execute('CREATE TABLE IF NOT EXISTS continuous_capture_attempts(attempt_id TEXT PRIMARY KEY,first_event INTEGER NOT NULL,after_event_id INTEGER NOT NULL,started_at TEXT NOT NULL)')
    db.execute('CREATE TABLE IF NOT EXISTS continuous_capture_outcomes(attempt_id TEXT PRIMARY KEY,outcome TEXT NOT NULL,event_id INTEGER,error TEXT,finished_at TEXT NOT NULL,FOREIGN KEY(attempt_id) REFERENCES continuous_capture_attempts(attempt_id))')
    db.execute("CREATE INDEX IF NOT EXISTS capture_exception_outcomes ON continuous_capture_outcomes(outcome,attempt_id) WHERE outcome='unknown' OR outcome='rejected'")
    db.execute('CREATE INDEX IF NOT EXISTS capture_boundaries_after_event ON capture_failure_boundaries(after_event_id)')
    db.execute('CREATE TABLE IF NOT EXISTS capture_continuations(attempt_id TEXT PRIMARY KEY,binding_sha256 TEXT NOT NULL,review_json TEXT NOT NULL,readiness_json TEXT NOT NULL,approval_reference TEXT NOT NULL,accepted_at TEXT NOT NULL,FOREIGN KEY(attempt_id) REFERENCES continuous_capture_attempts(attempt_id))')
    db.execute('CREATE TABLE IF NOT EXISTS storage_continuations(attempt_id TEXT PRIMARY KEY,binding_sha256 TEXT NOT NULL,review_json TEXT NOT NULL,readiness_json TEXT NOT NULL,approval_reference TEXT NOT NULL,accepted_at TEXT NOT NULL,FOREIGN KEY(attempt_id) REFERENCES continuous_capture_attempts(attempt_id))')
    db.execute('CREATE TABLE IF NOT EXISTS capture_request_timeouts(attempt_id TEXT PRIMARY KEY,binding_sha256 TEXT NOT NULL,context_sha256 TEXT NOT NULL,FOREIGN KEY(attempt_id) REFERENCES continuous_capture_attempts(attempt_id))')
    db.execute('CREATE TABLE IF NOT EXISTS capture_transfer_timeouts(attempt_id TEXT PRIMARY KEY,evidence_json TEXT NOT NULL,binding_sha256 TEXT NOT NULL,context_sha256 TEXT NOT NULL,FOREIGN KEY(attempt_id) REFERENCES continuous_capture_attempts(attempt_id))')
    db.execute('CREATE TABLE IF NOT EXISTS compact_replay_failures(attempt_id TEXT PRIMARY KEY REFERENCES capture_transfer_timeouts(attempt_id),reason TEXT NOT NULL,offset INTEGER NOT NULL,requests INTEGER NOT NULL)')
    db.execute('CREATE TABLE IF NOT EXISTS capture_interruptions(attempt_id TEXT PRIMARY KEY,binding_sha256 TEXT NOT NULL,context_sha256 TEXT NOT NULL,FOREIGN KEY(attempt_id) REFERENCES continuous_capture_attempts(attempt_id))')
    for action in ('UPDATE','DELETE'):
        db.execute("CREATE TRIGGER IF NOT EXISTS capture_interruptions_no_"+action.lower()+" BEFORE "+action+" ON capture_interruptions BEGIN SELECT RAISE(ABORT,'capture_interruption_immutable'); END")
        db.execute("CREATE TRIGGER IF NOT EXISTS capture_request_timeouts_no_"+action.lower()+" BEFORE "+action+" ON capture_request_timeouts BEGIN SELECT RAISE(ABORT,'capture_request_timeout_immutable'); END")
        db.execute("CREATE TRIGGER IF NOT EXISTS capture_continuations_no_"+action.lower()+" BEFORE "+action+" ON capture_continuations BEGIN SELECT RAISE(ABORT,'capture_continuation_immutable'); END")
        db.execute("CREATE TRIGGER IF NOT EXISTS storage_continuations_no_"+action.lower()+" BEFORE "+action+" ON storage_continuations BEGIN SELECT RAISE(ABORT,'capture_continuation_immutable'); END")
        db.execute("CREATE TRIGGER IF NOT EXISTS capture_transfer_timeouts_no_"+action.lower()+" BEFORE "+action+" ON capture_transfer_timeouts BEGIN SELECT RAISE(ABORT,'capture_transfer_timeout_immutable'); END")
    db.execute('CREATE TABLE IF NOT EXISTS capture_admission_clock('
               'id INTEGER PRIMARY KEY CHECK(id=1), revision INTEGER NOT NULL, stamp BLOB NOT NULL)')
    db.execute('INSERT OR IGNORE INTO capture_admission_clock VALUES(1,0,randomblob(16))')
    for sql in ADMISSION_TRIGGERS.values():
        db.execute(sql.replace('CREATE TRIGGER ', 'CREATE TRIGGER IF NOT EXISTS ', 1))


# Every table read by the approval and unmatched-intent checks participates,
# including changes made by a different SQLite connection or an older writer.
ADMISSION_TABLES = ('continuous_capture_attempts', 'continuous_capture_outcomes',
                    'capture_continuations', 'storage_continuations', 'capture_failure_boundaries',
                    'failures', 'capture_http_responses', 'capture_request_timeouts',
                    'capture_transfer_timeouts', 'capture_interruptions')
ADMISSION_TRIGGERS = {}
for _table in ADMISSION_TABLES:
    for _action in ('INSERT', 'UPDATE', 'DELETE'):
        _name = f'admission_clock_{_table}_{_action.lower()}'
        ADMISSION_TRIGGERS[_name] = (f'CREATE TRIGGER {_name} AFTER {_action} ON {_table} BEGIN '
                                     'UPDATE capture_admission_clock SET revision=revision+1, '
                                     'stamp=randomblob(16) WHERE id=1; END')


class AdmissionHistory:
    """A process-local proof of validated history. SQLite owns its invalidation."""
    def __init__(self):
        self.schema = None
        self.enabled = False
        self.checked = self.inflight = None
        self.accepted = frozenset()

    def clock(self, db):
        schema = db.execute('PRAGMA main.schema_version').fetchone()[0]
        if schema != self.schema:
            self.checked = self.inflight = None
            installed = dict(db.execute("SELECT name,sql FROM main.sqlite_schema "
                                        "WHERE type='trigger' AND name GLOB 'admission_clock_*'"))
            self.enabled = installed == ADMISSION_TRIGGERS
            self.schema = schema
        if self.enabled and db.execute('PRAGMA temp.schema_version').fetchone()[0] == 0:
            return db.execute('SELECT revision,stamp FROM main.capture_admission_clock WHERE id=1').fetchone()
        return None

    def inserted(self, db, ident):
        previous = self.checked
        current = self.clock(db)
        self.inflight = None
        if previous and previous == self.checked and current and current[0] == previous[0]+1:
            self.inflight = (ident,current)
        self.checked = None

    def completed(self, db, prior):
        current = self.clock(db)
        # Only carry a proof past our own bound intent and committed outcome.
        # Extra trigger writes, exceptions and transaction rollbacks force a recheck.
        self.checked = current if prior and current and current[0] == prior[0]+1 else None
        self.inflight = None

def boundary(db,event):
    rows=db.execute('SELECT b.failure_id,b.error,b.outcome,f.error FROM capture_failure_boundaries b LEFT JOIN failures f ON f.rowid=b.failure_id WHERE b.after_event_id=? ORDER BY b.failure_id',(event-1,)).fetchall()
    for ident,error,outcome,actual in rows:
        if error!=actual or outcome not in ('rejected','unknown'):raise ValueError('capture_failure_boundary_invalid')
    return bool(rows)

def publication_blocked(db,event,active_attempt=None):
    # A normal in-process capture does not invalidate the previous bounded-age
    # publication. The ephemeral identity is lost on a crash, so its unmatched
    # durable intent blocks publication after restart, before a new POST.
    return boundary(db,event+1) or unresolved(db,active_attempt)

def snapshot(db,first):
    reason,count=readiness(db,first)
    consecutive,_=rejection_streak(db,first)
    lifetime=db.execute("SELECT COUNT(*) FROM continuous_capture_outcomes WHERE outcome='rejected'").fetchone()[0]
    rows=db.execute('SELECT a.attempt_id,a.after_event_id,a.started_at,o.outcome,o.event_id,o.error,o.finished_at FROM continuous_capture_attempts a LEFT JOIN continuous_capture_outcomes o USING(attempt_id) WHERE a.first_event=? ORDER BY a.rowid DESC LIMIT 10',(first,)).fetchall()
    total=db.execute('SELECT COUNT(*) FROM continuous_capture_attempts WHERE first_event=?',(first,)).fetchone()[0]
    names=('attempt_id','after_event_id','started_at','outcome','event_id','error','finished_at')
    failed=db.execute('SELECT COUNT(*) FROM failures').fetchone()[0]
    last=db.execute('SELECT received_at,error FROM failures ORDER BY rowid DESC LIMIT 1').fetchone()
    busy = None
    if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='capture_busy_periods'").fetchone():
        row = db.execute('SELECT b.after_event_id,f.received_at,p.last_busy_at,p.last_probe_at,p.busy_probes,p.unreachable_probes '
                         'FROM capture_busy_periods p '
                         'JOIN capture_failure_boundaries b USING(failure_id) JOIN failures f ON f.rowid=p.failure_id '
                         'ORDER BY p.failure_id DESC LIMIT 1').fetchone()
        if row:
            busy = dict(zip(('after_event_id','first_seen_at','last_busy_at','last_probe_at','busy_probes','unreachable_probes'),row))
    transfer=db.execute('SELECT attempt_id FROM capture_transfer_timeouts ORDER BY rowid DESC LIMIT 1').fetchone()
    transfer_summary=None
    if transfer:
        evidence,_=transfer_record(db,transfer[0])
        transfer_summary={'attempt_id':transfer[0],'evidence':evidence,
                          'gap_accepted':transfer[0] in accepted_continuations(db)}
        if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='compact_replay_failures'").fetchone():
            replay=db.execute('SELECT reason,offset,requests FROM compact_replay_failures WHERE attempt_id=?',transfer).fetchone()
            if replay:
                transfer_summary['replay']=dict(zip(('reason','offset','requests'),replay))
    return {'first_event':first,'maximum_rejections':MAX_REJECTIONS,'rejections':count,
            'rejection_policy':'consecutive_acknowledged','consecutive_rejections':consecutive,'lifetime_rejections':lifetime,
            'hold_reason':reason,'attempt_count':total,'failure_count':failed,'last_failure':dict(zip(('at','error'),last)) if last else None,'recent_attempts':[dict(zip(names,r)) for r in reversed(rows)],
            'accepted_unknown_gaps':len(accepted_continuations(db)),'last_transfer_timeout':transfer_summary,
            'last_busy_period':busy}

def rejection_streak(db,first,accepted=None):
    # Intent order is durable and independent of wall-clock adjustments. Read at
    # most the limit: three rejections hold even if an older success exists.
    # Across all contexts: changing a floor must never replenish this allowance.
    accepted=accepted_continuations(db) if accepted is None else accepted
    rows=db.execute('SELECT a.after_event_id,o.outcome,o.event_id,o.error,a.attempt_id '
                    'FROM continuous_capture_attempts a LEFT JOIN continuous_capture_outcomes o USING(attempt_id) '
                    'ORDER BY a.rowid DESC')
    count=0
    for after,outcome,event,error,ident in rows:
        # Explicit acceptance preserves the unknown outcome and does not replenish
        # the rejection allowance. Only a real committed event resets the streak.
        if outcome=='unknown' and ident in accepted:continue
        if outcome=='committed':
            # A label alone must not replenish the allowance. Require the same
            # event binding that finish_transaction enforces for real commits.
            if type(event) is not int or event!=after+1 or error is not None or not db.execute(
                    'SELECT 1 FROM capture_events WHERE event_id=?',(event,)).fetchone():
                return count,'capture_recovery_ledger_invalid'
            return count,None
        if outcome=='rejected' and event is None and error==FRESHNESS:
            count+=1
            if count>=MAX_REJECTIONS:return count,None
        else:
            return count,'capture_recovery_ledger_invalid'
    return count,None

def admission_reason(db,first,phases=None,history=None):
    started=time.monotonic()
    current=history.clock(db) if history is not None else None
    reused=current is not None and current==history.checked
    accepted=history.accepted if reused else accepted_continuations(db)
    if phases is not None:
        phases['approval_validation_s']=round(time.monotonic()-started,4)
        phases['validated_history_reused']=reused
    if not reused and unresolved(db,accepted=accepted,phases=phases):
        return 'unknown_capture_outcome'
    if current is not None and not reused:
        history.checked=current
        history.accepted=frozenset(accepted)
    started=time.monotonic()
    consecutive,invalid=rejection_streak(db,first,accepted)
    if phases is not None:
        phases['rejection_streak_s']=round(time.monotonic()-started,4)
    return invalid or ('freshness_recovery_exhausted' if consecutive>=MAX_REJECTIONS else None)

def readiness(db,first,history=None):
    reason=admission_reason(db,first,history=history)
    count=db.execute("SELECT COUNT(*) FROM continuous_capture_attempts a JOIN continuous_capture_outcomes o USING(attempt_id) WHERE a.first_event=? AND o.outcome='rejected'",(first,)).fetchone()[0]
    return reason,count

def record_schedule_gap(db, after, stamp, error):
    ident=db.execute('INSERT INTO failures VALUES(?,?)',(stamp,error)).lastrowid
    db.execute('INSERT INTO capture_failure_boundaries VALUES(?,?,?,?)',(ident,after,error,'unknown'))


def record_startup_gap(db, after, interval):
    # Compare server receipt times. Only a previous committed scheduled photo
    # can establish the start of this outage. An existing boundary covers it.
    row=db.execute('SELECT f.received_at FROM capture_events e JOIN frames f USING(camera,frame_id) '
                   'JOIN continuous_capture_outcomes o ON o.event_id=e.event_id AND o.outcome=\'committed\' '
                   'WHERE e.event_id=? AND NOT EXISTS (SELECT 1 FROM capture_failure_boundaries WHERE after_event_id=?)',
                   (after,after)).fetchone()
    if row:
        stamp=datetime.now(timezone.utc)
        if (stamp-datetime.fromisoformat(row[0])).total_seconds()>=max(660,2*interval):
            record_schedule_gap(db,after,stamp.isoformat(),'capture_schedule_interrupted')


def begin(store,first,phases=None,*,startup_interval=None):
    started=time.monotonic()
    with store.lock:
        locked=time.monotonic()
        with store.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            writer=time.monotonic()
            reason=admission_reason(db,first,phases,store.admission)
            if reason:raise ValueError(reason)
            checked=time.monotonic()
            after=db.execute('SELECT COALESCE(MAX(event_id),0) FROM capture_events').fetchone()[0]
            if startup_interval is not None and after:
                record_startup_gap(db,after,startup_interval)
            ident=uuid.uuid4().hex
            db.execute('INSERT INTO continuous_capture_attempts VALUES(?,?,?,?)',(ident,first,after,datetime.now(timezone.utc).isoformat()))
            store.admission.inserted(db,ident)
            store.active_capture_attempt=ident
    if phases is not None:
        phases.update(store_lock_wait_s=round(locked-started,3),sqlite_writer_wait_s=round(writer-locked,3),
                      ledger_checks_s=round(checked-writer,3),intent_write_commit_s=round(time.monotonic()-checked,3))
    return ident,after

def finish(store,ident,outcome,event=None,error=None):
    with store.lock,store.connect() as db:
        db.execute('BEGIN IMMEDIATE')
        history=store.admission
        before=history.clock(db)
        expected=before is not None and history.inflight==(ident,before)
        finish_transaction(db,ident,outcome,event,error)
        history.completed(db,before if expected and outcome=='committed' else None)

def finish_transaction(db,ident,outcome,event=None,error=None):
    if outcome not in ('committed','rejected','unknown'):raise ValueError('capture_outcome_invalid')
    row=db.execute('SELECT after_event_id FROM continuous_capture_attempts WHERE attempt_id=?',(ident,)).fetchone()
    if not row:raise ValueError('capture_attempt_missing')
    if outcome=='committed':
        if type(event) is not int or event!=row[0]+1 or error is not None or not db.execute('SELECT 1 FROM capture_events WHERE event_id=?',(event,)).fetchone():raise ValueError('capture_commit_binding_invalid')
    elif event is not None or not isinstance(error,str) or not error:raise ValueError('capture_failure_binding_invalid')
    if outcome=='rejected':
        if error!=FRESHNESS or db.execute('SELECT COALESCE(MAX(event_id),0) FROM capture_events').fetchone()[0]!=row[0]:raise ValueError('capture_rejection_binding_invalid')
    db.execute('INSERT INTO continuous_capture_outcomes VALUES(?,?,?,?,?)',(ident,outcome,event,error,datetime.now(timezone.utc).isoformat()))


def canonical(value):
    return json.dumps(value,sort_keys=True,separators=(',',':'),allow_nan=False)


def digest(value):return hashlib.sha256(canonical(value).encode()).hexdigest()


@lru_cache(maxsize=1024)
def _binding_digest(attempt, boundary):
    return digest({'attempt':attempt, 'failure_boundary':boundary})


def binding_digest(binding):
    return _binding_digest(binding['attempt'], binding['failure_boundary'])


@lru_cache(maxsize=1024)
def _review_context(ident,binding,review,ready,approval,at):
    # A full validation reads the current bindings and transfer evidence.
    # Memoize only the parts derived from these exact document values.
    from camera_status import validate
    saved=json.loads(review)
    if (validate(json.loads(ready))['state']!='ready' or saved['attempt_id']!=ident
            or saved['binding_sha256']!=binding or not approval or datetime.fromisoformat(at).tzinfo is None):
        raise ValueError('capture_continuation_invalid')
    if approval in (TRANSFER_POLICY,REQUEST_POLICY,INTERRUPTION_POLICY,RESET_POLICY,HTTP_POLICY):
        return saved['context_sha256']


def continuation_binding(db,ident):
    row=db.execute('SELECT a.attempt_id,a.first_event,a.after_event_id,a.started_at,o.outcome,o.event_id,o.error,o.finished_at FROM continuous_capture_attempts a JOIN continuous_capture_outcomes o USING(attempt_id) WHERE a.attempt_id=?',(ident,)).fetchone()
    if (not row or row[4:6]!=('unknown',None) or
            row[6] not in ('camera_timeout','camera_busy','storage_low_space','capture_interrupted','camera_connection_reset','ConnectionResetError','camera_http_error')
            and row[6] not in TRANSIENT_ERRORS):
        raise ValueError('continuation_requires_terminal_timeout')
    try:
        start,end=(datetime.fromisoformat(row[i]) for i in (3,7))
        if start.tzinfo is None or end.tzinfo is None or end<start:raise ValueError()
    except (TypeError,ValueError):raise ValueError('continuation_invalid_timestamps') from None
    boundaries=[]
    for b in db.execute('SELECT b.failure_id,b.after_event_id,b.error,b.outcome,f.received_at,f.error FROM capture_failure_boundaries b JOIN failures f ON f.rowid=b.failure_id WHERE b.after_event_id=? AND b.error=? AND b.outcome=?',(row[2],row[6],row[4])):
        try:stamp=datetime.fromisoformat(b[4])
        except (ValueError,TypeError):raise ValueError('continuation_invalid_timestamps') from None
        if stamp.tzinfo is not None and start<=stamp<=end and b[2]==b[5]:boundaries.append(b)
    if len(boundaries)!=1:raise ValueError('continuation_failure_binding_invalid')
    return {'attempt':row,'failure_boundary':boundaries[0]}


def accepted_continuations(db):
    result=set()
    for ident,binding,review,ready,approval,at in db.execute('SELECT * FROM capture_continuations UNION ALL SELECT * FROM storage_continuations'):
        try:
            if ident in result:raise ValueError()
            context=_review_context(ident,binding,review,ready,approval,at)
            saved=continuation_binding(db,ident)
            if binding!=binding_digest(saved):raise ValueError()
            if approval in (TRANSFER_POLICY,REQUEST_POLICY,INTERRUPTION_POLICY,RESET_POLICY,HTTP_POLICY):
                evidence,context_hash=transfer_record(db,ident,saved=saved)
                if approval!=transfer_policy_for(evidence):raise ValueError()
                if context!=context_hash:raise ValueError()
        except (KeyError,TypeError,ValueError):raise ValueError('capture_continuation_invalid') from None
        result.add(ident)
    return result


def unresolved(db,active_attempt=None,*,accepted=None,phases=None):
    accepted=accepted_continuations(db) if accepted is None else accepted
    # Merge both ordered primary-key indexes. An unmatched intent can be anywhere
    # in history, including before a later success or in another recovery context.
    started=time.monotonic()
    pending=db.execute('SELECT attempt_id FROM continuous_capture_attempts EXCEPT '
                       'SELECT attempt_id FROM continuous_capture_outcomes WHERE attempt_id IS NOT NULL ORDER BY 1')
    blocked=any(ident!=active_attempt for ident, in pending)
    if phases is not None:
        phases['pending_intents_s']=round(time.monotonic()-started,4)
    if blocked:
        return True
    started=time.monotonic()
    unknown=db.execute("SELECT o.attempt_id FROM continuous_capture_outcomes o JOIN continuous_capture_attempts a "
                       "USING(attempt_id) WHERE o.outcome='unknown'")
    blocked=any(ident not in accepted for ident, in unknown)
    if phases is not None:
        phases['unknown_outcomes_s']=round(time.monotonic()-started,4)
    return blocked


def continuation_record(db,ident):
    if not isinstance(ident,str) or not re.fullmatch(r'[0-9a-f]{32}',ident):raise ValueError('continuation_attempt_id_invalid')
    # Validate all saved permissions before reporting one as accepted.
    accepted=accepted_continuations(db)
    if ident not in accepted:return {'state':'not_accepted','attempt_id':ident}
    binding,review,ready,approval,at=db.execute('SELECT binding_sha256,review_json,readiness_json,approval_reference,accepted_at FROM (SELECT * FROM capture_continuations UNION ALL SELECT * FROM storage_continuations) WHERE attempt_id=?',(ident,)).fetchone()
    result={'state':'gap_accepted','attempt_id':ident,'binding_sha256':binding,
            'review_sha256':json.loads(review)['review_sha256'],'approval_reference':approval,
            'accepted_at':at,'unknown_outcome_preserved':True,'gap_delta':None}
    if approval in (REQUEST_POLICY,TRANSFER_POLICY):
        from compact_capture import recovered_request_original
        original=recovered_request_original(db,ident)
        if original:result['recovered_original']=original
    return result


def continuation_review(db,first,context,*,atomic=False):
    """Read all capture ledger metadata; no camera I/O and no database writes.

    A review describes acceptance of an unknown historical gap, never evidence
    of successful capture. The subsequent POST must match this exact snapshot.
    """
    accepted=accepted_continuations(db)
    rows=db.execute('SELECT a.attempt_id,a.first_event,a.after_event_id,o.outcome,o.event_id,o.error FROM continuous_capture_attempts a LEFT JOIN continuous_capture_outcomes o USING(attempt_id) ORDER BY a.rowid').fetchall()
    if db.execute('SELECT 1 FROM continuous_capture_outcomes o LEFT JOIN continuous_capture_attempts a USING(attempt_id) WHERE a.attempt_id IS NULL').fetchone():raise ValueError('capture_recovery_ledger_invalid')
    if db.execute('SELECT 1 FROM capture_events e LEFT JOIN frames f ON f.camera=e.camera AND f.frame_id=e.frame_id WHERE f.camera IS NULL').fetchone():raise ValueError('capture_recovery_ledger_invalid')
    if db.execute('SELECT 1 FROM capture_clocks c LEFT JOIN frames f ON f.camera=c.camera AND f.frame_id=c.frame_id WHERE f.camera IS NULL').fetchone():raise ValueError('capture_recovery_ledger_invalid')
    if db.execute('SELECT 1 FROM capture_failure_boundaries b LEFT JOIN failures f ON f.rowid=b.failure_id WHERE f.rowid IS NULL OR b.error!=f.error OR b.outcome NOT IN (\'rejected\',\'unknown\')').fetchone():raise ValueError('capture_recovery_ledger_invalid')
    # One snapshot-local lookup replaces a SQL round trip per historical POST.
    # Rebuild on every review: never cache across transactions or readiness I/O.
    event_ids={row[0] for row in db.execute("SELECT event_id FROM capture_events")}
    unknown=[]
    for ident,floor,after,outcome,event,error in rows:
        if type(floor) is not int or floor<1 or type(after) is not int or after<0:raise ValueError('capture_recovery_ledger_invalid')
        if outcome is None:raise ValueError('continuation_pending_attempt')
        if outcome=='committed':
            if type(event) is not int or event!=after+1 or error is not None or event not in event_ids:raise ValueError('capture_recovery_ledger_invalid')
        elif outcome=='rejected':
            if event is not None or error!=FRESHNESS:raise ValueError('capture_recovery_ledger_invalid')
        elif outcome=='unknown':
            if event is not None or not isinstance(error,str) or not error:raise ValueError('capture_recovery_ledger_invalid')
            if ident not in accepted:unknown.append(ident)
        else:raise ValueError('capture_recovery_ledger_invalid')
    if len(unknown)!=1 or not rows or rows[-1][0]!=unknown[0]:raise ValueError('continuation_requires_one_latest_unknown')
    ident=unknown[0];binding=continuation_binding(db,ident)
    if binding['attempt'][6] in ('ConnectionResetError','camera_busy') or binding['attempt'][6].startswith('camera_http_'):
        after=binding['failure_boundary'][0]
        typed_http=http_response(db,ident)
        later=db.execute('SELECT 1 FROM failures WHERE rowid>? AND (?=0 OR error!=?) LIMIT 1',
                         (after,bool(typed_http),'camera_connection_failed')).fetchone()
        if later:raise ValueError('continuation_later_failure')
    last=db.execute('SELECT COALESCE(MAX(event_id),0) FROM capture_events').fetchone()[0]
    if last!=binding['attempt'][2]:raise ValueError('continuation_saved_event_conflict')
    count,invalid=rejection_streak(db,first,accepted|{ident})
    if invalid or count>=MAX_REJECTIONS:raise ValueError(invalid or 'freshness_recovery_exhausted')
    # Hash complete ordered metadata, including all historical contexts and prior
    # acceptances. Changes while a human reviews the action invalidate its token.
    review={'action':'accept-gap-and-continue','attempt_id':ident,'after_event_id':last,
            'first_event':first,'binding_sha256':digest(binding),
            'context_sha256':digest(context),'unknown_outcome_preserved':True,
            'gap_delta':None,'new_capture_only':True,'consecutive_rejections':count}
    if atomic:
        if not db.in_transaction:
            raise ValueError('atomic_recovery_requires_transaction')
        # The retained-original policy validates and writes under the same
        # BEGIN IMMEDIATE. No review token crosses a transaction boundary.
        review['review_scope']='same_transaction'
    else:
        hashes={}
        if http_table_exists(db) and db.execute('SELECT 1 FROM capture_http_responses LIMIT 1').fetchone():
            hashes['capture_http_responses']=digest(db.execute('SELECT rowid,* FROM capture_http_responses ORDER BY rowid').fetchall())
        for table in ('frames','capture_events','capture_clocks','failures','capture_failure_boundaries','continuous_capture_attempts','continuous_capture_outcomes','capture_continuations','storage_continuations','capture_transfer_timeouts','capture_request_timeouts','capture_interruptions'):
            hashes[table]=digest(db.execute('SELECT rowid,* FROM '+table+' ORDER BY rowid').fetchall())
        review['ledger_sha256']=digest(hashes)
    return dict(review,review_sha256=digest(review))


def accept_continuation(db,first,context,request,camera_status,*,transfer_policy=False,storage_policy=False):
    # Caller owns the collector and camera operation locks plus BEGIN IMMEDIATE.
    if not isinstance(request,dict) or set(request)!={'action','attempt_id','review_sha256','approval_reference'} or request['action']!='accept-gap-and-continue':raise ValueError('continuation_request_invalid')
    if not isinstance(request['approval_reference'],str) or not re.fullmatch(r'[A-Za-z0-9_.:-]{8,160}',request['approval_reference']):raise ValueError('continuation_approval_reference_required')
    review=None
    if request['approval_reference'] in (TRANSFER_POLICY,REQUEST_POLICY,INTERRUPTION_POLICY,RESET_POLICY,HTTP_POLICY):
        if not transfer_policy:raise ValueError('continuation_reserved_policy')
        review=transfer_review(db,first,context,request['attempt_id'])
        evidence,_=transfer_record(db,request['attempt_id'])
        if request['approval_reference']!=transfer_policy_for(evidence):raise ValueError('continuation_policy_mismatch')
    if request['approval_reference']==STORAGE_POLICY:
        if not storage_policy:raise ValueError('continuation_reserved_policy')
        review=storage_review(db,first,context,request['attempt_id'])
    from camera_status import validate
    camera_status=validate(camera_status)
    if camera_status['state']!='ready':raise ValueError('continuation_camera_not_ready')
    # The qualified review above already checked the complete ledger inside
    # this write transaction. Do not hash the same snapshot a second time.
    if review is None:review=continuation_review(db,first,context)
    if request['attempt_id']!=review['attempt_id'] or request['review_sha256']!=review['review_sha256']:raise ValueError('continuation_review_changed')
    return _record_continuation(db,review,camera_status,request['approval_reference'])

def accept_retained_original(db,first,context,ident,ready):
    """Automatic recovery under BEGIN IMMEDIATE, after a fresh readiness check."""
    from camera_status import validate
    ready=validate(ready)
    evidence,_=transfer_record(db,ident)
    if evidence.get('original_retained') is not True or ready['state']!='ready':
        raise ValueError('retained_original_not_ready')
    if recoverable_timeout(db)!=ident:
        raise ValueError('retained_original_recovery_conflict')
    review=transfer_review(db,first,context,ident,atomic=True)
    return _record_continuation(db,review,ready,transfer_policy_for(evidence))

def _record_continuation(db,review,camera_status,approval_reference):
    table='storage_continuations' if continuation_binding(db,review['attempt_id'])['attempt'][6]=='storage_low_space' else 'capture_continuations'
    db.execute('INSERT INTO '+table+' VALUES(?,?,?,?,?,?)',(review['attempt_id'],review['binding_sha256'],canonical(review),canonical(camera_status),approval_reference,datetime.now(timezone.utc).isoformat()))
    return {'state':'gap_accepted','attempt_id':review['attempt_id'],'review_sha256':review['review_sha256'],'unknown_outcome_preserved':True,'gap_delta':None}


def storage_review(db,first,context,ident):
    review=continuation_review(db,first,context)
    binding=continuation_binding(db,ident)
    if review['attempt_id']!=ident or binding['attempt'][6]!='storage_low_space':
        raise ValueError('storage_recovery_not_qualified')
    # Later failures must not be swallowed by accepting this storage boundary.
    last=db.execute('SELECT MAX(rowid) FROM failures').fetchone()[0]
    if last!=binding['failure_boundary'][0]:raise ValueError('storage_recovery_later_failure')
    return review


def recoverable_storage(db):
    accepted=accepted_continuations(db)
    rows=[r for r in db.execute("SELECT a.attempt_id,o.outcome,o.error FROM continuous_capture_attempts a LEFT JOIN continuous_capture_outcomes o USING(attempt_id) WHERE o.attempt_id IS NULL OR o.outcome='unknown'") if r[0] not in accepted]
    if len(rows)!=1 or rows[0][1:]!=('unknown','storage_low_space'):return None
    ident=rows[0][0]
    binding=continuation_binding(db,ident)
    if db.execute('SELECT MAX(rowid) FROM failures').fetchone()[0]!=binding['failure_boundary'][0]:return None
    return ident


def transfer_policy_for(evidence):
    if evidence['stage']=='http_response':return HTTP_POLICY
    if evidence.get('transport_error')=='connection_reset':return RESET_POLICY
    return {'awaiting_response':REQUEST_POLICY,'jpeg_body':TRANSFER_POLICY,'compact_body':TRANSFER_POLICY,
            'interrupted_capture':INTERRUPTION_POLICY}[evidence['stage']]


def seal_interrupted_startup(store, first, context):
    """Startup only, before any workers: append uncertainty, never infer a capture.

    Only the single latest pending intent, with no saved event after it, qualifies.
    Existing faults, conflicting rows, or a still-owned attempt remain held.
    All inserts commit together; a failure leaves the original pending intent.
    """
    if getattr(store,'active_capture_attempt',None):raise ValueError('interrupted_capture_active')
    with store.lock,store.connect() as db:
        db.execute('BEGIN IMMEDIATE')
        accepted=accepted_continuations(db)
        rows=db.execute("SELECT a.attempt_id,a.first_event,a.after_event_id,a.started_at,o.outcome FROM continuous_capture_attempts a LEFT JOIN continuous_capture_outcomes o USING(attempt_id) ORDER BY a.rowid").fetchall()
        pending=[r for r in rows if r[4] is None]
        if not pending:return None
        if len(pending)!=1 or rows[-1]!=pending[0]:raise ValueError('interrupted_capture_conflict')
        ident,floor,after,started,_=pending[0]
        # A new reading context starts at the next unsaved event on restart.
        # Keep the old intent's floor immutable; bind recovery to the current
        # context below. Arbitrary or invalid floors still cannot qualify.
        if (type(floor) is not int or type(first) is not int or not 1<=floor<=after+1
                or first not in (floor,after+1)
                or any(r[4]=='unknown' and r[0] not in accepted for r in rows)):
            raise ValueError('interrupted_capture_conflict')
        if db.execute('SELECT COALESCE(MAX(event_id),0) FROM capture_events').fetchone()[0]!=after:raise ValueError('interrupted_capture_saved_event')
        start=datetime.fromisoformat(started);end=datetime.now(timezone.utc)
        if start.tzinfo is None or start>end:raise ValueError('interrupted_capture_time')
        # Do not silently override a later fault or evidence of a terminal response.
        if any(datetime.fromisoformat(t)>=start for t, in db.execute('SELECT received_at FROM failures')):raise ValueError('interrupted_capture_later_fault')
        if any(db.execute('SELECT 1 FROM '+t+' WHERE attempt_id=?',(ident,)).fetchone() for t in ('capture_request_timeouts','capture_transfer_timeouts','capture_interruptions','capture_http_responses')):raise ValueError('interrupted_capture_conflict')
        failure=db.execute('INSERT INTO failures VALUES(?,?)',(end.isoformat(),'capture_interrupted')).lastrowid
        db.execute('INSERT INTO capture_failure_boundaries VALUES(?,?,?,?)',(failure,after,'capture_interrupted','unknown'))
        finish_transaction(db,ident,'unknown',error='capture_interrupted')
        binding=digest(continuation_binding(db,ident))
        db.execute('INSERT INTO capture_interruptions VALUES(?,?,?)',(ident,binding,digest(context)))
        # Validate the complete review before commit. Three rejections or corrupt
        # historical bindings cannot be bypassed by sealing a pending intent.
        transfer_review(db,first,context,ident)
        return ident
