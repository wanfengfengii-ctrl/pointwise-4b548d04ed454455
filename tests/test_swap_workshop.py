import unittest
from concurrent.futures import ThreadPoolExecutor
from http.client import RemoteDisconnected

from protocol import ApiError
from swap_fixture import workshop
from tests import trace


class TestSwapWorkshop(unittest.TestCase):
    def test_lost_reply_resumes_and_restart_replays_terminal(self):
        with workshop() as (room, relays, restart), ThreadPoolExecutor(max_workers=2) as calls:
            room.start(13)
            room.stage('A', 13)
            room.stage('B', 13)
            room.send('A', [13])
            room.send('B', [13])
            room.read()

            # 领练通知 A 台 prepare 后断线，互换保持待续。
            with relays['A'].pause('/swap', phase='after', drop=True) as gate:
                future = calls.submit(room.swap, 's15', 15)
                self.assertTrue(gate.reached.wait(5))
                # A 台已持久化暂缓：首次拍动作返回 pending 且不登记。
                self.assertEqual(room.act('A', 'press', 14, 'a14'), {'state': 'pending'})
                self.assertEqual(room.act('A', 'press', 14, 'a14'), {'state': 'pending'})
            first = future.result(timeout=8)
            self.assertEqual(first['state'], 'pending')

            # 同号续办办成。
            self.assertEqual(room.swap('s15', 15)['state'], 'swapped')
            # 暂缓解除，原请求号正式登记。
            self.assertEqual(room.press('A', 14)['request_id'], 'a14')

            # 重开 A 台后同号复领同一终局。
            restart('A')
            self.assertEqual(room.swap('s15', 15)['state'], 'swapped')
            # 同号改拍 409。
            with self.assertRaisesRegex(ApiError, '^swap_replay_conflict$'):
                room.swap('s15', 16)
            # 一轮只能换成一次，新单冲突且可独立复领。
            self.assertEqual(room.swap('other', 16)['state'], 'conflict')
            self.assertEqual(room.swap('other', 16)['state'], 'conflict')

    def test_station_restart_keeps_pending_hold(self):
        with workshop() as (room, relays, restart), ThreadPoolExecutor(max_workers=2) as calls:
            room.start(12)
            # A 台收到 prepare 后断线：A 已落库暂缓，领练收不到 A 的回包而待续。
            with relays['A'].pause('/swap', phase='after', drop=True) as gate:
                future = calls.submit(room.swap, 'hold', 13)
                self.assertTrue(gate.reached.wait(5))
                # A 台已持久化暂缓，但领练整体仍待续。
                self.assertEqual(room.press('A', 12), {'state': 'pending'})
                restart('A')
                # 重启后暂缓仍在（新请求号仍被暂缓）。
                self.assertEqual(room.act('A', 'press', 12, 'a12-late'), {'state': 'pending'})
                # 同号复领仍返回同一暂缓响应，不补登记。
                self.assertEqual(room.press('A', 12), {'state': 'pending'})
            self.assertEqual(future.result(timeout=8)['state'], 'pending')
            self.assertEqual(room.swap('hold', 13)['state'], 'swapped')
            # 解暂缓后，暂缓期间被拦的新请求号现在可以正式登记。
            saved = room.act('A', 'press', 12, 'a12-late')
            self.assertEqual(saved['request_id'], 'a12-late')
            self.assertEqual(room.act('A', 'press', 12, 'a12-late'), saved)

    def test_sample_two_end_to_end_with_late_delivery(self):
        with workshop() as (room, relays, restart):
            room.start(13)
            room.stage('A', 13)
            room.stage('B', 13)
            room.send('A', [13])
            room.send('B', [13])
            self.assertEqual(trace(room.read()),
                             [[1, 'pair', [['a13', 13], ['b13', 13]]]])

            room.press('A', 14)
            room.advance('B', 14)
            # 从14换角拒绝（beta 已通过14）。
            self.assertEqual(room.swap('change14', 14)['state'], 'conflict')
            # 改用新请求号从15换角，办成。
            self.assertEqual(room.swap('change15', 15)['state'], 'swapped')

            room.press('B', 15)
            # 领练先收 beta 的14确空与15实踩，后收 alpha 的14。
            room.send('B', [14, 15])
            room.send('A', [14])
            cue2 = room.read()['cues'][1]
            self.assertEqual([(m['station_id'], m['beat'], m['role']) for m in cue2['members']],
                             [('alpha', 14, 'A'), ('beta', 15, 'A')])

            # 两台实踩16，alpha 先递交，等 beta 补齐。
            room.advance('A', 15)
            room.press('A', 16)
            room.press('B', 16)
            room.end('A', 16)
            room.end('B', 16)
            room.send('A', [15, 16], ending=True)
            self.assertEqual(len(room.read()['cues']), 2)
            room.send('B', [16], ending=True)
            cue3 = room.read()['cues'][2]
            self.assertEqual([(m['station_id'], m['beat'], m['role']) for m in cue3['members']],
                             [('beta', 16, 'A'), ('alpha', 16, 'B')])

            # 结课按原序复领三条双人提示。
            closed = room.finish()
            self.assertEqual(closed['state'], 'closed')
            self.assertEqual(closed['totals'], {'pair': 3, 'single': 0})
            restart('coach')
            self.assertEqual(room.finish('get'), closed)


if __name__ == '__main__':
    unittest.main()
