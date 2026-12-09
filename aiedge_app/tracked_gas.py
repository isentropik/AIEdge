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
        if seconds <= 0 or display["event_id"] <= prior["event"]:
            return prior
        delta = level - Decimal(prior["level"])
        # Absolute motion keeps an anchor only while it can propagate every
        # intervening dial observation. A recovered register starts a new anchor.
        if (identity == prior["identity"] and seconds <= max_age
                and 0 <= delta <= seconds*Decimal(str(rate))):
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


def uninterrupted(db, source, head, segment_id):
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
    fields = ('camera', 'clock_id', 'monotonic_us', 'captured_at')
    clocks = [dict(zip(fields, row[1:5])) for row in rows]
    return all(interval(previous, current)['state'] == 'continuous' for previous,current in zip(clocks,clocks[1:]))
