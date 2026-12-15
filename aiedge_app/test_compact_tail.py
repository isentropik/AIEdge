"""Scheduled compact reads with more than two replay ranges still outstanding."""
import struct
import threading
import time
import unittest
from types import SimpleNamespace
from unittest.mock import patch

import compact_capture as compact
import test_compact_capture as fixtures
from test_compact_resume import Reply


def sized_packet(length):
    # Add insignificant JSON space, keeping the profile, JPEGs and all hashes valid.
    data, _ = fixtures.packet()
    header, = struct.unpack('>I', data[:4])
    extra = length - len(data)
    assert extra >= 0 and header + extra <= 4092
    return struct.pack('>I', header+extra) + b' '*extra + data[4:]


class TailTests(unittest.TestCase):
    setUp = fixtures.CompactTests.setUp

    def scripted(self, mode, headers_at=4.5, prefix=1890):
        packet = sized_packet(6739)
        sha = compact.digest(packet)
        calls, deadlines, phases = [], [], {}
        tick = 1000.
        lock = threading.Lock()

        def advance_to(t):
            nonlocal tick
            with lock:
                tick = max(tick,t)

        class Stalled(Reply):
            def set_body_deadline(self, t):
                self.until = t

            def read1(self, count):
                if self.tell() >= len(self.getvalue()):
                    advance_to(self.until)
                    raise TimeoutError()
                return super().read1(count)

        def opened(req, timeout):
            if req.get_method()=='POST':
                calls.append('POST')
                advance_to(1000.+headers_at)
                r = Stalled(packet[:prefix], {'Content-Type':'application/x-aiedge-q25',
                    'Content-Length':len(packet), 'X-AIEdge-Anchor':'1',
                    'X-AIEdge-Compact-Replay':'1', 'X-AIEdge-SHA256':sha})
            else:
                self.assertEqual(req.selector,'/api/v1/compact/part')
                self.assertEqual(req.get_header('X-aiedge-sha256'),sha)
                offset = int(req.get_header('X-aiedge-offset'))
                calls.append(offset)
                deadlines.append(req.aiedge_deadline)
                body = packet[offset:offset+2048]
                meta = {'Content-Type':'application/octet-stream','Content-Length':len(body),
                        'X-AIEdge-Size':len(packet),'X-AIEdge-Offset':offset,'X-AIEdge-SHA256':sha}
                if mode=='silent' and offset>=5832:
                    advance_to(req.aiedge_deadline)
                    raise TimeoutError()
                if offset==3938 and mode!='clean':
                    body = body[:1894]
                    if mode=='corrupt':
                        body = bytes([body[0]^1])+body[1:]
                    r = Stalled(body,meta)
                else:
                    if mode=='wrong_offset' and offset>=5832:
                        meta['X-AIEdge-Offset']=offset-1
                    r = Reply(body,meta)
            r.until = req.aiedge_deadline
            return r

        self.worker.nominal_slot = tick+compact.LIGHT_SETTLE_SECONDS
        clock = SimpleNamespace(monotonic=lambda:tick,time=time.time,sleep=lambda s:advance_to(tick+s))
        with patch.object(compact,'time',clock),patch.object(self.camera.opener,'open',side_effect=opened):
            try:
                self.worker.collect(tick,interval=10,reserve_link=True,phases=phases)
                result,offset = 'verified',len(packet)
            except compact.PartialCompact as failed:
                result,offset,_ = failed.replay
        with self.store.connect() as db:
            count, = db.execute('SELECT count(*) FROM capture_events').fetchone()
            saved = db.execute('SELECT packet,packet_sha FROM compact_exposures').fetchall()
        self.assertEqual(calls.count('POST'),1)
        self.assertEqual(count,int(result=='verified'))
        self.assertEqual(saved,[(packet,sha)] if count else [])
        return dict(result=result,offset=offset,calls=calls,commits=count,seconds=round(tick-1000,4),
                    deadline=round(max(deadlines)-1000,4),sha256=sha)

    def test_partial_second_range_leaves_time_for_missing_bytes(self):
        r = self.scripted('stalled')
        self.assertEqual(r['result'],'verified')
        self.assertCountEqual(r['calls'][1:],[1890,3938,5832])
        self.assertLess(r['seconds'],9.75)
        self.assertEqual(r['deadline'],9.75)

    def test_even_with_late_headers_the_body_window_is_shared(self):
        r = self.scripted('stalled',headers_at=8)
        self.assertEqual(r['result'],'verified')
        self.assertEqual(r['deadline'],12)
        self.assertLess(r['seconds'],12)

    def test_silent_tail_stays_unknown_at_original_deadline(self):
        with patch('lifecycle.lifecycle_event') as log:
            r = self.scripted('silent')
        self.assertEqual(log.call_args.args,('compact_replay_failed',))
        fields = log.call_args.kwargs
        self.assertEqual((fields['offset'],fields['expected_bytes']),(5832,6739))
        self.assertCountEqual([x['offset'] for x in fields['reads']],[1890,3938,5832])
        self.assertEqual(fields['reads'][-1]['received'],0)
        self.assertNotIn(r['sha256'],str(fields))
        self.assertIn(r['result'],('timeout','deadline'))
        self.assertEqual((r['offset'],r['seconds'],r['commits']),(5832,9.75,0))

    def test_logging_error_cannot_change_the_failure(self):
        with patch('lifecycle.lifecycle_event',side_effect=BrokenPipeError()):
            r = self.scripted('wrong_offset')
        self.assertEqual((r['result'],r['commits']),('invalid_response',0))

    def test_corrupted_partial_range_cannot_commit(self):
        self.assertEqual(self.scripted('corrupt')['result'],'digest_mismatch')

    def test_wrong_offset_after_short_read_cannot_commit(self):
        self.assertEqual(self.scripted('wrong_offset')['result'],'invalid_response')

    def test_three_ranges_use_only_two_simultaneous_gets(self):
        packet = sized_packet(6739)
        sha = compact.digest(packet)
        prefix = packet[:1890]
        partial = compact.PartialCompact(dict(expected_bytes=len(packet),expected_sha256=sha,
            stage='compact_body',received_bytes=len(prefix)),{},prefix,reset=False)
        both = threading.Barrier(2)
        calls = []
        def read(camera,path,*,deadline,limit,replay_total,headers):
            offset = int(headers['X-AIEdge-Offset'])
            self.assertEqual(limit,min(2048,len(packet)-offset))
            self.assertEqual(headers['X-AIEdge-SHA256'],sha)
            calls.append(offset)
            if offset in (1890,3938):
                both.wait(timeout=3)
            else:
                self.assertEqual(both.n_waiting,0)
            return {},packet[offset:offset+limit]
        start = time.monotonic()
        with patch.object(compact,'request',side_effect=read):
            self.assertEqual(compact.resume_compact(self.camera,partial,start+4,slot_end=start+5),packet)
        self.assertCountEqual(calls[:2],[1890,3938])
        self.assertEqual(calls[2:],[5986])
