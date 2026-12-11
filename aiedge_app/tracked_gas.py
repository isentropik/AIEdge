"""Count timely movement along a continuous photo-anchored meter track for HA Energy."""
import sqlite3
from datetime import datetime
from decimal import Decimal

from absolute_motion import METHOD, matches_measurement
from capture_clock import interval
from reading_format import validate


def advance(prior, track, current, now, max_age, rate):
    if not current or not track or rate is None:
        return prior
    display = track["display"]
    if track.get("needs_confirmation") or not matches_measurement(display,track["source"]):
        return prior
    return from_measurement(prior, display, now, max_age, rate)


def from_measurement(prior, display, now, max_age, rate):
    if display.get("method") != METHOD or display.get("status") != "estimated":
        return prior
    stamp = datetime.fromisoformat(display["measured_at"])
    if stamp.tzinfo is None or not 0 <= (now-stamp).total_seconds() <= max_age:
        return prior
    identity = [display[k] for k in ("anchor_event_id", "anchor_source_sha256", "anchor_measured_at")]
    level = Decimal(display["value_ft3"])
    if not level.is_finite() or level < 0:
        return prior
    total = Decimal(prior["total"]) if prior else Decimal(0)
    state = "baseline"
    if prior:
        previous_at = datetime.fromisoformat(prior["at"])
        seconds = Decimal(str((stamp-previous_at).total_seconds()))
        rebaseline = 'relative_value' in prior or prior['identity'][:1] == ['position_repair']
        if (rebaseline and seconds==0 and prior['event']==display['event_id']
                and prior['sha']==display['source_sha256']):
            # This is a register correction at an exposure already counted by Energy.
            # Start absolute tracking at that photo without losing the next delta.
            return dict(identity=identity,at=display['measured_at'],event=display['event_id'],
                        sha=display['source_sha256'],level=str(level),total=prior['total'],
                        status=prior['status'],since=prior['since'])
        if seconds <= 0 or display["event_id"] <= prior["event"]:
            return prior
        # Absolute motion keeps an anchor only while it can propagate every
        # intervening dial observation. A recovered register starts a new anchor.
        delta = level - Decimal(prior["level"]) if identity == prior["identity"] else None
        if delta is not None and seconds <= max_age and 0 <= delta <= seconds*Decimal(str(rate)):
            total += delta
            state = "tracking"
        else:
            state = "new_baseline"
    return dict(identity=identity, at=display["measured_at"], event=display["event_id"], sha=display["source_sha256"],
                level=str(level), total=str(total), status=state,
                since=prior["since"] if prior else display["measured_at"])


def payload(record):
    return dict(value_ft3=record["total"] if record["status"]!="new_baseline" else None,
                measured_at=record["at"], event_id=record["event"], since=record["since"],
                status=record["status"], coverage="supported photo intervals only")


def from_interval(prior, snapshot, now, max_age):
    """Count a uniquely supported relative interval while the absolute register is held."""
    obs = snapshot.get('_observed_energy_interval')
    if not prior or not obs or obs.get('method') != 'photo_relative_turn_count':
        return prior
    head = snapshot.get('_timing_event_id')
    frame = snapshot.get('latest') or {}
    doc = snapshot['format']
    if (obs['event_id'] != head or head <= prior['event'] or obs['source_sha256'] != frame.get('sha256')
            or obs['captured_at'] != frame.get('captured_at') or obs['format_id'] != validate(doc)[1]
            or obs['segment_id'] != snapshot.get('_publication_segment_id')):
        return prior
    at = datetime.fromisoformat(obs['captured_at'])
    start = datetime.fromisoformat(obs['last_reset'])
    previous = datetime.fromisoformat(prior['at'])
    if not start < at or at <= previous or not 0 <= (now-at).total_seconds() <= max_age:
        return prior
    identity = ['relative',obs['format_id'],obs['segment_id'],obs['anchor_event_id'],obs['last_reset']]
    if obs.get('basis') == 'committed_dial_crops':
        identity.append(obs['basis'])
    value = Decimal(str(obs['value']))
    if not Decimal(0) <= Decimal(str(obs['minimum'])) <= value <= Decimal(str(obs['maximum'])):
        return prior
    # Only the difference from an already-counted point in this interval is new.
    # A later origin can contribute from zero. An overlapping origin starts a
    # new baseline at this reading, so changing sources cannot count gas twice.
    delta = Decimal(0)
    since = at
    if identity == prior['identity']:
        delta = value - Decimal(prior['relative_value'])
        since = previous
    elif obs['anchor_event_id'] > prior['event'] and start >= previous:
        delta = value
        since = start
    elif (obs['anchor_event_id'] == prior['event'] and start == previous
          and obs.get('anchor_source_sha256') == prior['sha']):
        delta = value
        since = start
    rate = Decimal(str(doc['maximum_rate_per_second']))
    if not 0 <= delta <= Decimal(str((at-since).total_seconds())) * rate:
        return prior
    return dict(identity=identity, at=obs['captured_at'], event=head, sha=obs['source_sha256'],
                relative_value=str(value), total=str(Decimal(prior['total'])+delta),
                status='tracking', since=prior['since'])


def awaiting_accounting(snapshot, track, originals):
    """Keep the timestamped counter available while an admitted photo awaits its reading."""
    head = snapshot.get('_pending_energy_head')
    if not originals or type(head) is not int or track.get('needs_confirmation'):
        return False
    source = track['source']
    if (not matches_measurement(track['display'], source)
            or head <= source['event_id'] or source['context_id'] != originals.recognition.observation_context
            or source['format_id'] != validate(snapshot['format'])[1]):
        return False
    try:
        with originals.store.connect() as db:
            db.execute('BEGIN')
            return uninterrupted(db, source, head, snapshot.get('_publication_segment_id'))
    except (sqlite3.Error, OSError):
        return False


def at_relative_origin(snapshot, energy, originals):
    """A verified ambiguous crossing starts a new interval but adds no consumption."""
    origin = snapshot.get('_observed_energy_origin')
    if not origin or not originals or origin.get('method') != 'photo_relative_interval_origin':
        return False
    previous, source = origin['previous'], origin['source']
    segment = snapshot.get('_publication_segment_id')
    head = snapshot.get('_timing_event_id')
    frame = snapshot.get('latest') or {}
    fmt = validate(snapshot['format'])[1]
    checkpoint = previous if previous['event_id']==energy['event'] else origin.get('hold_from')
    if (not checkpoint or checkpoint['event_id'] != energy['event'] or previous['event_id']+1 != head
            or not 0 < head-energy['event'] <= 64 or source['event_id'] != head
            or checkpoint['source_sha256'] != energy['sha'] or datetime.fromisoformat(checkpoint['captured_at']) != datetime.fromisoformat(energy['at'])
            or ('level' not in energy and energy['identity'][:3] != ['relative', fmt, segment]) or origin['segment_id'] != segment
            or source['format_id'] != fmt or source['context_id'] != originals.recognition.observation_context
            or any(checkpoint[k] != source[k] or previous[k] != source[k] for k in ('context_id','format_id','camera','clock_id'))
            or (source['captured_at'],source['source_sha256']) != (frame.get('captured_at'),frame.get('sha256'))):
        return False
    try:
        with originals.store.connect() as db:
            db.execute('BEGIN')
            return uninterrupted(db, checkpoint, head, segment, end_source=source)
    except (sqlite3.Error, OSError):
        return False


def holding_relative_counter(snapshot, energy, originals):
    """Keep a measured cumulative total through an interval reset or accounting handoff."""
    origin = snapshot.get('_observed_energy_origin')
    pending = snapshot.get('_pending_energy_head')
    segment = snapshot.get('_publication_segment_id')
    document = snapshot['format']
    fmt = validate(document)[1]
    if (not originals or not (pending or origin) or 'relative_value' not in energy
            or energy['identity'][:3] != ['relative',fmt,segment]):
        return False
    context = originals.recognition.observation_context
    timed = snapshot.get('_timing_event_id')
    frame = snapshot.get('latest') or {}
    if origin:
        if origin.get('method') != 'photo_relative_interval_origin' or origin.get('segment_id') != segment:
            return False
        before, source = origin['previous'], origin['source']
        if (before['event_id'] + 1 != timed or source['event_id'] != timed
                or before['event_id'] < energy['event']
                or any(s['context_id'] != context or s['format_id'] != fmt for s in (before, source))
                or (source['captured_at'],source['source_sha256']) != (frame.get('captured_at'),frame.get('sha256'))):
            return False
    try:
        with originals.store.connect() as db:
            db.execute('BEGIN')
            head = db.execute('SELECT MAX(event_id) FROM capture_events').fetchone()[0]
            if (head is None or not 0 < head-energy['event'] <= 64 or (pending and not energy['event'] < pending <= head)
                    or (origin and timed > head)
                    or originals.store.publication_blocked(head)):
                return False
            if db.execute('SELECT 1 FROM event_recognition_bindings WHERE event_id BETWEEN ? AND ? '
                          'AND (context<>? OR pipeline<>?) LIMIT 1',
                          (energy['event'],head,context,document['pipeline_id'])).fetchone():
                return False
            rows = db.execute('SELECT e.event_id,e.camera,k.clock_id,k.monotonic_us,f.captured_at,f.sha256 '
                              'FROM capture_events e JOIN frames f USING(camera,frame_id) '
                              'JOIN capture_clocks k USING(camera,frame_id) JOIN compact_exposures c '
                              'ON c.event_id=e.event_id AND c.original_sha=f.sha256 AND c.pipeline=? '
                              'WHERE e.event_id BETWEEN ? AND ? ORDER BY e.event_id',
                              (document['pipeline_id'],energy['event'],head)).fetchall()
            if len(rows) != head-energy['event']+1 or (rows[0][4],rows[0][5]) != (energy['at'],energy['sha']):
                return False
            fields = ('event_id','camera','clock_id','monotonic_us','captured_at','source_sha256')
            if origin and any(tuple(s[k] for k in fields) != rows[s['event_id']-energy['event']] for s in (before,source)):
                return False
            checkpoint = dict(zip(fields,rows[0]),format_id=fmt)
            return uninterrupted(db,checkpoint,head,segment)
    except (sqlite3.Error, OSError, ValueError):
        return False


def uninterrupted(db, source, head, segment_id, end_source=None):
    segment = db.execute('SELECT first_event FROM consumption_active JOIN consumption_segments USING(segment_id) '
                         'WHERE segment_id=? AND format_id=?', (segment_id, source['format_id'])).fetchone()
    if not segment or segment[0] > source['event_id']:
        return False
    window = (source['event_id'], head)
    if db.execute('SELECT 1 FROM capture_failure_boundaries WHERE after_event_id BETWEEN ? AND ? '
                  'UNION ALL SELECT 1 FROM consumption_segment_links WHERE first_event > ? AND first_event <= ? LIMIT 1',
                  window + window).fetchone():
        return False
    if db.execute('SELECT MAX(event_id) FROM capture_events').fetchone()[0] != head:
        return False
    rows = db.execute('SELECT e.event_id, e.camera, k.clock_id, k.monotonic_us, f.captured_at, f.sha256 '
                      'FROM capture_events e JOIN frames f USING(camera,frame_id) '
                      'JOIN capture_clocks k USING(camera,frame_id) WHERE e.event_id BETWEEN ? AND ? '
                      'ORDER BY e.event_id', window).fetchall()
    source_keys = ('event_id','camera','clock_id','monotonic_us','captured_at','source_sha256')
    if len(rows) != head-source['event_id']+1 or rows[0] != tuple(source[k] for k in source_keys):
        return False
    if end_source and rows[-1] != tuple(end_source[k] for k in source_keys):
        return False
    fields = ('camera', 'clock_id', 'monotonic_us', 'captured_at')
    clocks = [dict(zip(fields, row[1:5])) for row in rows]
    return all(interval(previous, current)['state'] == 'continuous' for previous,current in zip(clocks,clocks[1:]))
