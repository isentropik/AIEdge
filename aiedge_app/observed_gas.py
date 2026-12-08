"""Segment-relative gas from source-bound dial measurements with one supported turn count."""
from contextlib import closing
from datetime import datetime, timezone
from decimal import ROUND_CEILING, ROUND_FLOOR
import json
import sqlite3

from capture_clock import interval
from compact_capture import evidence, fine_mask, saved_result
from daily_constraints import merge, number
from event_observation_read import read_batch
from observation_support import observed_rows
from optical_daily import endpoint
from reading_bounds import feasible_ranges
from register_replay import PAGE


PARTIAL = 'consumption_partial_requires_full_anchor'
CONFLICT = 'consumption_positions_contradict_bounds'
MAX_BRANCHES = 128


def lifts(measured, outer, turn):
    """Yield each modulo lift separately, including both ends of closed intervals."""
    low, high = measured
    left, right = outer
    first = int(((left - high) / turn).to_integral_value(rounding=ROUND_CEILING))
    last = int(((right - low) / turn).to_integral_value(rounding=ROUND_FLOOR))
    if last - first >= MAX_BRANCHES:
        raise OverflowError('observed_turn_limit')
    for k in range(first, last + 1):
        yield k, max(left, low + k * turn), min(right, high + k * turn)


def seed(source, phase, options, turn, reason, relative=False):
    paths = set()
    # The fine dial supplies an origin for change even when the absolute
    # register is unknown. Its integer turn offset remains unconstrained.
    for band in options or [phase]:
        for k, lo, hi in lifts(phase, band, turn):
            paths.add((k, lo, hi, lo, hi))
    if not paths or len(paths) > MAX_BRANCHES:
        return None
    return dict(start=source, head=source, center=str(sum(phase)/2), reason=reason,
                paths=[list(map(str, p)) for p in sorted(paths)], amount=None,
                minimum='0', published_value='0', relative=relative or not options)


def prior_paths(track, options, limit, turn):
    """Translate relative origins to every absolute offset allowed by the first register fix."""
    paths = [tuple(map(number, p)) for p in track['paths']]
    if not track.get('relative') or not options:
        return paths
    aligned = set()
    for origin, first, last, left, right in paths:
        for band in options:
            for shift, _, _ in lifts((left, right + limit), band, turn):
                offset = shift * turn
                aligned.add((origin + shift, first + offset, last + offset, left + offset, right + offset))
                if len(aligned) > MAX_BRANCHES:
                    raise OverflowError('observed_turn_limit')
    return aligned


def advance(track, source, phase, options, turn, rate, reason=None):
    """Each path retains its own absolute origin, even across a dial rollover."""
    if track:
        prior = track['head']
        if (source['event_id'] != prior['event_id'] + 1
                or any(source[k] != prior[k] for k in ('format_id', 'context_id'))
                or interval(prior, source)['state'] != 'continuous'):
            reason = reason or 'observation_discontinuity'
    if not track or reason:
        return seed(source, phase, options, turn, reason or 'photo_anchor')
    limit = rate * (source['monotonic_us'] - prior['monotonic_us']) / 1000000
    paths = set()
    turns = set()
    relative = bool(track.get('relative') and not options)
    try:
        for origin, first, last, left, right in prior_paths(track, options, limit, turn):
            for k, lo, hi in lifts(phase, (left, right + limit), turn):
                for a, b in options or [(lo, hi)]:
                    bottom, top = max(a, lo), min(b, hi)
                    if bottom <= top:
                        paths.add((origin, first, last, bottom, top))
                        turns.add(k - origin)
                        if len(paths) > MAX_BRANCHES:
                            raise OverflowError('observed_turn_limit')
    except OverflowError:
        return seed(source, phase, options, turn, 'turn_work_limit')
    if not paths:
        return seed(source, phase, options, turn, 'inconsistent_observations')
    if len(turns) != 1:
        # The unknown crossing contributes nothing to the next observed interval.
        # All surviving endpoint aliases remain available for the next photo.
        ends = merge((a, b) for _, _, _, a, b in paths)
        return seed(source, phase, ends, turn, 'ambiguous_turn_count', relative=relative)
    # Endpoint error is applied once to each endpoint, independent of sample count.
    # Previously supported lower bounds still constrain the nondecreasing total.
    floor = number(track['minimum'])
    ceiling = rate * (source['monotonic_us'] - track['start']['monotonic_us']) / 1000000
    bounds = [(max(floor, lo-last), min(ceiling, hi-first)) for _, first, last, lo, hi in paths]
    bands = merge((a,b) for a,b in bounds if a <= b)
    if not bands:
        return seed(source, phase, options, turn, 'inconsistent_observations')
    current = dict(track, head=source, paths=[list(map(str, p)) for p in sorted(paths)],
                   minimum=str(bands[0][0]), amount=None, relative=relative)
    center_delta = sum(phase)/2 - number(track['center']) + turns.pop() * turn
    published = number(track['published_value'])
    candidates = [min(b, max(a, published, center_delta)) for a,b in bands if published <= b]
    if candidates:
        value = min(candidates, key=lambda v: abs(v-center_delta))
        current.update(published_value=str(value),amount=list(map(str,(value,bands[0][0],bands[-1][1]))))
    return current


class ObservedGas:
    def __init__(self, originals, checkpoint):
        self.originals = originals
        self.path = checkpoint
        self.last = None

    def checkpoint(self):
        with closing(sqlite3.connect(self.path, timeout=1)) as db:
            db.execute('CREATE TABLE IF NOT EXISTS observed_interval(singleton INTEGER PRIMARY KEY, record TEXT NOT NULL)')
            row = db.execute('SELECT record FROM observed_interval WHERE singleton=1').fetchone()
        return json.loads(row[0]) if row else None

    def save(self, record):
        with closing(sqlite3.connect(self.path, timeout=1)) as db, db:
            db.execute('INSERT OR REPLACE INTO observed_interval VALUES(1,?)',
                       (json.dumps(record, allow_nan=False, separators=(',', ':')),))
        self.last = record

    def bindings(self, db, doc, head, segment, first, last):
        rows = db.execute('SELECT event_id,result FROM consumption_records WHERE segment_id=? '
                          'AND event_id BETWEEN ? AND ? ORDER BY event_id', (segment, first, last))
        records = {}
        for event, raw in rows:
            record = json.loads(raw)
            src = record.get('event_observation') or {}
            if (record.get('reason') in (PARTIAL, CONFLICT) and record.get('observation_accepted') is False
                    and record.get('state') == 'unavailable' and record.get('segment_id') == segment
                    and src.get('event_id') == record.get('event_id') == event
                    and src.get('source_sha256') == record.get('source_sha256')
                    and all(src.get(k) == head[k] for k in ('camera','clock_id','format_id','context_id'))):
                records[event] = (src, record['reason'])
        # An invalid historical binding excludes that event, without losing the
        # evidence after it. The common incremental case is a single batch read.
        sources = [src for src, _ in records.values()]
        try:
            readings = read_batch(db, sources, doc['pipeline_id']) if sources else []
        except (ValueError, KeyError, TypeError, IndexError):
            from event_observation_read import read_event
            readings = [read_event(self.originals.store, s['event_id'], s['source_sha256'],
                                   doc['pipeline_id'], s['context_id']) for s in sources]
        receipts = dict(db.execute('SELECT event_id,sha FROM original_receipts WHERE event_id BETWEEN ? AND ?',
                                   (first,last))) if db.execute(
            "SELECT 1 FROM sqlite_master WHERE name='original_receipts'").fetchone() else {}
        compact = {}
        for item in readings:
            result = item['result']
            src = result.get('event_observation')
            if not src or result.get('state') != 'estimated' or not all(observed_rows(result)):
                continue
            packet = evidence(db, src['event_id'])
            if packet:
                compact[src['event_id']] = None
                try:
                    mask = fine_mask(packet,src['source_sha256'],doc['pipeline_id'],len(doc['dials']))
                    fine = saved_result(packet)
                    if (packet[4] == doc['dials'][-1]['index'] and fine.get('state') == 'estimated'
                            and observed_rows(fine) == mask):
                        compact[src['event_id']] = fine['dial_positions'][packet[4]]['position']
                except (ValueError, TypeError, IndexError, KeyError):
                    continue
        return readings, records, receipts, compact

    def samples(self, doc, bindings, current_photo):
        readings, records, receipts, compact = bindings
        samples = {}
        for item, (src, reason) in zip(readings, records.values()):
            result = item['result']
            if result.get('state') != 'estimated' or result.get('event_observation') != src:
                continue
            dials = doc['dials']
            dial = dials[-1]
            mask = observed_rows(result)
            if not mask[dial['index']]:
                continue
            full = all(mask)
            if (reason == PARTIAL) == full:
                continue
            turn = number(dial['value_per_revolution'])
            positions = result['dial_positions']
            # Queued originals and compact crops have different optics/encoding.
            # Use the same fine observation stream on both sides of an original.
            position = compact.get(src['event_id'], positions[dial['index']]['position'])
            if position is None:
                continue
            center = number(position) * turn / 10
            error = number(dial['position_error']) * turn / 10
            phase = (center-error, center+error)
            # A retained original can also correspond to a fine-only binding.
            opts = []
            if current_photo and current_photo.get('source') == src:
                opts = [tuple(map(number, band)) for band in current_photo['bands_ft3']]
            elif full or receipts.get(src['event_id']) == src['source_sha256']:
                opts = self.originals.read_bands(doc, src, phase)
            if opts:
                # A full JPEG can narrow the interval only where it agrees with
                # the independently recorded compact phase of this very exposure.
                opts = [(lo,hi) for band in opts for _,lo,hi in lifts(phase,band,turn)]
            if full and not opts:
                coarse = dials[:-1]
                if len(coarse) < 2 or feasible_ranges(
                        [d['value_per_revolution'] for d in coarse],
                        [positions[d['index']]['position'] for d in coarse],
                        [d['position_error'] for d in coarse])['state'] != 'inconsistent':
                    continue
            basis = 'compact' if src['event_id'] in compact or result.get('compact_packet_sha256') else 'jpeg'
            samples[src['event_id']] = src, phase, opts, basis
        return samples

    def state(self, snapshot, max_age, now=None):
        doc = snapshot.get('format') or {}
        record = snapshot.get('consumption') or {}
        now = now or datetime.now(timezone.utc)
        if record.get('reason') not in (CONFLICT, PARTIAL):
            return self.pending(snapshot, max_age, now)
        if record.get('state') != 'unavailable' or record.get('observation_accepted') is not False:
            return None
        head = endpoint(snapshot, True, True, now, max_age)
        if not head or head['context_id'] != self.originals.recognition.observation_context:
            return None
        event, segment = head['event_id'], record['segment_id']
        previous = self.last if self.last is not None else self.checkpoint()
        with self.originals.store.connect() as db:
            db.execute('BEGIN')
            active = db.execute('SELECT first_event FROM consumption_segments JOIN consumption_active USING(segment_id) '
                                'WHERE segment_id=? AND format_id=?', (segment, head['format_id'])).fetchone()
            if not active or db.execute('SELECT 1 FROM consumption_accepted_full_observations WHERE segment_id=? LIMIT 1',
                                        (segment,)).fetchone():
                return None
            if previous and (previous['segment'] != segment or any(previous['cursor'][k] != head[k]
                            for k in ('format_id','camera','clock_id','context_id'))):
                previous = None
            if previous and self.last is None:
                # Bind a restored checkpoint to the exact immutable observation.
                cursor = previous['cursor']
                if cursor.get('request_sha256') and not db.execute('SELECT 1 FROM event_recognition_bindings WHERE event_id=? AND pipeline=? '
                                  'AND context=? AND source_sha=? AND request_sha=?', (cursor['event_id'],
                                  doc['pipeline_id'],cursor['context_id'],cursor['source_sha256'],cursor['request_sha256'])).fetchone():
                    previous = None
            if previous and event <= previous['cursor']['event_id']:
                if head == previous['cursor']:
                    self.last = previous
                    return previous['output']
                return None
            first = previous['cursor']['event_id']+1 if previous else max(active[0],event-PAGE+1)
            last = min(event, first+PAGE-1)
            bindings = self.bindings(db, doc, head, segment, first, last)
            cuts = {r[0]+1 for r in db.execute('SELECT after_event_id FROM capture_failure_boundaries '
                    'WHERE after_event_id BETWEEN ? AND ?', (first-1,last-1))}
            gap = previous.get('gap') if previous else record.get('unresolved_gap')
            if not previous and not cuts:
                cut = db.execute('SELECT max(after_event_id) FROM capture_failure_boundaries '
                                 'WHERE after_event_id BETWEEN ? AND ?', (active[0]-1,first-1)).fetchone()[0]
                if cut is not None:
                    gap = dict(reason='capture_failure',first_event=cut+1,delta=None)
            if cuts:
                gap = dict(reason='capture_failure',first_event=max(cuts),delta=None)
            end_row = db.execute('SELECT e.camera,f.sha256,f.captured_at,k.clock_id,k.monotonic_us FROM capture_events e '
                                 'JOIN frames f USING(camera,frame_id) LEFT JOIN capture_clocks k USING(camera,frame_id) '
                                 'WHERE e.event_id=?', (last,)).fetchone()
        # Decode JPEGs only after releasing the capture database read transaction.
        samples = self.samples(doc, bindings, snapshot.get('_photo_register'))
        track = previous['track'] if previous else None
        turn = number(doc['dials'][-1]['value_per_revolution'])
        rate = number(doc['maximum_rate_per_second'])
        for eid in range(first, last+1):
            sample = samples.get(eid)
            if sample is None:
                track = None
                continue
            src, phase, options, basis = sample
            reason = 'capture_failure' if eid in cuts else None
            if track and track['basis'] != basis:
                reason = reason or 'fine_measurement_source_changed'
            track = advance(track, src, phase, options, turn, rate, reason)
            if track:
                track['basis'] = basis
        if last == event and last in samples and samples[last][0] != head:
            return None
        if not end_row:
            return None
        src = samples[last][0] if last in samples else dict(zip(
            ('camera','source_sha256','captured_at','clock_id','monotonic_us'),end_row),
            event_id=last,context_id=head['context_id'],format_id=head['format_id'])
        output = None
        if track and track['amount']:
            value, lo, hi = map(float, track['amount'])
            output = dict(value=value, minimum=lo, maximum=hi, event_id=last, format_id=src['format_id'],
                          segment_id=segment, captured_at=src['captured_at'], source_sha256=src['source_sha256'],
                          last_reset=datetime.fromisoformat(track['start']['captured_at']).astimezone(timezone.utc).isoformat(),
                          anchor_event_id=track['start']['event_id'], interval_start_reason=track['reason'],
                          unresolved_gap=gap, maximum_rate_per_second=float(rate),
                          coverage='observed_interval_only', method='photo_relative_turn_count', accuracy_verified=False)
        self.save(dict(segment=segment, cursor=src, track=track, output=output, gap=gap))
        return output if last == event else None

    def pending(self, snapshot, max_age, now):
        """Use the latest completed observation at its own timestamp while recognition catches up."""
        latest = snapshot.get('_timing_event_id')
        segment = snapshot.get('_publication_segment_id')
        if not snapshot.get('_observed_publication_pending') or type(latest) is not int or not segment:
            return None
        with self.originals.store.connect() as db:
            db.execute('BEGIN')
            completed = db.execute('SELECT event_id,result FROM consumption_records JOIN consumption_active USING(segment_id) '
                                   'WHERE segment_id=? AND event_id<=? ORDER BY event_id DESC LIMIT 1',
                                   (segment, latest)).fetchone()
            if not completed or latest - completed[0] >= PAGE:
                return None
            event, encoded = completed
            record = json.loads(encoded)
            if record.get('event_id') != event or record.get('reason') not in (CONFLICT, PARTIAL):
                return None
            if db.execute('SELECT 1 FROM capture_failure_boundaries WHERE after_event_id BETWEEN ? AND ? LIMIT 1',
                          (event, latest)).fetchone():
                return None
            rows = db.execute('SELECT e.event_id,e.camera,k.clock_id,k.monotonic_us,f.captured_at,f.sha256 '
                              'FROM capture_events e JOIN frames f USING(camera,frame_id) JOIN capture_clocks k '
                              'USING(camera,frame_id) WHERE e.event_id BETWEEN ? AND ? ORDER BY e.event_id',
                              (event, latest)).fetchall()
        if len(rows) != latest - event + 1:
            return None
        keys = ('event_id', 'camera', 'clock_id', 'monotonic_us', 'captured_at', 'source_sha256')
        first, *later = (dict(zip(keys, values)) for values in rows)
        source = record.get('event_observation') or {}
        if any(source.get(k) != first[k] for k in keys):
            return None
        head = first
        for next_photo in later:
            if interval(head, next_photo)['state'] != 'continuous':
                return None
            head = next_photo
        frame = snapshot.get('latest') or {}
        if (head['captured_at'],head['source_sha256']) != (frame.get('captured_at'),frame.get('sha256')):
            return None
        return self.state(dict(format=snapshot['format'],consumption=record,_timing_event_id=event,
                               _publication_segment_id=segment,
                               latest=dict(captured_at=first['captured_at'],sha256=first['source_sha256'])),max_age,now)
