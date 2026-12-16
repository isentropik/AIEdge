"""Timestamped segment bounds through the last exposure showing all dials."""
from datetime import datetime, timezone
from hashlib import sha256
import json
import math
import sqlite3

from mqtt_consumption import finite
from reading_format import validate
from tracked_gas import uninterrupted


def register_interval(record, period):
    absolute = record.get('absolute') or {}
    bounds = absolute.get('bounds') or {}
    bands = bounds.get('ranges')
    if (absolute.get('unit') != 'ft3' or absolute.get('provenance') not in
            ('single_image', 'temporal_consumption_bounds') or bounds.get('state') != 'bounded'
            or bounds.get('wraps_register') is not False or not isinstance(bands, list)
            or not 1 <= len(bands) <= 256):
        return None
    pairs = [(b['lower'], b['upper']) for b in bands]
    if not all(finite(lo) and finite(hi) and 0 <= lo <= hi < period for lo,hi in pairs):
        return None
    return min(lo for lo,_ in pairs), max(hi for _,hi in pairs)


def constrained_upper(records, period):
    """Each early full image independently lower-bounds the initial register."""
    last = records[-1]
    high = last['maximum']
    start = register_interval(records[0], period)
    end = register_interval(last, period)
    if (not start or not end or records[0]['maximum'] != 0
            or start[1] + high >= period or high == 0):
        return high
    # If the register was at least A after at most U units, it began at
    # or above A - U. All observations refer to the same reset-free segment.
    floor = start[0]
    for record in records[1:-1]:
        window = register_interval(record, period)
        if window and start[1] + record['maximum'] < period:
            floor = max(floor, math.nextafter(window[0] - record['maximum'], -math.inf))
    if floor > start[1]:
        return high
    # The initial dial phase can exclude a whole revolution. Do not
    # substitute a point in the gap between its feasible intervals.
    bands = records[0]['absolute']['bounds']['ranges']
    floor = min(max(floor,b['lower']) for b in bands if b['upper'] >= floor)
    upper = math.nextafter(end[1] - floor, math.inf)
    if upper < last['minimum'] or (finite(last.get('value')) and upper < last['value']):
        return high
    return min(high, upper)


def confirmed_range(store, obs, document, max_age, now=None):
    """Return independent display evidence. Never change the meter or Energy."""
    if not store or not obs or not document or document.get('unit') != 'ft3':
        return None
    try:
        if len(document['dials']) < 2 or validate(document)[1] != obs['format_id']:
            return None
        event, segment = obs['event_id'], obs['segment_id']
        with store.connect() as db:
            db.execute('BEGIN')
            args = (segment, event)
            query = ('SELECT event_id, result_sha256 FROM consumption_accepted_full_observations '
                     'WHERE segment_id=? AND event_id<=? ORDER BY event_id ')
            latest = db.execute(query+'DESC LIMIT 1',args).fetchone()
            if not latest or not 0 <= event - latest[0] <= 64:
                return None
            head = db.execute('SELECT MAX(event_id) FROM capture_events').fetchone()[0]
            if not event <= head <= latest[0] + 64:
                return None
            current = db.execute('SELECT f.captured_at,f.sha256 FROM capture_events e JOIN frames f '
                                 'USING(camera,frame_id) WHERE event_id=?',(event,)).fetchone()
            if current != (obs['captured_at'],obs['source_sha256']):
                return None
            first = db.execute(query+'LIMIT 8',args).fetchall()
            if not first or db.execute(
                    'SELECT 1 FROM capture_failure_boundaries WHERE after_event_id BETWEEN ? AND ? '
                    'UNION ALL SELECT 1 FROM consumption_segment_links WHERE first_event > ? AND first_event <= ? LIMIT 1',
                    (first[0][0],head,first[0][0],head)).fetchone():
                return None
            records = []
            for eid, digest in [item for item in first if item[0] < latest[0]] + [latest]:
                row = db.execute(
                    'SELECT e.camera, k.clock_id,k.monotonic_us,f.captured_at,f.sha256, '
                    'CASE WHEN length(CAST(r.result AS BLOB))<=65536 THEN r.result END '
                    'FROM consumption_records r JOIN capture_events e ON e.event_id=r.event_id '
                    'JOIN frames f USING(camera,frame_id) JOIN capture_clocks k USING(camera,frame_id) '
                    'WHERE r.segment_id=? AND r.event_id=?',(segment,eid)).fetchone()
                if not row or not row[5] or sha256(row[5].encode()).hexdigest()!=digest:
                    return None
                record = json.loads(row[5])
                if (record['event_id'] != eid or record['segment_id'] != segment
                        or record['format_id'] != obs['format_id'] or record['unit'] != 'ft3'
                        or record['source_sha256'] != row[4] or record['through_captured_at'] != row[3]
                        or record['anchor_captured_at'] != obs['segment_started_at']
                        or record['observation_accepted'] is not True or record['upper_unbounded'] is not False
                        or record['observation_support']['partial'] is not False
                        or record['observation_full_anchor_event_id'] != first[0][0]
                        or record['observation_latest_full_event_id'] != eid
                        or record.get('unresolved_gap') != obs.get('unresolved_gap')
                        or not finite(record['minimum']) or not finite(record['maximum'])
                        or not 0 <= record['minimum'] <= record['maximum']):
                    return None
                records.append(record)
            stamp = datetime.fromisoformat(row[3])
            if not 0 <= ((now or datetime.now(timezone.utc))-stamp).total_seconds() < max_age:
                return None
            source = dict(event_id=eid, camera=row[0], clock_id=row[1], monotonic_us=row[2],
                          captured_at=row[3], source_sha256=row[4], format_id=obs['format_id'])
            if not uninterrupted(db, source, head, segment):
                return None
            upper = constrained_upper(records, document['dials'][0]['value_per_revolution'])
            return dict(event_id=eid, captured_at=row[3], source_sha256=row[4], segment_id=segment,
                        minimum=record['minimum'], maximum=upper)
    except (sqlite3.Error, OSError, ValueError, ArithmeticError, TypeError, KeyError, IndexError, AttributeError):
        return None

