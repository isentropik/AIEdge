"""Apply a single reviewed absolute-register replay before the publisher emits its next state."""
import hashlib
import json
import sqlite3
from contextlib import closing
from pathlib import Path

from reconcile import EvidenceStore, rebuild

REQUEST_DIGEST = '255052e45604ad51a547e662af18b4510c201e5b57618f18827cb63bdf35f55b'
REQUEST_FILE = Path('/media/aiedge-register-repair/request.json')
POSITION_FILE = REQUEST_FILE.with_name('verified-position.json')
POSITION_DIGEST = 'f07f19cfcedb5df6eb562eee3f77233a88f92146d41ab4aede7e9032c42a0e47'


def apply_verified_position(register_path, identity, document, request_path=None):
    """Restore an archive-proved position without adding the correction to consumption."""
    from absolute_motion import start
    from daily_constraints import number
    from dial_travel import advance_band, phases
    from reading_format import validate

    request_path = POSITION_FILE if request_path is None else request_path
    if not request_path.is_file():
        return 'no_request'
    with request_path.open('rb') as stream:
        payload = stream.read(16385)
    if hashlib.sha256(payload).hexdigest() != POSITION_DIGEST:
        raise ValueError('unrecognized position proof')
    proof = json.loads(payload)
    source = proof['source']
    fmt = validate(document)[1]
    if source['format_id'] != fmt or proof['pipeline'] != document['pipeline_id']:
        raise ValueError('position proof format changed')
    path = Path(register_path)
    with closing(sqlite3.connect(path.resolve().as_uri()+'?mode=rw', uri=True, timeout=1)) as db, db:
        db.execute('BEGIN IMMEDIATE')
        db.execute('CREATE TABLE IF NOT EXISTS register_position_repairs (identity TEXT, digest TEXT, '
                   'previous_record TEXT NOT NULL, PRIMARY KEY(identity,digest))')
        if db.execute('SELECT 1 FROM register_position_repairs WHERE identity=? AND digest=?',
                      (identity,POSITION_DIGEST)).fetchone():
            return 'already_applied'
        row = db.execute('SELECT record FROM nominal_register WHERE identity=?',(identity,)).fetchone()
        if not row:
            raise ValueError('missing previous meter')
        record = json.loads(row[0])
        track = record['absolute_motion']
        if (record['source_identity'] != hashlib.sha256(source['camera'].encode()).hexdigest()
                or track['source']['context_id'] != source['context_id'] or record['format_id'] != fmt
                or track['anchor']['source_sha256'] not in proof['expected_anchors']):
            raise ValueError('meter or previous anchor differs')
        event = source['event_id']
        band = tuple(map(number, proof['band_ft3']))
        with EvidenceStore(path.with_name('captures.sqlite3')).connect() as ledger:
            sample = phases(ledger,event,event,document,source).get(event)
        turn = number(document['dials'][-1]['value_per_revolution'])
        if not sample or sample[0] != source or advance_band(band,sample[1],turn,0) != band:
            raise ValueError('archived position differs from this exposure')
        record['absolute_motion'] = start(source,[band],band[0],previous=band[0],limit=band[1]-band[0],
                                          verified_minimum=band[0])
        if track['display']['event_id'] > event:
            record['absolute_motion']['recover_through_event'] = track['display']['event_id']
        energy = record.get('tracked_gas')
        if energy and 'level' in energy:
            # A later recovery can select the very same photo on a different turn.
            # Give the first corrected absolute measurement a fresh Energy baseline.
            record['tracked_gas'] = dict(energy,identity=['position_repair',POSITION_DIGEST])
        db.execute('UPDATE nominal_register SET record=? WHERE identity=?',
                   (json.dumps(record,allow_nan=False),identity))
        db.execute('INSERT INTO register_position_repairs VALUES(?,?,?)',(identity,POSITION_DIGEST,row[0]))
        return 'applied'


def apply_request(register_path, document, request_path=REQUEST_FILE):
    if not request_path.is_file():
        return 'no_request'
    with request_path.open('rb') as stream:
        data = stream.read(16385)
    if hashlib.sha256(data).hexdigest() != REQUEST_DIGEST:
        raise ValueError('unexpected repair request')
    request = json.loads(data)
    identity = request['identity']
    path = Path(register_path)
    with closing(sqlite3.connect(path.resolve().as_uri()+'?mode=rw', uri=True)) as db:
        if db.execute("SELECT 1 FROM sqlite_master WHERE name='meter_repair_receipts'").fetchone():
            if db.execute("SELECT 1 FROM meter_repair_receipts WHERE request_hash=?", (REQUEST_DIGEST,)).fetchone():
                return 'already_applied'
        row = db.execute('SELECT record FROM nominal_register WHERE identity=?', (identity,)).fetchone()
        if not row:
            raise ValueError('checkpoint missing')
        before = json.loads(row[0])
        motion = before['absolute_motion']
        for field, expected in request['expected_old_anchor'].items():
            if motion['display'].get(field) != expected:
                raise ValueError('current anchor differs from the reviewed branch')
        points = []
        corrected = rebuild(EvidenceStore(path.with_name('captures.sqlite3')), document,
                            request['pre_gap'], before, request['anchor'], motion['source'],
                            request['attempt'], on_point=points.append)
        reference = request['reference']
        matches = [point for point in points if point['event_id'] == reference['event_id']]
        if len(matches) != 1 or any(matches[0].get(k) != value for k,value in reference.items()):
            raise ValueError('8:43 replay differs from the reviewed exposure')
        after = json.dumps(dict(before,absolute_motion=corrected), allow_nan=False)
        with db:
            db.execute('BEGIN IMMEDIATE')
            if db.execute('UPDATE nominal_register SET record=? WHERE identity=? AND record=?',
                          (after, identity, row[0])).rowcount != 1:
                raise ValueError('publisher checkpoint changed during replay')
            db.execute('CREATE TABLE IF NOT EXISTS meter_repair_receipts '
                       '(request_hash TEXT PRIMARY KEY, identity TEXT NOT NULL, before_record TEXT NOT NULL, '
                       'after_record TEXT NOT NULL, points TEXT NOT NULL)')
            db.execute('INSERT INTO meter_repair_receipts VALUES (?,?,?,?,?)',
                       (REQUEST_DIGEST, identity, row[0], after, json.dumps(points,separators=(',',':'))))
    return 'applied'
