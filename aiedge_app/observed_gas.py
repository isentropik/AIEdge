"""Segment-relative gas from source-bound dial measurements with one supported turn count."""
from contextlib import closing
from datetime import datetime, timezone
from decimal import ROUND_CEILING, ROUND_FLOOR
import json
import sqlite3

from capture_clock import interval
from compact_capture import evidence
from dial_travel import compact_phase
from daily_constraints import merge, number
from event_observation_read import read_batch
from observation_support import observed_rows
from optical_daily import endpoint
from reading_bounds import feasible_ranges
from register_replay import PAGE
from original_meter import OriginalMeter
from reading_format import validate


PARTIAL = 'consumption_partial_requires_full_anchor'
CONFLICT = 'consumption_positions_contradict_bounds'
MAX_BRANCHES = 128


def receipted(db, doc, head, first, last):
    """Only allow a stored JPEG matching the exposure, clock, pipeline and crop digest."""
    result = {}
    if not db.execute("SELECT 1 FROM sqlite_master WHERE name='original_receipts'").fetchone():
        return result
    after = first-1
    tip = dict(head,event_id=last)
    while after < last:
        batch = OriginalMeter.receipt_rows(db,doc,tip,after)
        result.update(batch)
        if len(batch) < 4:
            break
        after = batch[-1][0]
    return result


def observation(track, segment, gap, rate):
    if not track or not track['amount']:
        return None
    src = track['head']
    value, lo, hi = map(float, track['amount'])
    return dict(value=value, minimum=lo, maximum=hi, event_id=src['event_id'], format_id=src['format_id'],
                segment_id=segment, captured_at=src['captured_at'], source_sha256=src['source_sha256'],
                last_reset=datetime.fromisoformat(track['start']['captured_at']).astimezone(timezone.utc).isoformat(),
                anchor_event_id=track['start']['event_id'], interval_start_reason=track['reason'],
                unresolved_gap=gap, maximum_rate_per_second=float(rate),
                coverage='observed_interval_only', method='photo_relative_turn_count', accuracy_verified=False)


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


def publication(track, output, segment, include_origin):
    if output or not include_origin or not track or track['start'] != track['head']:
        return output
    if track['reason'] == 'ambiguous_turn_count' and track.get('previous_photo'):
        return dict(method='photo_relative_interval_origin', previous=track['previous_photo'],
                    source=track['head'], segment_id=segment)
    return None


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
        origin = seed(source, phase, ends, turn, 'ambiguous_turn_count', relative=relative)
        if origin:
            origin['previous_photo'] = prior
        return origin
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
        self.refinement = None
        self.energy_track = None
        self.energy_key = None

    def energy_crops(self, snapshot, max_age, now=None):
        """Measure fine-dial travel when the register cannot resolve a current level."""
        doc = snapshot.get('format') or {}
        head = snapshot.get('_energy_crop_head')
        segment = snapshot.get('_publication_segment_id')
        if type(head) is not int or head != snapshot.get('_timing_event_id') or not segment or doc.get('unit') != 'ft3':
            return None
        frame = snapshot.get('latest') or {}
        stamp = datetime.fromisoformat(frame['captured_at'])
        if stamp.tzinfo is None or not 0 <= ((now or datetime.now(timezone.utc))-stamp).total_seconds() <= max_age:
            return None
        fmt = validate(doc)[1]
        context = self.originals.recognition.observation_context
        with self.originals.store.connect() as db:
            db.execute('BEGIN')
            active = db.execute('SELECT s.first_event, c.first_event FROM consumption_segments s '
                'JOIN consumption_active USING(segment_id) JOIN event_selection_contexts c ON c.format_id=s.format_id '
                'WHERE s.segment_id=? AND s.format_id=? AND c.context=? AND c.pipeline=?',
                (segment,fmt,context,doc['pipeline_id'])).fetchone()
            if not active or db.execute('SELECT MAX(event_id) FROM capture_events').fetchone()[0] != head:
                return None
            cut = db.execute('SELECT MAX(after_event_id) FROM capture_failure_boundaries WHERE after_event_id<=?',(head,)).fetchone()[0]
            if cut == head:
                return None
            key = segment, fmt, context, cut
            track = self.energy_track if key == self.energy_key else None
            first = max(*active,(cut or 0)+1,head-PAGE+1)
            if track and first <= track['head']['event_id'] <= head:
                first = track['head']['event_id']+1
            else:
                track = None
            rows = db.execute('SELECT e.event_id,e.camera,k.clock_id,k.monotonic_us,f.captured_at,f.sha256 '
                'FROM capture_events e JOIN frames f USING(camera,frame_id) JOIN capture_clocks k USING(camera,frame_id) '
                'WHERE e.event_id BETWEEN ? AND ? ORDER BY e.event_id',(first,head)).fetchall()
            packets = [(row,evidence(db,row[0])) for row in rows]
        fields = ('event_id','camera','clock_id','monotonic_us','captured_at','source_sha256')
        turn = number(doc['dials'][-1]['value_per_revolution'])
        rate = number(doc['maximum_rate_per_second'])
        for row,packet in packets:
            src = dict(zip(fields,row),format_id=fmt,context_id=context)
            phase = compact_phase(doc,src,packet) if packet else None
            previous_origin = track.get('energy_hold_from') if track else None
            track = advance(track,src,phase,[],turn,rate) if phase else None
            if track:
                track.pop('energy_hold_from',None)
                if track.get('previous_photo') and track['start'] == track['head'] and track['reason']=='ambiguous_turn_count':
                    track['energy_hold_from'] = previous_origin or track['previous_photo']
        if not track or (track['head']['event_id'],track['head']['captured_at'],track['head']['source_sha256']) != (
                head,frame['captured_at'],frame['sha256']):
            return None
        self.energy_key,self.energy_track = key,track
        gap = dict(reason='capture_failure',first_event=cut+1,delta=None) if cut is not None else None
        result = publication(track,observation(track,segment,gap,rate),segment,True)
        if result and result['method']=='photo_relative_interval_origin':
            result['hold_from'] = track['energy_hold_from']
        if result and result['method']=='photo_relative_turn_count':
            result.update(basis='committed_dial_crops',anchor_source_sha256=track['start']['source_sha256'])
        return result

    def refine(self, doc, record, revision):
        """Apply newly received originals to the still-open interval, one page per poll."""
        seed_track = record.get('interval_seed')
        checked = record.get('receipt_revision',revision)
        if not seed_track or checked >= revision:
            return record
        src = record['cursor']
        start, end = seed_track['start']['event_id'], src['event_id']
        key = (record['segment'],src['context_id'],start,checked)
        with self.originals.store.connect() as db:
            db.execute('BEGIN')
            if self.refinement is None or self.refinement[0] != key:
                found = db.execute('SELECT 1 FROM original_receipts WHERE rowid>? AND rowid<=? '
                                   'AND camera=? AND event_id BETWEEN ? AND ? LIMIT 1',
                                   (checked,revision,src['camera'],start,end)).fetchone()
                if not found:
                    return dict(record,receipt_revision=revision)
                first, track, until = start, seed_track, revision
            else:
                _,first,track,until = self.refinement
            last = min(end,first+PAGE-1)
            bound = self.bindings(db,doc,src,record['segment'],first,last)
            cut = db.execute('SELECT 1 FROM capture_failure_boundaries WHERE after_event_id>=? '
                             'AND after_event_id<? LIMIT 1',(start,last)).fetchone()
        samples = self.samples(doc,bound,None)
        turn = number(doc['dials'][-1]['value_per_revolution'])
        rate = number(doc['maximum_rate_per_second'])
        self.refinement = None
        for event in range(first,last+1):
            sample = samples.get(event)
            if cut or not sample or sample[3] != track['basis']:
                return dict(record,receipt_revision=until)
            source,phase,options,basis = sample
            if event == start:
                if options:
                    # At the origin, start and end describe the very same dial position.
                    paths = {(k,max(lo,a),min(hi,b)) for k,_,_,lo,hi in prior_paths(track,options,0,turn)
                             for a,b in options if max(lo,a) <= min(hi,b)}
                    if not paths:
                        return dict(record,receipt_revision=until)
                    track = dict(track,relative=False,paths=[list(map(str,(k,a,b,a,b))) for k,a,b in sorted(paths)])
            else:
                track = advance(track,source,phase,options,turn,rate)
                if not track or track['start']['event_id'] != start:
                    return dict(record,receipt_revision=until)
                track['basis'] = basis
        if last < end:
            self.refinement = key,last+1,track,until
            return record
        refined = observation(track,record['segment'],record['gap'],rate)
        old = record['output']
        if old and (not refined or refined['minimum'] < old['minimum'] or refined['maximum'] > old['maximum']):
            return dict(record,receipt_revision=until)
        return dict(record,track=track,output=refined,receipt_revision=until)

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
        receipts = receipted(db,doc,head,first,last)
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
                    compact[src['event_id']] = compact_phase(doc,src,packet)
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
            center = number(positions[dial['index']]['position']) * turn / 10
            error = number(dial['position_error']) * turn / 10
            phase = compact.get(src['event_id'], (center-error,center+error))
            if phase is None:
                continue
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

    def state(self, snapshot, max_age, now=None, include_origin=False):
        doc = snapshot.get('format') or {}
        record = snapshot.get('consumption') or {}
        now = now or datetime.now(timezone.utc)
        if record.get('reason') not in (CONFLICT, PARTIAL):
            return self.pending(snapshot, max_age, now, include_origin)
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
            if previous and event < previous['cursor']['event_id']:
                return None
            revision = 0
            if db.execute("SELECT 1 FROM sqlite_master WHERE name='original_receipts'").fetchone():
                revision = db.execute('SELECT COALESCE(MAX(rowid),0) FROM original_receipts').fetchone()[0]
            if previous and event == previous['cursor']['event_id']:
                if head != previous['cursor']:
                    return None
                db.rollback()
                record = self.refine(doc,previous,revision)
                if record is not previous:
                    self.save(record)
                self.last = record
                return publication(record['track'], record['output'], segment, include_origin)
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
        interval_seed = previous.get('interval_seed') if previous else None
        checked = previous.get('receipt_revision',revision) if previous else revision
        turn = number(doc['dials'][-1]['value_per_revolution'])
        rate = number(doc['maximum_rate_per_second'])
        for eid in range(first, last+1):
            sample = samples.get(eid)
            if sample is None:
                track = None
                interval_seed = None
                continue
            src, phase, options, basis = sample
            reason = 'capture_failure' if eid in cuts else None
            if track and track['basis'] != basis:
                reason = reason or 'fine_measurement_source_changed'
            track = advance(track, src, phase, options, turn, rate, reason)
            if track:
                track['basis'] = basis
                if track['start']['event_id'] == eid:
                    interval_seed, checked = track, revision
            else:
                interval_seed = None
        if last == event and last in samples and samples[last][0] != head:
            return None
        if not end_row:
            return None
        src = samples[last][0] if last in samples else dict(zip(
            ('camera','source_sha256','captured_at','clock_id','monotonic_us'),end_row),
            event_id=last,context_id=head['context_id'],format_id=head['format_id'])
        output = observation(track,segment,gap,rate)
        state = dict(segment=segment,cursor=src,track=track,output=output,gap=gap,
                     interval_seed=interval_seed,receipt_revision=checked)
        state = self.refine(doc,state,revision)
        self.save(state)
        return publication(state['track'], state['output'], segment, include_origin) if last == event else None

    def pending(self, snapshot, max_age, now, include_origin=False):
        """Read committed crops while the full-register reader waits for a JPEG."""
        latest = snapshot.get('_timing_event_id')
        segment = snapshot.get('_publication_segment_id')
        if not snapshot.get('_observed_publication_pending') or type(latest) is not int or not segment:
            return None
        doc = snapshot['format']
        if doc.get('unit') != 'ft3':
            return None
        format_id = validate(doc)[1]
        context_id = self.originals.recognition.observation_context
        with self.originals.store.connect() as db:
            db.execute('BEGIN')
            active = db.execute('SELECT first_event FROM consumption_segments JOIN consumption_active USING(segment_id) '
                                'WHERE segment_id=? AND format_id=?',(segment,format_id)).fetchone()
            if not active or db.execute('SELECT 1 FROM consumption_accepted_full_observations WHERE segment_id=? LIMIT 1',
                                        (segment,)).fetchone():
                return None
            completed = db.execute('SELECT event_id,result FROM consumption_records JOIN consumption_active USING(segment_id) '
                                   'WHERE segment_id=? AND event_id<=? ORDER BY event_id DESC LIMIT 1',
                                   (segment, latest)).fetchone()
            record = json.loads(completed[1]) if completed else None
            if completed and (record.get('event_id') != completed[0] or record.get('reason') not in (CONFLICT, PARTIAL)
                              or record.get('state') != 'unavailable' or record.get('observation_accepted') is not False):
                return None
            event = completed[0] if completed else max(active[0],getattr(self.originals.recognition,'observation_first_event',active[0]))
            if not 0 <= latest-event < PAGE:
                return None
            cuts = {r[0]+1 for r in db.execute('SELECT after_event_id FROM capture_failure_boundaries '
                                               'WHERE after_event_id BETWEEN ? AND ?', (event,latest-1))}
            if db.execute('SELECT 1 FROM capture_failure_boundaries WHERE after_event_id=? LIMIT 1',(latest,)).fetchone():
                return None
            rows = db.execute('SELECT e.event_id,e.camera,k.clock_id,k.monotonic_us,f.captured_at,f.sha256 '
                              'FROM capture_events e JOIN frames f USING(camera,frame_id) JOIN capture_clocks k '
                              'USING(camera,frame_id) WHERE e.event_id BETWEEN ? AND ? ORDER BY e.event_id',
                              (event, latest)).fetchall()
            if len(rows) != latest-event+1:
                return None
            packets = [evidence(db, row[0]) for row in (rows[1:] if completed else rows)]
            receipts = {}
            if any(packets):
                tip = dict(camera=rows[-1][1],clock_id=rows[-1][2],event_id=latest,format_id=format_id)
                receipts = receipted(db,doc,tip,event+1 if completed else event,latest)
            prior_cut = None if completed else db.execute('SELECT max(after_event_id) FROM capture_failure_boundaries '
                                                         'WHERE after_event_id<?',(event,)).fetchone()[0]
        keys = ('event_id', 'camera', 'clock_id', 'monotonic_us', 'captured_at', 'source_sha256')
        first, *later = (dict(zip(keys, values)) for values in rows)
        head = first
        for next_photo in later:
            if interval(head, next_photo)['state'] != 'continuous':
                return None
            head = next_photo
        frame = snapshot.get('latest') or {}
        if (head['captured_at'],head['source_sha256']) != (frame.get('captured_at'),frame.get('sha256')):
            return None
        stamp = datetime.fromisoformat(head['captured_at'])
        if stamp.tzinfo is None or not 0 <= (now-stamp).total_seconds() <= max_age:
            return None
        # Only finalized records advance the durable cursor. Replaying the short pending
        # tail on each publication lets a late JPEG constrain its own exposure exactly once.
        track = gap = None
        if completed:
            source = record.get('event_observation') or {}
            if any(source.get(k) != first[k] for k in keys) or source.get('context_id') != context_id:
                return None
            completed_snapshot = dict(format=doc,consumption=record,_timing_event_id=event,_publication_segment_id=segment,
                                      latest=dict(captured_at=first['captured_at'],sha256=first['source_sha256']))
            if not any(packets):
                return None if cuts else self.state(completed_snapshot,max_age,now)
            at = datetime.fromisoformat(first['captured_at'])
            if not endpoint(completed_snapshot,True,True,at,max_age):
                return None
            self.state(completed_snapshot,max_age,at)
            base = self.last
            if not base or base['cursor'] != source or base['segment'] != segment:
                return None
            track, gap = base['track'], base['gap']
        else:
            later.insert(0,first)
            if prior_cut is not None:
                gap = dict(reason='capture_failure',first_event=prior_cut+1,delta=None)
        if not all(packets):
            return None
        turn, rate = number(doc['dials'][-1]['value_per_revolution']), number(doc['maximum_rate_per_second'])
        for row, packet in zip(later, packets):
            src = dict(row,format_id=format_id,context_id=context_id)
            reason = None
            if src['event_id'] in cuts:
                reason = 'capture_failure'
                gap = dict(reason=reason,first_event=src['event_id'],delta=None)
            phase = compact_phase(doc,src,packet)
            if phase is None:
                track = None
                continue
            options = self.originals.read_bands(doc,src,phase) if receipts.get(src['event_id']) == src['source_sha256'] else []
            if track and track['basis'] != 'compact':
                reason = reason or 'fine_measurement_source_changed'
            track = advance(track,src,phase,options,turn,rate,reason)
            if track:
                track['basis'] = 'compact'
        return publication(track, observation(track,segment,gap,rate), segment, include_origin)
