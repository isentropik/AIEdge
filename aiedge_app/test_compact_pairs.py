"""Bounded recovery of a scheduled packet with four remaining ranges."""
from concurrent.futures import Future
from types import SimpleNamespace
import threading
import time
import unittest
from unittest.mock import patch

import compact_capture as compact
from test_compact_tail import sized_packet


class PairTests(unittest.TestCase):
    def recover(self, mode='normal', size=6750, *, scheduled=True):
        # The maximum two-range tail exceeds the fixture's JSON padding limit.
        # This unit checks byte assembly only. The live-sized case uses a valid packet.
        packet = sized_packet(size) if size <= 6750 else bytes(i % 251 for i in range(size))
        partial = compact.PartialCompact(
            dict(stage='compact_body', expected_bytes=len(packet), received_bytes=354,
                 expected_sha256=compact.digest(packet)), {}, packet[:354], reset=False)
        calls = []
        paired = threading.Barrier(2, timeout=3)
        cutoff = time.monotonic() + 3.375
        lock = threading.Lock()
        self.calls = calls

        def fetch(camera, state, offset, deadline):
            self.assertIs(state, partial)
            self.assertLessEqual(deadline, cutoff)
            with lock:
                prior = calls.count(offset)
                calls.append(offset)
            data = packet[offset:offset+2048]
            if mode == 'short_first' and offset == 354:
                data = data[:1024]
            if mode == 'short_third' and offset == 4450:
                data = data[:1800]
            if mode == 'conflict' and offset == 4450:
                data = data[:1900]
            if mode == 'conflict' and offset == 6350:
                data = data[:200]
            if offset in (4450, 6498) and mode == 'normal' and scheduled and size > 6498:
                paired.wait()
            if offset == 6498:
                if mode in ('corrupt','conflict'):
                    data = bytes([data[0] ^ 1]) + data[1:]
                if mode == 'invalid':
                    raise ValueError('compact_replay_metadata')
                if mode == 'retry' and not prior:
                    raise TimeoutError()
            return {}, data

        with patch.object(compact, '_fetch_range', side_effect=fetch):
            result = compact.resume_compact(None, partial, cutoff,
                                            slot_end=cutoff+.25 if scheduled else None)
        self.assertEqual(result, packet)
        return calls

    def test_final_two_reads_overlap_with_shared_deadline(self):
        for size in (6499, 6750, 8546):
            with self.subTest(size=size):
                calls = self.recover(size=size)
                self.assertCountEqual(calls[:2], [354,2402])
                self.assertCountEqual(calls[2:], [4450,6498])

    def test_three_ranges_have_no_extra_get(self):
        self.assertCountEqual(self.recover(size=6498), [354,2402,4450])

    def test_no_parallelism_outside_scheduled_replay(self):
        self.assertEqual(self.recover(scheduled=False), [354,2402,4450,6498])

    def test_short_first_pair_and_short_third_preserve_prefix(self):
        self.assertCountEqual(self.recover('short_first'), [354,2402,1378,4450,6498])
        self.assertCountEqual(self.recover('short_third'), [354,2402,4450,6498,6250])

    def test_bad_metadata_overlap_or_hash_cannot_commit(self):
        for mode in ('invalid','conflict','corrupt'):
            with self.subTest(mode=mode), self.assertRaises(compact.PartialCompact) as caught:
                self.recover(mode)
            self.assertEqual(caught.exception.replay[0],
                             'digest_mismatch' if mode=='corrupt' else 'invalid_response')
            self.assertEqual(caught.exception.replay[2], len(self.calls))

    def test_transient_tail_timeout_retries_only_missing_suffix(self):
        self.assertCountEqual(self.recover('retry'), [354,2402,4450,6498,6498])


    def test_completed_suffix_joined_at_cutoff_without_further_io(self):
        packet = sized_packet(6724)
        for mode in ('complete','pending','conflict','corrupt','short'):
            partial = compact.PartialCompact(
                dict(stage='compact_body',expected_bytes=len(packet),received_bytes=2914,
                     expected_sha256=compact.digest(packet)),{},packet[:2914],reset=False)
            future = Future()
            if mode == 'pending': future.result = lambda: self.fail('waited beyond cutoff')
            chunk = bytearray(packet[4962:])
            if mode == 'conflict': chunk[0] ^= 1
            if mode == 'corrupt': chunk[-1] ^= 1
            if mode == 'short': chunk.pop()
            if mode != 'pending': future.set_result(({}, bytes(chunk)))
            clock = SimpleNamespace(t=0.)
            clock.monotonic = lambda: clock.t
            calls = []

            def get(camera,state,offset,until):
                self.assertLess(clock.t, until)
                calls.append(offset)
                if offset == 2914:
                    clock.t = 2.811
                    return {}, packet[offset:3784]
                self.assertEqual(offset,3784)
                clock.t = 3.201
                return {}, packet[offset:5166]

            def read():
                return compact._resume_ranges(None,partial,3.2,4,4962,future,3.2)

            with patch.object(compact,'_fetch_range',side_effect=get), patch.object(compact,'time',clock):
                if mode == 'complete':
                    self.assertEqual(read(),packet)
                else:
                    with self.assertRaises(compact.PartialCompact) as raised:
                        read()
                    self.assertEqual(raised.exception.replay[0],
                        {'conflict':'invalid_response','corrupt':'digest_mismatch'}.get(mode,'deadline'))
            self.assertEqual(calls,[2914,3784])

    def test_stalled_nearly_complete_range_reserves_retry_time(self):
        data = sized_packet(6732)
        sha = compact.digest(data)
        metadata = {'Content-Type':'application/octet-stream','X-AIEdge-SHA256':sha,
                    'X-AIEdge-Size':'6732','X-AIEdge-Offset':'3938','Content-Length':'2048'}
        import test_compact_capture as fixtures
        deadlines = []
        chunks = iter((data[3938:5832],b''))
        reply = SimpleNamespace(headers=fixtures.headers(metadata),set_body_deadline=deadlines.append,
                                read1=lambda remaining:next(chunks))
        with patch.object(compact,'time',SimpleNamespace(monotonic=lambda:3.)):
            self.assertEqual(compact.read_replay_part(reply,metadata,6732,2048,4.9),data[3938:5832])
        self.assertEqual(deadlines,[3.45])

    def test_first_silent_get_cannot_consume_the_final_pair_budget(self):
        packet = sized_packet(6740)
        partial = compact.PartialCompact(dict(stage='compact_body',expected_bytes=6740,
                  received_bytes=2914,expected_sha256=compact.digest(packet)),{},packet[:2914],reset=False)
        calls=[]
        def fetch(camera, state, offset, deadline):
            calls.append((offset,deadline))
            if offset==2914 and calls.count((offset,deadline))==1 and deadline<3:
                raise TimeoutError()
            if offset==4962:
                return {},packet[4962:6344]
            return {},packet[offset:offset+2048]
        clock = SimpleNamespace(monotonic=lambda:0.,sleep=lambda _:None)
        with patch.object(compact,'time',clock),patch.object(compact,'_fetch_range',side_effect=fetch):
            self.assertEqual(compact.resume_compact(None,partial,3,slot_end=3.25),packet)
        self.assertCountEqual(calls,[(2914,3*.55),(2914,3),(4962,3),(6344,3)])

    def test_partial_last_response_only_shortens_idle_close_to_end(self):
        import test_compact_capture as fixtures
        data = sized_packet(6740)
        metadata = {'Content-Type':'application/octet-stream','X-AIEdge-SHA256':compact.digest(data),
                    'X-AIEdge-Size':'6740','X-AIEdge-Offset':'4962','Content-Length':'1778'}
        for received,idle in ((1382,.45),(500,1.5)):
            deadlines=[]
            chunks=iter((data[4962:4962+received],b''))
            reply=SimpleNamespace(headers=fixtures.headers(metadata),set_body_deadline=deadlines.append,
                                  read1=lambda remaining:next(chunks))
            with patch.object(compact,'time',SimpleNamespace(monotonic=lambda:0.)):
                self.assertEqual(len(compact.read_replay_part(reply,metadata,6740,1778,3)),received)
            self.assertEqual(deadlines,[idle])
