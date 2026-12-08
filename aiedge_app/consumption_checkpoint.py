"""Restart relative accounting at a durable observation without changing its interpretation."""
import base64
import ctypes
from decimal import Decimal, InvalidOperation
from hashlib import sha256
import json
from pathlib import Path

from accounting_native import AccountingNative


def digest(data):
    return sha256(data).hexdigest()


def frame(db,event):
    row=db.execute('SELECT e.camera,f.captured_at,c.clock_id,c.monotonic_us,f.sha256 '
                   'FROM capture_events e JOIN frames f USING(camera,frame_id) '
                   'LEFT JOIN capture_clocks c USING(camera,frame_id) WHERE e.event_id=?',(event,)).fetchone()
    if not row:
        raise ValueError('checkpoint_capture_missing')
    return dict(zip(('camera','captured_at','clock_id','monotonic_us'),row[:4])),row[4]


class Checkpoints:
    def __init__(self,original,library):
        path=Path(library)
        companion=path.with_name(path.stem+'_checkpoint'+path.suffix)
        self.native=original
        self.codec=None
        if companion.is_file():
            # Both libraries compile the same observation implementation. Keep
            # the original engine fingerprint for old ledger and selector IDs.
            self.native=AccountingNative(companion)
            self.codec=self.native.lib
            self.codec.aiedge_checkpoint_size.restype=ctypes.c_size_t
            self.size=self.codec.aiedge_checkpoint_size()
            if not 0<self.size<=8192:raise ValueError('checkpoint_codec_size')
            for fn in (self.codec.aiedge_checkpoint_read,self.codec.aiedge_checkpoint_write):
                fn.argtypes=[ctypes.c_void_p,ctypes.c_void_p,ctypes.c_size_t]
                fn.restype=ctypes.c_int
        self.generation=0
        self.input_generation=0

    def schema(self,db):
        db.execute('CREATE TABLE IF NOT EXISTS consumption_checkpoints('
                   'segment_id TEXT PRIMARY KEY, event_id INTEGER NOT NULL,generation INTEGER NOT NULL,'
                   'body TEXT,sha TEXT,input_generation INTEGER NOT NULL DEFAULT 0)')
        first = ('(SELECT s.first_event FROM consumption_segments s '
                 'WHERE s.segment_id=consumption_checkpoints.segment_id)')
        span = f'BETWEEN {first} AND consumption_checkpoints.event_id'
        # A boundary after N governs whether observation N+1 can continue.
        boundary = f'BETWEEN {first}-1 AND consumption_checkpoints.event_id-1'
        record = f'segment_id=OLD.segment_id AND OLD.event_id {span}'
        by_frame = ('EXISTS(SELECT 1 FROM capture_events e WHERE e.camera=OLD.camera '
                    f'AND e.frame_id=OLD.frame_id AND e.event_id {span})')
        events = {
            'consumption_records':record,
            'consumption_accepted_full_observations':record,
            'capture_events':f'OLD.event_id {span}',
            'event_recognition_bindings':f'OLD.event_id {span}',
            'event_recognition_requests':f'OLD.event_id {span}',
            'capture_failure_boundaries':f'OLD.after_event_id {boundary}',
            'failures':('EXISTS(SELECT 1 FROM capture_failure_boundaries b WHERE b.failure_id=OLD.rowid '
                        f'AND b.after_event_id {boundary})'),
            'frames':by_frame, 'capture_clocks':by_frame,
            'inference':('EXISTS(SELECT 1 FROM frames f JOIN capture_events e USING(camera,frame_id) '
                         f'WHERE f.sha256=OLD.sha256 AND e.event_id {span})'),
            'event_recognition_cache':('EXISTS(SELECT 1 FROM event_recognition_bindings b WHERE '
                                       'b.source_sha=OLD.source_sha AND b.pipeline=OLD.pipeline '
                                       f'AND b.mask_sha=OLD.mask_sha AND b.event_id {span})'),
        }
        # Consumption initializes this schema in one write transaction. Replace old
        # definitions on upgrade without invalidating previously verified checkpoints.
        for obsolete in ('checkpoint_new_boundary_INSERT','checkpoint_new_boundary_UPDATE','checkpoint_late_clock'):
            db.execute(f'DROP TRIGGER IF EXISTS {obsolete}')
        for table, old in events.items():
            if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone():
                continue
            changes = 'generation=generation+1,body=NULL,sha=NULL'
            if table not in ('consumption_records','consumption_accepted_full_observations'):
                changes += ',input_generation=input_generation+1'
            new = old.replace('OLD.', 'NEW.')
            conditions = {'UPDATE':f'({old}) OR ({new})', 'DELETE':old}
            if table in ('capture_failure_boundaries','capture_clocks'):
                conditions['INSERT'] = new
            for operation, where in conditions.items():
                name = f'checkpoint_{table}_{operation}'
                sql = (f'CREATE TRIGGER {name} AFTER {operation} ON {table} BEGIN '
                       f'UPDATE consumption_checkpoints SET {changes} WHERE {where}; END')
                saved = db.execute("SELECT sql FROM sqlite_master WHERE type='trigger' AND name=?", (name,)).fetchone()
                if saved and saved[0] == sql:
                    continue
                if saved:
                    db.execute(f'DROP TRIGGER {name}')
                db.execute(sql)

    def legacy(self,db,worker):
        # An anchored tracker carries hidden turn alternatives. Only the empty
        # tracker has an exact representation in the older ledger format.
        segment=worker.segment['segment_id']
        if not worker.observation_context or db.execute('SELECT 1 FROM consumption_accepted_full_observations '
                'WHERE segment_id=? LIMIT 1',(segment,)).fetchone():return
        first=worker.segment['first_event']
        lo,hi,count=db.execute('SELECT min(event_id),max(event_id),count(*) FROM consumption_records '
                               'WHERE segment_id=?',(segment,)).fetchone()
        if lo!=first or hi<=first or count!=hi-first+1:return
        bad=db.execute("""SELECT 1 FROM consumption_records r
            LEFT JOIN capture_events e USING(event_id) LEFT JOIN frames f USING(camera,frame_id)
            LEFT JOIN capture_clocks c ON c.camera=e.camera AND c.frame_id=e.frame_id
            LEFT JOIN event_recognition_bindings b ON b.event_id=r.event_id AND b.pipeline=? AND b.context=?
            WHERE r.segment_id=? AND CASE WHEN NOT json_valid(r.result) THEN 1 ELSE
               json_extract(result,'$.state') IS NOT 'unavailable'
               OR json_extract(result,'$.reason') NOT IN ('consumption_partial_requires_full_anchor','consumption_positions_contradict_bounds')
               OR json_type(result,'$.reason') IS NOT 'text'
               OR json_type(result,'$.observation_accepted') IS NOT 'false'
               OR json_type(result,'$.anchor_captured_at') IS NOT NULL
               OR json_extract(result,'$.segment_id') IS NOT r.segment_id
               OR json_extract(result,'$.event_id') IS NOT r.event_id
               OR f.sha256 IS NULL OR json_extract(result,'$.source_sha256') IS NOT f.sha256
               OR json_extract(result,'$.event_observation.camera') IS NOT e.camera
               OR json_extract(result,'$.event_observation.captured_at') IS NOT f.captured_at
               OR json_extract(result,'$.event_observation.clock_id') IS NOT c.clock_id
               OR json_extract(result,'$.event_observation.monotonic_us') IS NOT c.monotonic_us
               OR b.source_sha IS NOT f.sha256 OR json_extract(result,'$.event_observation.request_sha256') IS NOT b.request_sha
               OR json_extract(result,'$.event_observation.context_id') IS NOT ?
               OR json_extract(result,'$.format_id') IS NOT ? END LIMIT 1""",
               (worker.document['pipeline_id'],worker.observation_context,segment,
                worker.observation_context,worker.segment['format_id'])).fetchone()
        if not bad:
            # Recompute the final row with the normal pipeline and compare it
            # byte-for-byte with its durable decision before saving a checkpoint.
            worker.previous,_=frame(db,hi-1)
            worker.cursor=hi-1

    def restore(self,db,worker):
        segment=worker.segment['segment_id']
        entry=db.execute('SELECT event_id,generation,CASE WHEN length(body)<=131072 THEN body END,sha,input_generation '
                         'FROM consumption_checkpoints WHERE segment_id=?',(segment,)).fetchone()
        self.generation=entry[1] if entry else 0
        self.input_generation=entry[4] if entry else 0
        if not entry:
            self.legacy(db,worker)
            return False
        event,_,body,checksum,_=entry
        if not isinstance(body,str) or digest(body.encode())!=checksum:
            return False
        # A checkpoint is disposable. A malformed record in the authoritative
        # ledger will still be rejected during normal replay.
        try:
            return self._load(db,worker,event,json.loads(body))
        except (ValueError,KeyError,TypeError,IndexError,InvalidOperation,RecursionError,OverflowError):
            return False

    def _load(self,db,worker,event,data):
        segment=worker.segment['segment_id']
        if (data['version']!=1 or data['segment']!=worker.segment or data['context']!=worker.observation_context or
                data['event']!=event or data['engine']!=worker.engine or data['generation']!=self.generation):return False
        prior,source=frame(db,event)
        row=db.execute('SELECT result FROM consumption_records WHERE segment_id=? AND event_id=?',(segment,event)).fetchone()
        if not row or not isinstance(row[0],str) or digest(row[0].encode())!=data['record'] or prior!=data['previous']:return False
        state=json.loads(row[0])
        if state['event_id']!=event or state['source_sha256']!=source or state['segment_id']!=segment:return False
        if type(data['observations']) is not int or data['observations']<0:
            return False
        bands=data['temporal']
        if bands is not None:
            bands=[(Decimal(lo),Decimal(hi)) for lo,hi in bands]
            if any(not lo.is_finite() or not hi.is_finite() or lo>hi for lo,hi in bands):
                return False
        anchor=data['anchor']
        latest_full=data['latest_full']
        if anchor is None:
            if any(value is not None for value in (latest_full,bands,data['native'])) or data['observations']:
                return False
        else:
            if (not isinstance(anchor,dict) or type(anchor.get('event_id')) is not int or
                    not worker.segment['first_event']<=anchor['event_id']<=event or
                    (latest_full is not None and (type(latest_full) is not int or not anchor['event_id']<=latest_full<=event))):
                return False
            saved_anchor,_=frame(db,anchor['event_id'])
            if any(anchor[key]!=saved_anchor[key] for key in ('captured_at','camera','monotonic_us')):
                return False
            if not self.codec or data['codec']!=self.native.identity:return False
            blob=base64.b64decode(data['native'],validate=True)
            if len(blob)!=self.size or not self.codec.aiedge_checkpoint_read(worker.tracker.handle,blob,len(blob)):return False
        worker.anchor=data['anchor']
        worker.latest_accepted_full=data['latest_full']
        worker.absolute.anchor=bands
        worker.absolute.observations=data['observations']
        worker.cursor,worker.previous,worker.state=event,prior,state
        return True

    def save(self,db,worker,event,encoded):
        if worker.anchor is not None and not self.codec:return
        segment=worker.segment['segment_id']
        current=db.execute('SELECT event_id,generation,input_generation FROM consumption_checkpoints WHERE segment_id=?',(segment,)).fetchone()
        if not current:
            self.input_generation=0
        elif current[2]!=self.input_generation:
            # A source photo, a clock or a failure boundary was corrected.
            from consumption import SegmentChanged
            raise SegmentChanged()
        elif current[1]!=self.generation:
            # Selector feedback may lose its acceptance witness, forcing a new
            # full reading. Continue evaluating new observations normally, but
            # only a worker that verified the edited ledger may checkpoint it.
            return
        if current and current[0]>event:return
        previous,_=frame(db,event)
        blob=None
        if worker.anchor is not None:
            buffer=ctypes.create_string_buffer(self.size)
            if not self.codec.aiedge_checkpoint_write(worker.tracker.handle,buffer,self.size):
                raise ValueError('checkpoint_native_state_unavailable')
            blob=base64.b64encode(buffer.raw).decode('ascii')
        bands=worker.absolute.anchor
        body=json.dumps(dict(version=1,segment=worker.segment,context=worker.observation_context,
                engine=worker.engine,event=event,generation=self.generation,previous=previous,
                record=digest(encoded.encode()),anchor=worker.anchor,latest_full=worker.latest_accepted_full,
                native=blob,codec=self.native.identity if self.codec else None,
                temporal=None if bands is None else [[str(lo),str(hi)] for lo,hi in bands],
                observations=worker.absolute.observations),sort_keys=True,separators=(',',':'),allow_nan=False)
        db.execute('INSERT INTO consumption_checkpoints(segment_id,event_id,generation,body,sha) VALUES(?,?,?,?,?) ON CONFLICT(segment_id) DO UPDATE SET '
                   'event_id=excluded.event_id,body=excluded.body,sha=excluded.sha',
                   (segment,event,self.generation,body,digest(body.encode())))
