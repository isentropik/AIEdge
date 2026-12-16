"""Publish durable segment-relative consumption, never infer an omitted value."""
import math,re
from datetime import datetime,timezone
from reading_format import validate

MODES=('reading','consumption','gas_consumption')

def finite(value):
    try:return type(value) in (int,float) and math.isfinite(value)
    except OverflowError:return False

def configuration(identity,document,interval,mode,reading_discovery):
    if mode not in MODES:raise ValueError('invalid_mqtt_output_mode')
    topic,base,cfg=reading_discovery(identity,document,interval)
    if mode=='reading':return topic,base,cfg
    validate(document)
    if mode=='gas_consumption' and document['unit'] not in ('ft3','m3','L'):
        raise ValueError('mqtt_gas_unit_invalid')
    unique=cfg['unique_id']+'_'+mode
    base+='/'+mode
    cfg.update(name='Observed gas consumption' if mode=='gas_consumption' else 'Observed consumption',
               unique_id=unique,state_topic=base+'/state',json_attributes_topic=base+'/attributes',
               availability_topic=base+'/availability',state_class='total',
               last_reset_value_template='{{ value_json.last_reset }}')
    if mode=='gas_consumption':cfg['device_class']='gas'
    return 'homeassistant/sensor/'+unique+'/config',base,cfg

def _fresh_observation(snapshot,max_age,clock,states):
    doc=snapshot.get('format');c=snapshot.get('consumption');frame=snapshot.get('latest')
    if not isinstance(doc,dict) or not isinstance(c,dict) or not isinstance(frame,dict):return None
    try:_,revision=validate(doc)
    except (ValueError,TypeError,KeyError):return None
    # An explicit rate assumption is required; cadence alone cannot rule out turns.
    rate=doc.get('maximum_rate_per_second')
    if not finite(rate) or rate<=0:return None
    if c.get('state') not in states or c.get('observation_accepted') is not True:return None
    event=snapshot.get('_timing_event_id')
    if type(event) is not int or event<1 or type(c.get('event_id')) is not int or c['event_id']!=event:return None
    segment=c.get('segment_id')
    if not isinstance(segment,str) or not re.fullmatch('[a-f0-9]{32}',segment):return None
    if segment!=snapshot.get('_publication_segment_id') or c.get('format_id')!=revision or c.get('unit')!=doc['unit']:return None
    digest=frame.get('sha256')
    if not isinstance(digest,str) or not re.fullmatch('[a-f0-9]{64}',digest) or c.get('source_sha256')!=digest:return None
    if c.get('through_captured_at')!=frame.get('captured_at'):return None
    value,lo,hi=c.get('value'),c.get('minimum'),c.get('maximum')
    if not all(finite(x) for x in (lo,hi)) or not 0<=lo<=hi or c.get('upper_unbounded') is not False:return None
    try:
        captured=datetime.fromisoformat(frame['captured_at'].replace('Z','+00:00'))
        anchor=datetime.fromisoformat(c['anchor_captured_at'].replace('Z','+00:00'))
        if captured.tzinfo is None or anchor.tzinfo is None or anchor>captured:return None
        if not 0<=((clock or datetime.now(timezone.utc))-captured).total_seconds()<=max_age:return None
    except (ValueError,TypeError,KeyError,AttributeError):return None
    if c['state']=='anchored' and (value!=0 or lo!=0 or hi!=0 or anchor!=captured):return None
    # A gap belongs to the segment boundary. Publish no invented bridging delta.
    return dict(value=value,last_reset=anchor.astimezone(timezone.utc).isoformat(),
                captured_at=frame['captured_at'],source_sha256=digest,format_id=revision,
                segment_id=segment,event_id=event,minimum=lo,maximum=hi,
                maximum_rate_per_second=rate,unresolved_gap=c.get('unresolved_gap'),
                coverage='observed_segment_only',accuracy_verified=False)

def fresh_consumption(snapshot,max_age,clock=None):
    obs=_fresh_observation(snapshot,max_age,clock,('anchored','estimated'))
    if obs and finite(obs['value']) and obs['minimum']<=obs['value']<=obs['maximum']:
        return obs

def _register_hundreds(absolute, register_limit):
    """Return the absolute register truncated to 100 ft³ only if every candidate agrees."""
    if not isinstance(absolute,dict) or absolute.get('unit')!='ft3':
        return None
    if absolute.get('provenance')!='temporal_consumption_bounds':
        return None
    bounds=absolute.get('bounds')
    if not isinstance(bounds,dict) or bounds.get('state')!='bounded' or bounds.get('wraps_register') is not False:
        return None
    ranges=bounds.get('ranges')
    if not isinstance(ranges,list) or not 1<=len(ranges)<=256:
        return None
    bucket=None
    for band in ranges:
        if not isinstance(band,dict):
            return None
        lo,hi=band.get('lower'),band.get('upper')
        if not finite(lo) or not finite(hi) or not 0<=lo<=hi<register_limit:
            return None
        hundreds=int(lo)//100
        if int(hi)//100!=hundreds or (bucket is not None and hundreds!=bucket):
            return None
        bucket=hundreds
    return bucket*100

def fresh_range(snapshot,max_age,clock=None):
    """Report the outer limits of the current segment, including disjoint possibilities."""
    from decimal import Decimal, ROUND_FLOOR, ROUND_CEILING
    obs=_fresh_observation(snapshot,max_age,clock,('bounded','ambiguous','within_noise','estimated','anchored'))
    if obs is None:return None
    obs.pop('value')
    obs['segment_started_at']=obs.pop('last_reset')
    unit=snapshot['consumption']['unit']
    if unit=='ft3':
        register=_register_hundreds(snapshot['consumption'].get('absolute'),snapshot['format']['dials'][0]['value_per_revolution'])
        if register is not None:
            obs['register_ft3']=register
            obs['register_resolution_ft3']=100
    lower=(Decimal(str(obs['minimum']))*100).to_integral_value(rounding=ROUND_FLOOR)/100
    upper=(Decimal(str(obs['maximum']))*100).to_integral_value(rounding=ROUND_CEILING)/100
    symbol={'ft3':'ft³','m3':'m³'}.get(unit,unit)
    obs['label']=f"{lower:.2f}–{upper:.2f} {symbol}"
    obs['interpretation']=snapshot['consumption']['state']
    return obs


def publication_range(snapshot, store, max_age, read_snapshot, clock=None):
    """Recheck only if the pending record was superseded before range publication."""
    changed = []
    found = pending_segment_range(snapshot, store, max_age, clock, changed=changed)
    if found is not None or not changed or not callable(read_snapshot):
        return found
    # No read transaction is held here. The new snapshot rechecks admission
    # and has its own photo identity. Never retry the meter or Energy write.
    current = read_snapshot()
    old_head = snapshot['_timing_event_id']
    head = current.get('_timing_event_id')
    if (type(head) is not int or not old_head <= head <= old_head + 1
            or current.get('_publication_segment_id') != snapshot['_publication_segment_id']
            or current.get('format') != snapshot['format']
            or (head == old_head and current.get('latest') != snapshot['latest'])):
        return None
    previous = snapshot.get('consumption') or snapshot.get('_pending_range')
    result = current.get('consumption') or current.get('_pending_range')
    if not result or result.get('observation_context') != previous.get('observation_context'):
        return None
    bounds = fresh_range(current, max_age, clock)
    if bounds is None:
        return pending_segment_range(current, store, max_age, clock)
    # The absolute register publisher already ran on the first snapshot.
    bounds.pop('register_ft3', None)
    bounds.pop('register_resolution_ft3', None)
    return bounds


def pending_segment_range(snapshot, store, max_age, clock=None, *, changed=None):
    """Find the latest accounted bounds while a newer exposure awaits recognition."""
    import json, sqlite3
    from tracked_gas import uninterrupted
    head = snapshot.get('_pending_energy_head')
    segment = snapshot.get('_publication_segment_id')
    pending = snapshot.get('consumption')
    if pending is None:
        pending = snapshot.get('_pending_range')
    if not isinstance(pending, dict):
        return None
    waiting = pending.get('event_id')
    reason = pending.get('reason')
    frame = snapshot.get('latest') or {}
    doc = snapshot.get('format') or {}
    if (store is None or type(head) is not int or head != snapshot.get('_timing_event_id')
            or not segment or doc.get('unit') != 'ft3' or pending.get('state') != 'pending'
            or type(waiting) is not int or not 0 < waiting <= head
            or reason not in ('consumption_waiting_for_recognition', 'consumption_waiting_for_latest_capture')
            or pending.get('segment_id') != segment or not frame.get('sha256')
            or not pending.get('source_sha256')):
        return None
    try:
        revision = validate(doc)[1]
        if pending.get('format_id') != revision:
            return None
        with store.connect() as db:
            db.execute('BEGIN')
            row = db.execute(
                'SELECT r.event_id, e.camera, k.clock_id, k.monotonic_us, f.captured_at, f.sha256, '
                'CASE WHEN length(CAST(r.result AS BLOB))<=65536 THEN r.result END '
                'FROM consumption_records r JOIN capture_events e ON e.event_id=r.event_id '
                'JOIN frames f ON f.camera=e.camera AND f.frame_id=e.frame_id '
                'JOIN capture_clocks k ON k.camera=e.camera AND k.frame_id=e.frame_id '
                'WHERE r.segment_id=? AND r.event_id>=? AND r.event_id<=? '
                'ORDER BY r.event_id DESC LIMIT 1', (segment, head-64, head)).fetchone()
            if not row or not row[6]:
                return None
            source = dict(zip(('event_id','camera','clock_id','monotonic_us','captured_at','source_sha256'), row))
            source['format_id'] = revision
            current = db.execute('SELECT f.captured_at,f.sha256 FROM capture_events e '
                                 'JOIN frames f USING(camera,frame_id) WHERE e.event_id=?',(head,)).fetchone()
            if current != (frame.get('captured_at'), frame['sha256']):
                return None
            if waiting == head:
                if frame['sha256'] != pending['source_sha256']:
                    return None
            else:
                identity = db.execute('SELECT f.sha256 FROM capture_events e '
                                      'JOIN frames f USING(camera,frame_id) WHERE e.event_id=?',
                                      (waiting,)).fetchone()
                if identity != (pending['source_sha256'],):
                    return None
            result = json.loads(row[6])
            if not isinstance(result,dict) or result.get('observation_context') != pending.get('observation_context'):
                return None
            # Reuse the original event, hash and timestamp. Never republish the
            # old absolute register or use a range to advance Energy or totals.
            previous = dict(snapshot, consumption=result, _timing_event_id=row[0],
                            latest=dict(captured_at=row[4],sha256=row[5]))
            bounds = fresh_range(previous, max_age, clock)
            if bounds is None:
                return None
            newest = db.execute('SELECT MAX(event_id) FROM capture_events').fetchone()[0]
            if newest not in (head, head + 1) or not uninterrupted(db, source, newest, segment):
                return None
            # A newer capture or completed observation can invalidate the
            # caller's pending identity even though the ledger is continuous.
            if (newest > head or row[0] >= head or row[0] > waiting
                    or (reason == 'consumption_waiting_for_recognition' and row[0] == waiting)):
                if changed is not None:
                    changed.append(True)
                return None
            if reason == 'consumption_waiting_for_latest_capture' and row[0] != waiting:
                return None
            bounds.pop('register_ft3', None)
            bounds.pop('register_resolution_ft3', None)
            bounds['pending_event_id'] = waiting
            return bounds
    except (sqlite3.Error, OSError, TypeError, ValueError, KeyError, OverflowError):
        return None
