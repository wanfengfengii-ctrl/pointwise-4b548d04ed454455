import os
import unittest

from intake.swaps import STATION_PORT_ENV
from protocol import ApiError, connect, transaction
from tests import classroom, trace


def expect(assertions, fn, code):
    with assertions.assertRaisesRegex(ApiError, '^' + code + '$'):
        fn()


def seed_pending_swap(room, request_id, cut_beat, round_id='R'):
    """直接在领练库登记待续互换（跳过台端两阶段），用于验证提示暂缓语义。"""
    with connect(room.folder / 'coach.sqlite') as db:
        with transaction(db):
            db.execute('INSERT INTO swaps VALUES (?, ?, ?, ?)',
                       (round_id, request_id, str(cut_beat), 'pending'))


def settle_swap(room, request_id, cut_beat, state, round_id='R'):
    with connect(room.folder / 'coach.sqlite') as db:
        with transaction(db):
            db.execute('UPDATE swaps SET state = ? WHERE round_id = ? AND request_id = ?',
                       (state, round_id, request_id))
    assert room.swap(request_id, cut_beat, round_id)['state'] == state


class CoachPending:
    """让领练端通知台端失答，从而在领练库留下待续互换，台端暂不进入暂缓。"""

    def __init__(self, room, request_id, cut_beat):
        self.room = room
        self.request_id = request_id
        self.cut_beat = cut_beat
        self._hidden = None

    def __enter__(self):
        self._hidden = os.environ.pop(STATION_PORT_ENV, None)
        pending = self.room.swap(self.request_id, self.cut_beat)
        assert pending['state'] == 'pending'
        return self

    def __exit__(self, *exc):
        if self._hidden is None:
            os.environ.pop(STATION_PORT_ENV, None)
        else:
            os.environ[STATION_PORT_ENV] = self._hidden
        return False

    def resume(self):
        return self.room.swap(self.request_id, self.cut_beat)


class TestSwapRules(unittest.TestCase):
    def test_sample_one_registered_beta_press_blocks_cut14(self):
        with classroom() as room:
            room.start(14)
            # 乙台已正式登记第14拍实踩，原执暂存、尚未递交领练。
            room.press('B', 14)
            result = room.swap('change14', 14)
            self.assertEqual(result, {'round_id': 'R', 'request_id': 'change14',
                                      'cut_beat': 14, 'state': 'conflict'})
            # 同号重投复领同一结论。
            self.assertEqual(room.swap('change14', 14), result)
            # 同号改拍 409。
            expect(self, lambda: room.swap('change14', 15), 'swap_replay_conflict')
            # 迟交后角色仍按开轮角色。
            room.send('B', [14])
            room.press('A', 14)
            room.send('A', [14])
            members = room.read()['cues'][0]['members']
            self.assertEqual([m['role'] for m in members], ['A', 'B'])
            self.assertEqual([m['station_id'] for m in members], ['alpha', 'beta'])

    def test_input_validation_and_unknown_round(self):
        with classroom() as room:
            room.start(10)
            expect(self, lambda: room.swap('low', 9), 'invalid_cut_beat')
            expect(self, lambda: room.coach('/swap', round_id='nope', request_id='x', cut_beat=10),
                   'round_unknown')
            expect(self, lambda: room.coach('/swap', round_id='R', request_id='x', cut_beat=True),
                   'invalid_integer')
            expect(self, lambda: room.coach('/swap', round_id='R', request_id=' ', cut_beat=10),
                   'invalid_identifier')

    def test_terminal_and_passed_beat_conflict(self):
        with classroom() as room:
            room.start(10)
            room.end('A', 10)
            self.assertEqual(room.swap('ended', 11)['state'], 'conflict')
            room.advance('B', 12)
            self.assertEqual(room.swap('passed', 12)['state'], 'conflict')
            self.assertEqual(room.swap('passed', 12)['state'], 'conflict')
            # 已经换成后新单 conflict（此处虽均为 conflict，验证不占用互换且可独立复领）。
            expect(self, lambda: room.swap('ended', 12), 'swap_replay_conflict')

    def test_successful_swap_once_then_new_request_conflicts(self):
        with classroom() as room:
            room.start(10)
            first = room.swap('one', 12)
            self.assertEqual(first['state'], 'swapped')
            self.assertEqual(room.swap('one', 12), first)
            second = room.swap('two', 13)
            self.assertEqual(second['state'], 'conflict')
            self.assertEqual(room.swap('two', 13), second)
            expect(self, lambda: room.swap('two', 14), 'swap_replay_conflict')

    def test_closed_round_rejects_new_swap(self):
        with classroom() as room:
            room.start(10)
            room.stage('A', 10)
            room.stage('B', 10)
            room.end('A', 10)
            room.end('B', 10)
            room.send('A', [10], ending=True)
            room.send('B', [10], ending=True)
            room.read()
            closed = room.finish()
            self.assertEqual(closed['state'], 'closed')
            self.assertEqual(room.swap('late', 10)['state'], 'conflict')

    def test_swap_busy_only_while_pending_persists(self):
        # 台端无法到达时互换保持待续，另一单 409；配置可达后原号续办成。
        with classroom() as room:
            room.start(10)
            with CoachPending(room, 'p', 11) as pending_swap:
                expect(self, lambda: room.swap('q', 11), 'swap_busy')
                self.assertEqual(room.swap('p', 11)['state'], 'pending')
            self.assertEqual(pending_swap.resume()['state'], 'swapped')

    def test_station_swap_state_machine(self):
        with classroom() as room:
            room.start(10)
            self.assertEqual(room.station_swap('A', 'w', 12, 'prepare'), {'state': 'pending'})
            # 重复 prepare 复领暂缓。
            self.assertEqual(room.station_swap('A', 'w', 12, 'prepare'), {'state': 'pending'})
            expect(self, lambda: room.station_swap('A', 'w', 13, 'prepare'), 'swap_replay_conflict')
            expect(self, lambda: room.station_swap('A', 'w2', 12, 'prepare'), 'swap_busy')
            expect(self, lambda: room.station_swap('A', 'ghost', 12, 'commit'), 'swap_unknown')
            self.assertEqual(room.station_swap('A', 'w', 12, 'commit'), {'state': 'swapped'})
            # 终局后重发幂等。
            self.assertEqual(room.station_swap('A', 'w', 12, 'commit'), {'state': 'swapped'})
            # 已换成台拒绝新的 prepare。
            self.assertEqual(room.station_swap('A', 'w3', 13, 'prepare'), {'state': 'conflict'})

    def test_pending_hold_defers_first_beat_but_replays_receipts(self):
        with classroom() as room:
            room.start(10)
            room.station_swap('A', 'hold', 12, 'prepare')
            # 新的首次动作被暂缓且不登记。
            self.assertEqual(room.press('A', 11), {'state': 'pending'})
            self.assertEqual(room.press('A', 11), {'state': 'pending'})
            # 已经成功的动作仍按原号复领（暂缓前登记）。
            room.station_swap('B', 'hb', 12, 'prepare')
            self.assertEqual(room.station_swap('B', 'hb', 12, 'commit'), {'state': 'swapped'})
            room.press('B', 11)
            self.assertEqual(room.press('B', 11)['request_id'], 'b11')
            # 解除 A 的暂缓后，原请求号可以正式登记。
            room.station_swap('A', 'hold', 12, 'commit')
            saved = room.press('A', 11)
            self.assertEqual(saved['request_id'], 'a11')
            self.assertEqual(room.press('A', 11), saved)

    def test_conflict_releases_hold(self):
        with classroom() as room:
            room.start(10)
            room.station_swap('A', 'hold', 12, 'prepare')
            self.assertEqual(room.press('A', 11), {'state': 'pending'})
            room.station_swap('A', 'hold', 12, 'cancel')
            saved = room.press('A', 11)
            self.assertEqual(saved['request_id'], 'a11')

    def test_role_mapping_uses_fact_beat_and_physical_pairing(self):
        with classroom() as room:
            room.start(13)
            room.stage('A', 13)
            room.stage('B', 13)
            room.send('A', [13])
            room.send('B', [13])
            room.read()
            room.press('A', 14)
            room.advance('B', 14)
            self.assertEqual(room.swap('c14', 14)['state'], 'conflict')
            self.assertEqual(room.swap('c15', 15)['state'], 'swapped')
            room.press('B', 15)
            # 先收 beta 的14确空和15实踩，后收 alpha 的14（迟交按事实拍位定角色）。
            room.send('B', [14, 15])
            room.send('A', [14])
            cue2 = room.read()['cues'][1]
            self.assertEqual([(m['station_id'], m['beat'], m['role']) for m in cue2['members']],
                             [('alpha', 14, 'A'), ('beta', 15, 'A')])

    def test_issued_cues_keep_original_roles_after_swap(self):
        with classroom() as room:
            room.start(13)
            room.stage('A', 13)
            room.stage('B', 13)
            room.send('A', [13])
            room.send('B', [13])
            first = room.read()['cues']
            self.assertEqual([m['role'] for m in first[0]['members']], ['A', 'B'])
            room.swap('cut', 14)
            # 已发行提示序号、成员和角色保留原样。
            self.assertEqual(room.read()['cues'], first)

    def test_pending_swap_defers_cues_touching_cut_beat(self):
        with classroom() as room:
            room.start(10)
            room.advance('A', 10)
            room.press('A', 11)
            room.advance('B', 10)
            room.press('B', 11)
            seed_pending_swap(room, 'hold', 11)
            room.send('A', [10, 11])
            room.send('B', [10, 11])
            # 待续期间，成员在切换拍上的提示暂缓。
            self.assertEqual(room.read()['cues'], [])
            settle_swap(room, 'hold', 11, 'swapped')
            cue = room.read()['cues'][0]
            self.assertEqual([(m['station_id'], m['role']) for m in cue['members']],
                             [('beta', 'A'), ('alpha', 'B')])

    def test_pending_swap_still_allows_earlier_cues(self):
        with classroom() as room:
            room.start(10)
            room.stage('A', 10)
            room.stage('B', 10)
            room.press('A', 11)
            room.press('B', 11)
            room.send('A', [10])
            room.send('B', [10])
            seed_pending_swap(room, 'hold', 11)
            # 切换拍之前的提示照常发行。
            self.assertEqual(trace(room.read()),
                             [[1, 'pair', [['a10', 10], ['b10', 10]]]])
            room.send('A', [11])
            room.send('B', [11])
            # 触及切换拍的第二条暂缓。
            self.assertEqual(trace(room.read()),
                             [[1, 'pair', [['a10', 10], ['b10', 10]]]])
            settle_swap(room, 'hold', 11, 'swapped')
            self.assertEqual(trace(room.read()),
                             [[1, 'pair', [['a10', 10], ['b10', 10]]],
                              [2, 'pair', [['b11', 11], ['a11', 11]]]])

    def test_one_station_rejects_prepare_settles_conflict_and_releases(self):
        with classroom() as room:
            room.start(10)
            # A 台在切换拍上已有正式实踩，prepare 直接拒绝；B 台可暂缓。
            room.press('A', 12)
            result = room.swap('split', 12)
            self.assertEqual(result['state'], 'conflict')
            # B 台收到 cancel，暂缓解除，可正常登记。
            saved = room.press('B', 11)
            self.assertEqual(saved['request_id'], 'b11')

    def test_fact_registered_during_pending_settles_conflict_on_resume(self):
        with classroom() as room:
            room.start(10)
            with CoachPending(room, 'hold', 12):
                # 待续期间，一笔按原资格登记的递交触及切换拍。
                room.advance('A', 11)
                room.press('A', 12)
                room.send('A', [10, 11, 12])
            # 原号续办：领练库已有 12 拍正式实踩，须以冲突结清。
            self.assertEqual(room.swap('hold', 12)['state'], 'conflict')
            # 原动作和原执照继续有效，角色不翻转。
            room.advance('B', 11)
            room.press('B', 12)
            room.send('B', [10, 11, 12])
            members = room.read()['cues'][0]['members']
            self.assertEqual([(m['station_id'], m['role']) for m in members],
                             [('alpha', 'A'), ('beta', 'B')])

    def test_deferred_cue_flips_roles_when_swap_settles(self):
        with classroom() as room:
            room.start(10)
            room.advance('A', 10)
            room.press('A', 11)
            room.advance('B', 10)
            room.press('B', 11)
            seed_pending_swap(room, 'hold', 11)
            room.send('A', [10, 11])
            room.send('B', [10, 11])
            self.assertEqual(room.read()['cues'], [])
            settle_swap(room, 'hold', 11, 'swapped')
            cue = room.read()['cues'][0]
            self.assertEqual([(m['station_id'], m['role']) for m in cue['members']],
                             [('beta', 'A'), ('alpha', 'B')])


if __name__ == '__main__':
    unittest.main()
