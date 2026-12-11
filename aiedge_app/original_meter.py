"""Recover meter position from a receipted original at its own capture time."""

from datetime import datetime
from decimal import Decimal
import json

from absolute_motion import elapsed_seconds, start, update
from compact_capture import evidence, saved_result
from daily_constraints import merge, number, supported
from dial_travel import advance_band, compact_phase, phases
from event_observation_read import read_batch
from event_selection import digest
from mqtt_consumption import fresh_range
from observation_support import observed_rows
from optical_daily import endpoint
import original_dials


class OriginalMeter:
    def __init__(self, store, recognition, photo_register=None):
        self.store = store
        self.recognition = recognition
        self.photo_register = photo_register
        self.page = None
        self.after = 0
        self.confirmation_photo = None
        self.prior_segment_reader = None
        self.try_prior_segment = True
        self.bounds_photo = None

    def completed(self, snapshot, now, max_age):
        """Identify a completed absolute-meter input at its own exposure time."""
        from capture_recovery import publication_blocked
        doc = snapshot['format']
        latest = snapshot.get('_timing_event_id')
        waiting = snapshot.get('_daily_publication_pending') or snapshot.get('_absolute_anchor_pending')
        missing_anchor = 'consumption_partial_requires_full_anchor'
        conflict = 'consumption_positions_contradict_bounds'
        current = snapshot.get('consumption') or {}
        # The consumption ledger can retain a coarse-register disagreement on a later
        # fine-only frame. Verify that frame independently for the absolute tracker.
        inherited = (current.get('reason') == conflict and snapshot.get('_energy_crop_head') == latest
                     and (current.get('observation_support') or {}).get('partial') is True)
        if not latest or not (waiting or inherited or current.get('reason') == missing_anchor):
            return None
        with self.store.connect() as db:
            if not db.execute("SELECT 1 FROM sqlite_master WHERE name='compact_exposures'").fetchone():
                return None
            # Freeze the accounting cursor, physical head and failure boundary in one read.
            db.execute('BEGIN')
            row = db.execute('''
                SELECT r.result, e.event_id, f.captured_at, f.sha256, e.camera, k.clock_id, r.segment_id
                FROM consumption_records r JOIN capture_events e USING(event_id)
                JOIN frames f USING(camera,frame_id) JOIN capture_clocks k USING(camera,frame_id)
                WHERE r.segment_id=(SELECT segment_id FROM consumption_active WHERE singleton=1)
                ORDER BY r.event_id DESC LIMIT 1''').fetchone()
            if not row or row[1] > latest:
                return None
            if inherited:
                if row[1] != latest or self.store.publication_blocked(latest):
                    return None
            elif publication_blocked(db,latest,getattr(self.store,'active_capture_attempt',None)):
                return None
            raw, event, stamp, sha, camera, clock, segment = row
            if snapshot.get('_publication_segment_id') not in (None,segment):
                return None
            if not db.execute('SELECT 1 FROM capture_events e JOIN capture_clocks k USING(camera,frame_id) '
                              'JOIN compact_exposures c USING(event_id) WHERE e.event_id=? AND e.camera=? '
                              'AND k.clock_id=? AND c.pipeline=? AND e.event_id=(SELECT MAX(event_id) FROM capture_events)',
                              (latest,camera,clock,doc['pipeline_id'])).fetchone():
                return None
            if db.execute('SELECT 1 FROM capture_failure_boundaries WHERE after_event_id BETWEEN ? AND ? LIMIT 1',
                          (event,latest)).fetchone():
                return None
            try:
                record = json.loads(raw)
            except (ValueError, TypeError):
                return None
            required_reason = conflict if inherited else missing_anchor
            if not isinstance(record, dict) or (event == latest and record.get('reason') != required_reason):
                return None
            src = record.get('event_observation') or {}
            ctx = self.recognition.observation_context
            if (src.get('event_id'),src.get('source_sha256'),src.get('captured_at'),src.get('context_id'),
                    src.get('camera'),src.get('clock_id'),record.get('segment_id')) != (
                    event,sha,stamp,ctx,camera,clock,segment):
                return None
            hist = dict(format=doc,latest=dict(captured_at=stamp,sha256=sha),consumption=record,
                        _timing_event_id=event,_publication_segment_id=segment)
            obs = fresh_range(hist,max_age,clock=now)
            try:
                inf = read_batch(db,[src],doc['pipeline_id'])[0]['result']
                if inf.get('event_observation') != src:
                    return None
                if obs is not None:
                    return (hist,obs) if digest(inf) == record.get('observation_inference_sha256') else None
                # The relative tracker lacks a full anchor. Its refusal remains
                # in the ledger. Only the absolute meter may use this fine
                # observation with an independently verified register position.
                support = record.get('observation_support') or {}
                if (record.get('state') != 'unavailable' or record.get('reason') != required_reason
                        or record.get('observation_accepted') is not False or support.get('partial') is not True
                        or inherited and record.get('observation_inference_sha256') not in (None, digest(inf))
                        or support.get('source_sha256') != sha or support.get('pipeline_id') != doc['pipeline_id']
                        or endpoint(hist,src,True,now,max_age) != src):
                    return None
                packet = evidence(db,event)
                fine = doc['dials'][-1]['index']
                if not packet or packet[4] != fine or inf.get('state') != 'estimated':
                    return None
                mask = [i == fine for i in range(len(doc['dials']))]
                if (observed_rows(inf) != mask or support.get('reader_observed') != mask
                        or support.get('document_observed') != [mask[d['index']] for d in doc['dials']]
                        or saved_result(packet) != {k:v for k,v in inf.items() if k != 'event_observation'}):
                    return None
            except (ValueError, TypeError, KeyError, IndexError):
                return None
            return hist, src

    def candidates(self, doc, head, segment, after):
        # Restrict to receipts in this accounting segment. The JPEG can arrive
        # much later than the compact event. Its receipt time has no meter meaning.
        with self.store.connect() as db:
            if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='original_receipts'").fetchone():
                return []
            row = db.execute('SELECT first_event FROM consumption_segments WHERE segment_id=? AND format_id=?',
                             (segment, head['format_id'])).fetchone()
            if not row:
                return []
            first = max(after + 1, row[0])
            key = (head['camera'], head['clock_id'], head['context_id'], head['format_id'], segment, first)
            if key != self.page:
                self.page, self.after = key, first - 1
                self.confirmation_photo = None
            rows = self.receipt_rows(db, doc, head, self.after)
            # Rescan after reaching the end so an out-of-order receipt is discoverable.
            self.after = rows[-1][0] if len(rows) == 4 else first - 1
            candidates = []
            for event, digest in rows:
                sample = phases(db, event, event, doc, head).get(event)
                if sample and sample[0]['source_sha256'] == digest and sample[0]['context_id'] == head['context_id']:
                    candidates.append(sample)
            return candidates

    @staticmethod
    def receipt_rows(db, doc, head, after, *, newest=False):
        order = 'DESC LIMIT 1' if newest else 'ASC LIMIT 4'
        return db.execute('''
                SELECT r.event_id, r.sha FROM original_receipts r
                JOIN capture_events e ON e.event_id=r.event_id AND e.camera=r.camera AND e.frame_id=r.frame
                JOIN frames f ON f.camera=e.camera AND f.frame_id=e.frame_id AND f.sha256=r.sha AND f.bytes=r.size
                JOIN capture_clocks k ON k.camera=e.camera AND k.frame_id=e.frame_id
                JOIN compact_exposures c ON c.event_id=e.event_id AND c.original_sha=r.sha AND c.packet_sha=r.proof_sha
                WHERE r.camera=? AND r.event_id>? AND r.event_id<=? AND k.clock_id=? AND c.pipeline=?
                AND (NOT EXISTS (SELECT 1 FROM retired_images t WHERE t.sha256=r.sha)
                     OR EXISTS (SELECT 1 FROM original_dial_evidence d WHERE d.source_sha=r.sha
                                AND d.format_id=? AND CASE WHEN json_valid(d.record)
                                  THEN json_array_length(d.record,'$.bands_ft3')>0 ELSE 0 END))
                ORDER BY r.event_id ''' + order, (head['camera'], after, head['event_id'], head['clock_id'], doc['pipeline_id'],
                  head['format_id'])).fetchall()

    def constrain_display(self, doc, track, rate):
        """Carry a recent verified photo's bounds forward through continuous observations."""
        from register_replay import PAGE, page
        from absolute_motion import measurement
        head = track['source']
        end = head['event_id']
        first = max(track['anchor']['event_id'], end-PAGE)
        with self.store.connect() as db:
            if not db.execute("SELECT 1 FROM sqlite_master WHERE name='original_receipts'").fetchone():
                return track
            rows = self.receipt_rows(db, doc, head, first-1, newest=True)
            if not rows:
                return track
            event, digest = rows[0]
            sample = phases(db,event,event,doc,head).get(event)
        if not sample or sample[0]['source_sha256'] != digest or sample[0]['context_id'] != head['context_id']:
            return track
        source, phase = sample
        if self.bounds_photo is None or self.bounds_photo[0] != source:
            self.bounds_photo = source, self.read_bands(doc, source, phase)
        options = self.bounds_photo[1]
        if not options:
            return track
        level = number(track['level'])
        bound = (options[0][0], options[-1][1])
        if event < end:
            with self.store.connect() as db:
                reached = page(db, doc, source, bound, end, rate, {})
            if not reached or reached[-1][0] != head:
                return track
            bound = reached[-1][1]
        elif not any(lo <= level <= hi for lo,hi in options):
            return track
        lo, hi = map(number,track['outer'])
        narrowed = max(lo,bound[0]), min(hi,bound[1])
        if not narrowed[0] <= level <= narrowed[1]:
            return track
        # Keep the independent lower bound in the register even after this JPEG retires.
        minimum = max(number(track.get('verified_minimum_ft3', 0)), bound[0])
        if narrowed == (lo,hi) and track.get('verified_minimum_ft3') == str(minimum):
            return track
        result = dict(track, outer=list(map(str,narrowed)), verified_minimum_ft3=str(minimum))
        if 'verified_minimum_event' not in track or minimum > number(track['verified_minimum_ft3']):
            result['verified_minimum_event'] = head['event_id']
        result['display'] = dict(track['display'], **measurement(result,head), bounds_photo_event_id=event)
        return result

    def read_bands(self, doc, source, phase):
        return self.read_measurement(doc, source, phase)[0]

    def read_measurement(self, doc, source, phase):
        """Keep the independently measured register center with this exposure's bands."""
        digest = source['source_sha256']
        try:
            try:
                image = self.store.image(digest)
            except FileNotFoundError:
                with self.store.connect() as db:
                    finding = original_dials.saved(db, digest, source['format_id'], doc['pipeline_id'])
                if finding is None:
                    return [], None
            else:
                finding = original_dials.measure(self.recognition, self.photo_register, doc, digest, image)
            pairs = [tuple(map(number, pair)) for pair in finding['bands_ft3']]
            # The full JPEG and the separately encoded crop describe one exposure.
            turn = number(doc['dials'][-1]['value_per_revolution'])
            options = [band for pair in pairs if (band := advance_band(pair, phase, turn, 0))]
            if options:
                # Ordered recognition may have read the JPEG itself. The separately
                # encoded crop of the same exposure can narrow each surviving turn.
                with self.store.connect() as db:
                    packet = evidence(db, source['event_id'])
                if packet is not None:
                    crop = compact_phase(doc, source, packet)
                    if crop is not None:
                        options = [band for pair in options if (band := advance_band(pair, crop, turn, 0))]
            center = finding.get('photo_center_ft3')
            return options, number(center) if center is not None and options else None
        except (OSError, ValueError, TypeError, IndexError, KeyError, ArithmeticError):
            return [], None

    def confirm(self, track, source, options, doc, rate):
        """Carry corroborated alternatives forward until the originals select one turn."""
        from register_replay import PAGE, page
        old = self.confirmation_photo
        self.confirmation_photo = (source, options)
        if not old:
            return None
        previous, bands = old
        distance = source['event_id'] - previous['event_id']
        if not 0 < distance <= PAGE or previous['source_sha256'] == source['source_sha256']:
            return None
        if any(source[k] != previous[k] for k in ('camera', 'format_id', 'clock_id', 'context_id')):
            return None
        # Propagate each starting turn separately. A gap between two disjoint
        # alternatives must never become admissible just by taking their hull.
        if len(bands) > 8:
            return None
        reached = []
        with self.store.connect() as db:
            for band in bands:
                path = page(db, doc, previous, band, source['event_id'], rate, {})
                if len(path) == distance and path[-1][0] == source:
                    reached.append(path[-1][1])
        agreed = supported(options, merge(reached), 0, 0)
        if agreed:
            self.confirmation_photo = (source, agreed)
        if len(agreed) != 1:
            return None
        display = track['display']
        elapsed = number((datetime.fromisoformat(source['captured_at'])
                          - datetime.fromisoformat(display['measured_at'])).total_seconds())
        if elapsed <= 0:
            return None
        if source['event_id'] < track.get('verified_minimum_event', 0):
            return None
        floor = number(display['value_ft3'])
        minimum = max(agreed[0][0], number(track.get('verified_minimum_ft3', 0)))
        anchor = start(source, agreed, floor, previous=floor, limit=rate * elapsed,
                       verified_minimum=minimum)
        if anchor:
            anchor['confirming_predecessor'] = previous
        return anchor

    def recover(self, track, record, legacy, snapshot, head, *, rate=None):
        doc = snapshot['format']
        rate = number(doc['maximum_rate_per_second']) if rate is None else rate
        segment = snapshot['_publication_segment_id']
        if (track and track.get('needs_confirmation')
                and track['display']['event_id'] < track['source']['event_id'] < head['event_id']
                and all(track['source'][k] == head[k] for k in ('camera', 'format_id', 'context_id'))):
            old = track['source']
            with self.store.connect() as db:
                row = db.execute('SELECT segment_id FROM consumption_records WHERE event_id=?',
                                 (old['event_id'],)).fetchone()
            if row and row[0] != segment:
                # After an outage, alternate the two segment scans within the usual
                # four-original budget. Historical recovery retains its own timestamp.
                self.try_prior_segment = not self.try_prior_segment
                if not self.try_prior_segment:
                    if self.prior_segment_reader is None:
                        self.prior_segment_reader = OriginalMeter(self.store, self.recognition, self.photo_register)
                    return self.prior_segment_reader._recover_segment(track, record, legacy, snapshot,
                                                                      old, row[0], rate)
        return self._recover_segment(track, record, legacy, snapshot, head, segment, rate)

    def _recover_segment(self, track, record, legacy, snapshot, head, segment, rate):
        doc = snapshot['format']
        state = record.get('state') or {}
        held = bool(track and track.get('needs_confirmation'))
        checkpoint = track['display' if held else 'source']['event_id'] if track else 0
        after = max(state.get('event_id', 0), legacy.get('event_id', 0), checkpoint)
        if track:
            after = max(after,track.get('verified_minimum_event',0))
        for source, phase in self.candidates(doc, head, segment, after):
            options, center = self.read_measurement(doc, source, phase)
            if not options:
                continue
            # A recovered photo must also be reachable from every existing
            # register checkpoint. This only bounds position across a gap.
            checkpoints = []
            if state:
                checkpoints.append((state, record['clock_id'], record['tick'], state['bands_ft3']))
            if legacy:
                checkpoints.append((legacy, legacy['clock_id'], legacy['monotonic_us'],
                                    [(legacy['lower_ft3'], legacy['upper_exclusive_ft3'])]))
            floor = Decimal(0)
            for saved, clock, tick, bounds in checkpoints:
                elapsed = number(elapsed_seconds(source, saved['measured_at'], clock, tick))
                if elapsed <= 0:
                    options = []
                    break
                floor = max(floor, number(saved['value_ft3']))
                options = supported(options, [tuple(map(number, pair)) for pair in bounds], 0, rate * elapsed)
                options = [(max(lo, floor), hi) for lo, hi in options if hi >= floor]
            if not options:
                continue
            if held:
                anchor = self.confirm(track, source, options, doc, rate)
                if not anchor:
                    continue
            elif track:
                anchor = update(track, self.store, snapshot, source, options, floor, center, rate=rate)
                if anchor['source'] != source or anchor.get('needs_confirmation'):
                    continue
            else:
                anchor = start(source, options, floor, photo_center=center) if not checkpoints else start(
                    source, options, floor, previous=floor, limit=options[-1][1] - floor, photo_center=center)
                if not anchor:
                    continue
            return update(anchor, self.store, snapshot, head, None, floor, rate=rate)
        return track
