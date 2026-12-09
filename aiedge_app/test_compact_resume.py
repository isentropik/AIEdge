import time
import unittest
import json
import struct
from datetime import datetime,timezone
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import patch
from urllib.error import HTTPError

import compact_capture as compact
from capture_recovery import BodyTimeout
import test_compact_capture as fixtures


class Reply(BytesIO):
    status = 200

    def __init__(self, body, metadata, *, truncated=False):
        super().__init__(body)
        self.headers = fixtures.headers(metadata)
        self.truncated = truncated

    def read1(self, count):
        data = super().read(count)
        if not data and self.truncated:
            raise TimeoutError()
        return data

    def read(self, count=-1):
        data = super().read(count)
        if self.truncated and len(data)<count:
            raise TimeoutError()
        return data


class ResumeTests(unittest.TestCase):
    setUp = fixtures.CompactTests.setUp

    def run_capture(self, *, missing=526, feature=True, fault=None, interval=None, anchor='1',
                    header_seconds=0, readiness_seconds=0):
        payload = self.data
        sha = compact.digest(payload)
        self.calls = []
        self.deadlines = []
        self.clock = 1000.
        def advance(seconds):
            self.clock += seconds
        clock = SimpleNamespace(monotonic=lambda:self.clock, sleep=advance, time=time.time)

        def open_request(req, timeout):
            offset = req.get_header('X-aiedge-offset')
            self.calls.append((req.get_method(), req.selector, offset))
            if req.get_method() == 'POST':
                fields = {'Content-Type': 'application/x-aiedge-q25', 'Content-Length': len(payload),
                          'X-AIEdge-Anchor': anchor, 'X-AIEdge-SHA256': sha}
                advance(header_seconds)
                if feature:
                    fields['X-AIEdge-Compact-Replay'] = '1'
                if fault=='slow_headers':
                    advance(9)
                return Reply(payload[:len(payload)-missing], fields, truncated=True)
            self.assertEqual(req.selector, '/api/v1/compact/part')
            self.assertEqual(req.get_header('X-aiedge-sha256'), sha)
            self.deadlines.append(req.aiedge_deadline)
            begin = int(offset)
            body = payload[begin:begin+compact.REPLAY_CHUNK]
            fields = {'Content-Type': 'application/octet-stream', 'Content-Length': len(body),
                      'X-AIEdge-SHA256': sha, 'X-AIEdge-Offset': offset, 'X-AIEdge-Size': len(payload)}
            if fault == 'absent':
                raise HTTPError(req.full_url, 404, 'missing', fixtures.headers({}), BytesIO())
            if fault == 'timeout':
                advance(timeout)
                raise TimeoutError()
            if fault=='slow_headers':
                advance(min(4.5,timeout))
                if timeout<4.5:raise TimeoutError()
            if fault == 'second_chunk_once' and len(self.deadlines)==2:
                advance(timeout)
                raise TimeoutError()
            if fault == 'wrong_bytes':
                body = bytes([body[0] ^ 1]) + body[1:]
            if fault == 'short':
                body = body[:-1]
            if fault == 'short_header':
                body = body[:-1]
                fields['Content-Length'] = len(body)
            if fault in ('partial_timeout','partial_changed','partial_wrong_offset') and len(body)>512:
                body=body[:512]
                if fault=='partial_changed':
                    body=bytes([body[0]^1])+body[1:]
                if fault=='partial_wrong_offset':
                    fields['X-AIEdge-Offset']=str(begin+1)
                advance(1)
                return Reply(body, fields, truncated=True)
            if fault in fields:
                fields[fault] = 'wrong'
            return Reply(body, fields)

        with patch.object(self.camera.opener, 'open', side_effect=open_request), patch.object(compact,'time',clock):
            self.worker.nominal_slot = self.clock - readiness_seconds + compact.LIGHT_SETTLE_SECONDS
            return self.worker.collect(clock.monotonic(),interval=interval)

    def test_retained_body_and_tail_share_one_bounded_window_after_headers(self):
        for anchor in ('1','0','deferred'):
            with self.subTest(anchor=anchor), self.assertRaises(BodyTimeout) as caught:
                self.run_capture(fault='timeout', interval=10, anchor=anchor, header_seconds=6, readiness_seconds=2)
            self.assertEqual(caught.exception.evidence.get('original_retained'), True if anchor=='1' else None)
            self.assertEqual(sum(method=='POST' for method,_,_ in self.calls),1)
            self.assertAlmostEqual(self.clock,1006+compact.REPLAY_PART_SECONDS if anchor=='1' else 1030)

    def test_late_headers_still_allow_verified_tail_of_same_exposure(self):
        self.assertTrue(self.run_capture(interval=10, header_seconds=6.45, readiness_seconds=5.98))
        self.assertEqual([method for method, _, _ in self.calls], ['POST','GET'])
        with self.store.connect() as db:
            self.assertEqual(db.execute('SELECT packet FROM compact_exposures').fetchone(), (self.data,))

    def test_retention_does_not_hide_integrity_failure(self):
        with self.assertRaises(BodyTimeout) as caught:
            self.run_capture(fault='wrong_bytes', interval=10)
        self.assertEqual(caught.exception.replay[0],'digest_mismatch')
        self.assertNotIn('original_retained',caught.exception.evidence)

    def test_orphan_slot_is_credited_only_after_verified_jpeg_and_proof(self):
        from capture import PhotoCoverage
        stamp=datetime(2026,10,2,12,tzinfo=timezone.utc).timestamp()
        coverage=PhotoCoverage(self.camera.origin,10,stamp)
        self.store.photo_coverage=coverage
        frame='a'*32+'-3e8'
        source=compact.digest(self.image)
        proof=compact.digest(self.data)
        with self.store.connect() as db:
            db.execute('INSERT INTO original_proofs VALUES(?,?,?)',(self.camera.origin,9,self.data))
        args=(9,source,len(self.image),self.image,frame,proof)
        with self.assertRaisesRegex(ValueError,'original_image_integrity'):
            self.worker._receipt((*args[:3],b'broken',*args[4:]),time.monotonic()+1)
        self.assertEqual(coverage.missing(stamp+20),2)
        self.assertTrue(self.worker._receipt(args,time.monotonic()+1))
        self.assertTrue(self.worker._receipt(args,time.monotonic()+1))
        self.assertEqual(coverage.missing(stamp+20),1)
        self.assertEqual(self.store.status()['captures'],0)

    def test_recovers_same_exposure_and_original_anchor(self):
        self.assertTrue(self.run_capture())
        self.assertEqual(self.calls, [('POST', '/api/v1/compact', None),
                                     ('GET', '/api/v1/compact/part', str(len(self.data)-526))])
        self.assertEqual(self.worker.timing['compact_bytes_recovered'], 526)
        self.assertTrue(self.worker.timing['compact_replay_available'])
        with self.store.connect() as db:
            self.assertEqual(db.execute('SELECT packet,anchor FROM compact_exposures').fetchall(), [(self.data,1)])

    def test_healthy_response_reports_whether_the_camera_can_replay(self):
        for feature in (False, True):
            with self.subTest(feature=feature):
                self.data, self.image = fixtures.packet(tick=1000+int(feature))
                self.assertTrue(self.run_capture(missing=0, feature=feature))
                self.assertEqual(self.calls, [('POST', '/api/v1/compact', None)])
                self.assertEqual(self.worker.timing['compact_replay_available'], feature)
                self.assertNotIn('compact_bytes_recovered', self.worker.timing)

    def test_zero_prefix_part_reads_share_one_deadline(self):
        self.assertTrue(self.run_capture(missing=len(self.data)))
        self.assertGreater(len(self.deadlines), 1)
        self.assertEqual(len(set(self.deadlines)), 1)
        self.assertEqual(sum(method == 'POST' for method, _, _ in self.calls), 1)

    def test_legacy_camera_preserves_initial_failure(self):
        with self.assertRaises(BodyTimeout) as caught:
            self.run_capture(feature=False)
        self.assertEqual(caught.exception.evidence['received_bytes'], len(self.data)-526)
        self.assertEqual(caught.exception.replay,('not_advertised',len(self.data)-526,0))
        self.assertEqual(len(self.calls), 1)

    def test_failed_recovery_retains_the_exact_transfer_boundary(self):
        for fault in ('absent', 'timeout', 'short', 'short_header', 'wrong_bytes', 'X-AIEdge-Offset',
                      'X-AIEdge-SHA256', 'X-AIEdge-Size', 'Content-Type'):
            with self.subTest(fault=fault), self.assertRaises(BodyTimeout) as caught:
                self.run_capture(fault=fault)
            self.assertEqual(caught.exception.evidence, {'stage':'compact_body', 'expected_bytes':len(self.data),
                             'received_bytes':len(self.data)-526, 'expected_sha256':compact.digest(self.data)})
            methods=[method for method, _, _ in self.calls]
            if fault in ('timeout','short'):
                self.assertGreater(methods.count('GET'),1)
                self.assertLessEqual(self.clock,1000+compact.COMPACT_CYCLE_SECONDS)
                reason='timeout' if fault=='timeout' else 'short_body'
            else:
                self.assertEqual(methods,['POST','GET'])
                reason={'absent':'http_404','wrong_bytes':'digest_mismatch'}.get(fault,'invalid_response')
            self.assertEqual(methods.count('POST'),1)
            offset={'wrong_bytes':len(self.data),'short':len(self.data)-1}.get(fault,len(self.data)-526)
            self.assertEqual(caught.exception.replay,(reason,offset,methods.count('GET')))
            self.assertEqual(self.store.status()['captures'], 0)

    def test_interrupted_range_resumes_at_the_first_missing_byte(self):
        self.assertTrue(self.run_capture(missing=2500,fault='partial_timeout'))
        begin=len(self.data)-2500
        self.assertEqual([int(o) for m,_,o in self.calls if m=='GET'],list(range(begin,len(self.data),512)))
        self.assertEqual(sum(m=='POST' for m,_,_ in self.calls),1)
        with self.store.connect() as db:
            self.assertEqual(db.execute('SELECT packet FROM compact_exposures').fetchall(),[(self.data,)])
        self.assertLessEqual(self.clock,1000+compact.COMPACT_CYCLE_SECONDS)

    def test_incomplete_part_identity_and_assembled_digest_are_enforced(self):
        for fault,reason in [('partial_changed','digest_mismatch'),('partial_wrong_offset','invalid_response')]:
            with self.subTest(fault=fault), self.assertRaises(BodyTimeout) as caught:
                self.run_capture(missing=2500,fault=fault)
            self.assertEqual(caught.exception.replay[0],reason)
            self.assertEqual(self.store.status()['captures'], 0)

    def test_slow_post_headers_inform_replay_budget_for_each_offset(self):
        self.assertTrue(self.run_capture(missing=2500,fault='slow_headers'))
        offsets=[int(o) for m,_,o in self.calls if m=='GET']
        self.assertEqual(offsets,[len(self.data)-2500,len(self.data)-2500+compact.REPLAY_CHUNK])
        self.assertLessEqual(self.clock,1000+compact.COMPACT_CYCLE_SECONDS)

    def test_slow_exchange_gives_the_next_ready_response_an_uninterrupted_window(self):
        import threading
        from camera_status import ReadinessTransportError
        from test_camera_status import READY
        self.camera.fast_readiness=True
        self.assertTrue(self.run_capture(missing=0,fault='slow_headers',interval=10))
        budgets=[]
        def status(camera,header_deadline,absolute):
            available=header_deadline-self.clock
            budgets.append(available)
            self.clock+=min(7,available)
            if available<7:raise ReadinessTransportError('waiting_for_headers',TimeoutError())
            return READY
        with patch('time.monotonic',side_effect=lambda:self.clock), patch('camera_status._get_status',side_effect=status):
            self.assertEqual(self.camera.scheduled_readiness(threading.Event()),READY)
        self.assertEqual(budgets,[10])

    def test_transient_failure_repeats_only_unverified_chunk(self):
        self.assertTrue(self.run_capture(missing=2500,fault='second_chunk_once'))
        prefix=len(self.data)-2500
        offsets=[int(o) for m,_,o in self.calls if m=='GET']
        self.assertEqual(offsets,[prefix,prefix+compact.REPLAY_CHUNK,prefix+compact.REPLAY_CHUNK])
        self.assertEqual(self.worker.timing['compact_bytes_recovered'],2500)
        self.assertEqual(self.store.status()['captures'],1)

    def test_scheduled_tail_reads_overlap_but_retry_only_unverified_bytes(self):
        from threading import Barrier, Lock
        prefix = self.data[:-3305]
        sha = compact.digest(self.data)
        evidence = dict(stage='compact_body', expected_bytes=len(self.data), received_bytes=len(prefix),
                        expected_sha256=sha)
        failure = compact.PartialCompact(evidence,{},prefix,reset=False)
        for mode in ('valid','short_first','late_tail','corrupt_tail'):
            with self.subTest(mode=mode):
                rendezvous = Barrier(2)
                lock = Lock()
                calls = []
                end_offset = len(prefix)+compact.REPLAY_CHUNK
                def get(camera,path,*,deadline,limit,replay_total,headers):
                    self.assertEqual(path,'/api/v1/compact/part')
                    offset = int(headers['X-AIEdge-Offset'])
                    with lock:
                        calls.append(offset)
                        first_pair = len(calls)<=2
                    if first_pair:
                        rendezvous.wait(timeout=3)
                    body = self.data[offset:offset+limit]
                    if first_pair and offset==end_offset:
                        if mode=='late_tail':raise TimeoutError()
                        if mode=='corrupt_tail':body=bytes([body[0]^1])+body[1:]
                    if first_pair and offset==len(prefix) and mode=='short_first':
                        body=body[:512]
                    return {},body
                start = time.monotonic()
                with patch.object(compact,'request',side_effect=get):
                    if mode=='corrupt_tail':
                        with self.assertRaises(compact.PartialCompact):
                            compact.resume_compact(self.camera,failure,start+20,slot_end=start+5)
                        self.assertEqual(failure.replay[0],'digest_mismatch')
                    else:
                        self.assertEqual(compact.resume_compact(self.camera,failure,start+20,slot_end=start+5),
                                         self.data)
                self.assertCountEqual(calls[:2],[len(prefix),end_offset])
                if mode=='late_tail':self.assertEqual(calls[2:],[end_offset])
                if mode=='short_first':self.assertEqual(calls[2:],[len(prefix)+512])

    def test_preheader_timeout_matches_only_one_proven_original_inside_its_request(self):
        from capture import Collector
        import capture_recovery as recovery
        from test_capture_continuation import Camera,configure
        fake=Camera([])
        fake.origin=self.camera.origin
        collector=configure(Collector(self.store,fake,10))
        clock='a'*32
        exposures=[]
        def acquire():
            # Simulate a transfer taking time on both sides of the exposure.
            # A zero-duration fake can put it exactly on the request boundary.
            time.sleep(.005)
            stamp=datetime.now(timezone.utc)
            tick=int(stamp.timestamp()*1_000_000)
            exposures.append((stamp,tick))
            if len(exposures)==2:
                time.sleep(.005)
                raise recovery.RequestTimeout()
            return self.image,{'X-AIEdge-Frame-Id':f'{clock}-{tick:x}','X-AIEdge-SHA256':compact.digest(self.image),
                               'X-AIEdge-Clock-Id':clock,'X-AIEdge-Capture-Monotonic-Us':str(tick),
                               'X-AIEdge-Captured-At':stamp.isoformat()}
        with patch.object(fake,'capture',side_effect=acquire):
            collector.once()
            collector.once()
            attempt=collector.transfer_attempt
            collector.once()
            collector.once()
        self.assertEqual(len(exposures),3)
        def save_original(seq,tick,stamp):
            packet,jpeg=fixtures.packet(tick=tick)
            n=struct.unpack('>I',packet[:4])[0]
            meta=json.loads(packet[4:4+n])
            meta['captured_at']=stamp.isoformat()
            header=json.dumps(meta,separators=(',',':')).encode()
            packet=struct.pack('>I',len(header))+header+packet[4+n:]
            proof=compact.digest(packet)
            with self.store.connect() as db:
                db.execute('INSERT INTO original_proofs VALUES(?,?,?)',(fake.origin,seq,packet))
            self.assertTrue(self.worker._receipt((seq,compact.digest(jpeg),len(jpeg),jpeg,meta['frame_id'],proof),time.monotonic()+5))
        def record():
            with self.store.connect() as db:return recovery.continuation_record(db,attempt)
        self.assertNotIn('recovered_original',record())
        at,tick=exposures[1]
        save_original(6655,tick,at)
        linked=record()
        self.assertEqual(linked['recovered_original']['sequence'],6655)
        self.assertEqual(linked['recovered_original']['captured_at'],at.isoformat())
        self.assertTrue(linked['unknown_outcome_preserved'])
        self.assertIsNone(linked['gap_delta'])
        page=self.store.history()['items']
        self.assertEqual(len(page),2)
        self.assertEqual(page[-1]['recovered_originals_after'],[dict(attempt_id=attempt,**linked['recovered_original'])])
        with self.store.connect() as db:
            self.assertEqual(db.execute('SELECT outcome,event_id FROM continuous_capture_outcomes WHERE attempt_id=?',(attempt,)).fetchone(),('unknown',None))
            # Retention or damaged proof cannot create an association.
            db.execute('SAVEPOINT badproof')
            db.execute("UPDATE original_proofs SET packet=x'00' WHERE seq=6655")
            self.assertIsNone(compact.recovered_request_original(db,attempt))
            db.execute('ROLLBACK TO badproof')
            # A conflicting clock projection must veto the match.
            db.execute('SAVEPOINT clock_change')
            db.execute("UPDATE frames SET captured_at='2020-01-01T00:00:00+00:00' WHERE frame_id=?",(page[0]['frame_id'],))
            self.assertIsNone(compact.recovered_request_original(db,attempt))
            db.execute('ROLLBACK TO clock_change')
        save_original(6656,tick+1,at)
        self.assertNotIn('recovered_original',record())
        self.assertNotIn('recovered_originals_after',self.store.history()['items'][-1])
