"""Count timely movement along a continuous photo-anchored meter track for HA Energy."""
import sqlite3
from datetime import datetime
from decimal import Decimal

from absolute_motion import METHOD, matches_measurement
from capture_clock import interval
from dial_travel import phases
from nominal_motion import step
from reading_format import validate

# Keep the credits for a short run of crops, long enough for a delayed
# register to land behind the counter. Never expose these in an MQTT payload.
CREDIT_HISTORY = 16


def pair_late_register(prior, track, segment, document, now, max_age):
    """Pair a delayed meter level with the total already recorded at that photo."""
    if (not segment or not track or track.get('needs_confirmation') or track.get('recover_through_event')
            or prior.get('status') != 'tracking' or not prior.get('recent_credits')
            or prior['identity'][:3] != ['relative', validate(document)[1], segment]):
        return prior
    display = track['display']
    if (display.get('method') != METHOD or display.get('status') != 'estimated'
            or not matches_measurement(display, track['source'])
            or display['event_id'] >= prior['event']):
        return prior
    stamp = datetime.fromisoformat(display['measured_at'])
    if (stamp.tzinfo is None or stamp >= datetime.fromisoformat(prior['at'])
            or not 0 <= (now-stamp).total_seconds() <= max_age):
        return prior
    identity = [display[k] for k in ('anchor_event_id','anchor_source_sha256','anchor_measured_at')]
    opening = prior.get('paired_register')
    # Retain the earliest pair on this anchor so intervening uncredited
    # movement is not lost when a second late reading arrives.
    if opening and opening['identity'] == identity:
        return prior
    level = Decimal(display['value_ft3'])
    if not level.is_finite() or level < 0:
        return prior
    for credit in prior['recent_credits']:
        if (credit['event'] == display['event_id'] and credit['sha'] == display['source_sha256']
                and credit['at'] == display['measured_at']):
            # No credit here. reconcile_crop checks the complete path, the
            # closing level and how much has already been counted.
            return dict(prior, paired_register=dict(credit, identity=identity, level=str(level)))
    return prior


def advance(prior, track, current, now, max_age, rate, *, store=None, document=None):
    if not current or not track or rate is None:
        return prior
    display = track["display"]
    if track.get("needs_confirmation") or not matches_measurement(display,track["source"]):
        return prior
    return from_measurement(prior, display, now, max_age, rate, store=store, document=document)


def dial_path(store, document, prior, event, sha, stamp, *, credited=None):
    """Lowest reachable register band through the archived photos, starting at a counted level."""
    first = prior['event']
    if store is None or document is None or 'level' not in prior or not 0 < event-first <= 512:
        return None
    try:
        with store.connect() as db:
            db.execute('BEGIN')
            if db.execute('SELECT 1 FROM capture_failure_boundaries WHERE after_event_id>=? AND after_event_id<? '
                          'UNION ALL SELECT 1 FROM consumption_segment_links WHERE first_event>? AND first_event<=? LIMIT 1',
                          (first,event,first,event)).fetchone():
                return None
            camera = db.execute('SELECT camera FROM capture_events WHERE event_id=?',(event,)).fetchone()
            if not camera:
                return None
            source = dict(camera=camera[0],format_id=validate(document)[1])
            samples = phases(db,first,event,document,source,same_clock=False)
    except (sqlite3.Error, OSError):
        return None
    if len(samples) != event-first+1 or first not in samples or event not in samples:
        return None
    previous, opening = samples[first]
    last = samples[event][0]
    if ((previous['source_sha256'],previous['captured_at']) != (prior['sha'],prior['at'])
            or (last['source_sha256'],last['captured_at']) != (sha,stamp)):
        return None
    if credited is not None:
        sample = samples.get(credited['event'])
        if not sample or (sample[0]['source_sha256'],sample[0]['captured_at']) != (credited['sha'],credited['at']):
            return None
    turn = min(Decimal(str(d['value_per_revolution'])) for d in document['dials'])
    rate = Decimal(str(document['maximum_rate_per_second']))
    level = Decimal(prior['level'])
    band = step((level,level),opening,turn,0)
    for index in range(first+1,event+1):
        current, phase = samples[index]
        if (band is None or current['context_id'] != previous['context_id']
                or interval(previous,current)['state'] != 'continuous'):
            return None
        limit = rate * (current['monotonic_us']-previous['monotonic_us']) / 1000000
        # A long silence can hide entire revolutions. It cannot verify a handoff.
        if limit >= 2*turn:
            return None
        band = step(band,phase,turn,limit)
        previous = current
    return band


def reconcile_crop(prior, display, identity, level, store, document):
    """Return the reconciled total only when every exposure supports the same meter track."""
    opening = prior.get('paired_register')
    if (not opening or opening['identity'] != identity or document is None
            or prior['identity'][:2] != ['relative',validate(document)[1]]
            or not opening['event'] < prior['event'] <= display['event_id']):
        return None
    # A relative interval may have started after the last paired register.
    # Its total already contains part of the movement in the register delta.
    start = Decimal(opening['total'])
    counted = Decimal(prior['total']) - start
    movement = level - Decimal(opening['level'])
    if not 0 <= counted <= movement:
        return None
    band = dial_path(store, document, opening, display['event_id'], display['source_sha256'],
                     display['measured_at'], credited=prior)
    if band is None or not band[0] <= level <= band[1]:
        return None
    return start + movement


def from_measurement(prior, display, now, max_age, rate, *, store=None, document=None):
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
        if 'relative_value' in prior and seconds >= 0:
            reconciled = reconcile_crop(prior, display, identity, level, store, document)
            if reconciled is not None:
                return dict(identity=identity,at=display['measured_at'],event=display['event_id'],
                            sha=display['source_sha256'],level=str(level),total=str(reconciled),
                            status='tracking',since=prior['since'])
        if (rebaseline and seconds==0 and prior['event']==display['event_id']
                and prior['sha']==display['source_sha256']):
            # A crop can arrive before its saved recognition binding. Retry just the
            # uncredited edge if the original now confirms that exact exposure.
            opening = prior.get('uncredited_from')
            if opening and opening['identity'] == identity:
                band = dial_path(store,document,opening,display['event_id'],display['source_sha256'],display['measured_at'])
                if band is not None and band[0] <= level <= band[1]:
                    total += level - Decimal(opening['level'])
            return dict(identity=identity,at=display['measured_at'],event=display['event_id'],
                        sha=display['source_sha256'],level=str(level),total=str(total),
                        status=prior['status'],since=prior['since'])
        if seconds <= 0 or display["event_id"] <= prior["event"]:
            return prior
        # Absolute motion keeps an anchor only while it can propagate every
        # intervening dial observation. A recovered register starts a new anchor.
        delta = level - Decimal(prior["level"]) if identity == prior["identity"] else None
        state = "new_baseline"
        if delta is not None and 0 <= delta <= seconds*Decimal(str(rate)):
            supported = seconds <= max_age
            if not supported:
                band = dial_path(store, document, prior, display['event_id'], display['source_sha256'], display['measured_at'])
                supported = band is not None and band[0] <= level <= band[1]
            if supported:
                total += delta
                state = "tracking"
    return dict(identity=identity, at=display["measured_at"], event=display["event_id"], sha=display["source_sha256"],
                level=str(level), total=str(total), status=state,
                since=prior["since"] if prior else display["measured_at"])


def flat_handoff(prior, energy, previous, segment, store, document):
    """Keep a credited counter if two verified, equal register readings bracket its last crop."""
    if (not previous or previous.get('needs_confirmation') or previous.get('recover_through_event')
            or not segment or prior.get('status') != 'tracking' or energy['status'] != 'new_baseline'
            or prior['identity'][:3] != ['relative', validate(document)[1], segment]):
        return energy
    display = previous['display']
    if (display.get('method') != METHOD or display.get('status') != 'estimated'
            or not matches_measurement(display, previous['source'])
            or not display['event_id'] < prior['event'] < energy['event']
            or not datetime.fromisoformat(display['measured_at']) < datetime.fromisoformat(prior['at']) < datetime.fromisoformat(energy['at'])
            or [display[k] for k in ('anchor_event_id','anchor_source_sha256','anchor_measured_at')] != energy['identity']
            or Decimal(display['value_ft3']) != Decimal(energy['level'])):
        return energy
    # A late register can be behind the credited crop but on the new side of
    # a real gap. Validate the entire post-gap interval including the crop.
    # Never add a register difference or carry a reading across that gap.
    opening = dict(event=display['event_id'], sha=display['source_sha256'],
                   at=display['measured_at'], level=display['value_ft3'])
    band = dial_path(store, document, opening, energy['event'], energy['sha'], energy['at'], credited=prior)
    if band is None or not band[0] <= Decimal(energy['level']) <= band[1]:
        return energy
    return dict(energy, total=prior['total'], status='tracking')


def payload(record):
    return dict(value_ft3=record["total"] if record["status"]!="new_baseline" else None,
                measured_at=record["at"], event_id=record["event"], since=record["since"],
                status=record["status"], coverage="supported photo intervals only")


def from_interval(prior, snapshot, now, max_age, *, store=None):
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
    opening = None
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
    elif ('level' in prior and prior['identity'][:1] != ['position_repair']
          and obs['anchor_event_id'] < prior['event'] and start < previous):
        band = dial_path(store, doc, prior, head, obs['source_sha256'], obs['captured_at'])
        if band is not None:
            delta = band[0] - Decimal(prior['level'])
            since = previous
    rate = Decimal(str(doc['maximum_rate_per_second']))
    if not 0 <= delta <= Decimal(str((at-since).total_seconds())) * rate:
        return prior
    result = dict(identity=identity, at=obs['captured_at'], event=head, sha=obs['source_sha256'],
                  relative_value=str(value), total=str(Decimal(prior['total'])+delta),
                  status='tracking', since=prior['since'])
    # Persist crop totals in the existing checkpoint transaction. A reset
    # of the relative dial origin can occur inside one continuous segment.
    # Keep totals across that reset, never across a segment or format change.
    if prior['identity'][:3] == identity[:3]:
        credit = {k:prior[k] for k in ('event','sha','at','total')}
        result['recent_credits'] = (prior.get('recent_credits', []) + [credit])[-CREDIT_HISTORY:]
    if 'level' in prior and prior['identity'][:1] != ['position_repair']:
        opening = {k: prior[k] for k in ('identity','event','level','sha','at','total')}
    elif prior['identity'][:3] == identity[:3]:
        opening = prior.get('paired_register')
    if opening and head - opening['event'] <= 512:
        result['paired_register'] = opening
    return result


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


def waiting_after_clock_step(snapshot, track, originals):
    """Permit display of an earlier total only. This is never a path for adding gas."""
    head = snapshot.get('_pending_energy_head')
    pending = snapshot.get('consumption') or snapshot.get('_pending_range') or {}
    segment = snapshot.get('_publication_segment_id')
    if (not originals or type(head) is not int or head != snapshot.get('_timing_event_id')
            or not segment or track.get('needs_confirmation') or track.get('recover_through_event')
            or pending.get('state') != 'pending' or pending.get('segment_id') != segment
            or pending.get('reason') not in ('consumption_waiting_for_recognition',
                                             'consumption_waiting_for_latest_capture')):
        return False
    return _clock_path(snapshot, track, originals, head, segment, pending)


def _clock_path(snapshot, track, originals, head, segment, evidence, baseline=None):
    """Prove one UTC break followed by continuous frames. Never estimate a delta."""
    pending = evidence
    try:
        source = track['source']
        start = source['event_id']
        waiting = pending['event_id']
        if (not matches_measurement(track['display'], source) or not 0 < head-start <= 64
                or type(waiting) is not int or not start <= waiting <= head
                or source['context_id'] != originals.recognition.observation_context
                or pending.get('observation_context') != source['context_id']
                or source['format_id'] != validate(snapshot['format'])[1]
                or pending.get('format_id') != source['format_id']):
            return False
        reason = 'capture_clock_utc_discontinuity'
        with originals.store.connect() as db:
            db.execute('BEGIN')
            if db.execute('SELECT MAX(event_id) FROM capture_events').fetchone()[0] != head:
                return False
            if db.execute('SELECT 1 FROM capture_failure_boundaries WHERE after_event_id BETWEEN ? AND ? LIMIT 1',
                          (start,head)).fetchone():
                return False
            active = db.execute('SELECT first_event FROM consumption_active JOIN consumption_segments USING(segment_id) '
                                'WHERE segment_id=? AND format_id=?',(segment,source['format_id'])).fetchone()
            if not active or active[0] > start+1:
                return False
            if baseline is not None and active[0] != start+1:
                return False
            links = db.execute('SELECT first_event FROM consumption_segment_links '
                               'WHERE first_event>? AND first_event<=?',(start,head)).fetchall()
            if active[0] == start+1:
                if links != [(start+1,)] or not db.execute(
                        'SELECT 1 FROM consumption_segment_links WHERE segment_id=? AND first_event=? '
                        'AND unresolved_gap_reason=?',(segment,start+1,reason)).fetchone():
                    return False
            elif links:
                return False
            rows = db.execute('SELECT e.event_id,e.camera,k.clock_id,k.monotonic_us,f.captured_at,f.sha256 '
                              'FROM capture_events e JOIN frames f USING(camera,frame_id) '
                              'JOIN capture_clocks k USING(camera,frame_id) WHERE e.event_id BETWEEN ? AND ? '
                              'ORDER BY e.event_id',(start,head)).fetchall()
        keys = ('event_id','camera','clock_id','monotonic_us','captured_at','source_sha256')
        latest = snapshot.get('latest') or {}
        if (len(rows) != head-start+1 or rows[0] != tuple(source[k] for k in keys)
                or rows[-1][4:] != (latest.get('captured_at'),latest.get('sha256'))
                or rows[waiting-start][5] != pending['source_sha256']):
            return False
        if baseline is not None:
            current = baseline['source']
            if (not start < current['event_id'] <= head
                    or rows[current['event_id']-start] != tuple(current[k] for k in keys)
                    or rows[1][4:] != (baseline['display']['anchor_measured_at'],
                                       baseline['display']['anchor_source_sha256'])):
                return False
        clocks = [dict(zip(keys,row)) for row in rows]
        # Only one forward UTC adjustment immediately after the last estimate.
        # All newer pairs must be continuous. Keep the original clock rejection.
        return (interval(clocks[0],clocks[1])['reason'] == reason
                and datetime.fromisoformat(rows[1][4]) > datetime.fromisoformat(rows[0][4])
                and all(interval(a,b)['state']=='continuous' for a,b in zip(clocks[1:],clocks[2:])))
    except (sqlite3.Error, OSError, TypeError, ValueError, IndexError, KeyError, OverflowError):
        return False


def clock_baseline_display(snapshot, originals, previous, prior, motion, energy, shown, now, max_age):
    """Keep a previously published total at its old timestamp while the new anchor settles."""
    try:
        if (not originals or not previous or not prior or not shown or not motion
                or energy.get('status') != 'new_baseline' or prior['status'] != 'tracking'
                or energy['total'] != prior['total'] or energy['since'] != prior['since']
                or previous.get('needs_confirmation') or previous.get('recover_through_event')
                or motion.get('needs_confirmation') or motion.get('recover_through_event')
                or not 0 <= (now-datetime.fromisoformat(prior['at'])).total_seconds() <= max_age):
            return None
        counter = payload(prior)
        held = dict(counter, status='held_at_last_reading', reason='capture_clock_utc_discontinuity')
        if shown not in (counter, held):
            return None
        for track, checkpoint in ((previous, prior), (motion, energy)):
            point, source = track['display'], track['source']
            if (point['method'] != METHOD or point['status'] != 'estimated'
                    or not matches_measurement(point, source)
                    or source['context_id'] != originals.recognition.observation_context
                    or source['format_id'] != validate(snapshot['format'])[1]
                    or (point['event_id'], point['source_sha256'], point['measured_at'], str(point['value_ft3']))
                       != (checkpoint['event'], checkpoint['sha'], checkpoint['at'], checkpoint['level'])
                    or [point[k] for k in ('anchor_event_id','anchor_source_sha256','anchor_measured_at')]
                       != checkpoint['identity']):
                return None
        head = snapshot['_timing_event_id']
        segment = snapshot['_publication_segment_id']
        evidence = snapshot.get('consumption') or snapshot.get('_pending_range') or {}
        if (not segment or type(head) is not int or energy['identity'][0] != prior['event']+1
                or evidence.get('segment_id') != segment or originals.store.publication_blocked(head)):
            return None
        if evidence.get('state') == 'pending':
            if (snapshot.get('_pending_energy_head') != head or evidence['event_id'] < energy['event']
                    or evidence.get('reason') not in ('consumption_waiting_for_recognition',
                                                      'consumption_waiting_for_latest_capture')):
                return None
        elif (evidence.get('state') not in ('anchored','estimated','within_noise','bounded','ambiguous')
              or evidence.get('observation_accepted') is not True or evidence.get('event_id') != head
              or head != energy['event']):
            return None
        if _clock_path(snapshot, previous, originals, head, segment, evidence, motion):
            return held
    except (sqlite3.Error, OSError, TypeError, ValueError, IndexError, KeyError, OverflowError):
        return None
    return None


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
