"""同轮互换领拍角色的端到端演示。

按 SWAP.md 的两个请求样例，通过真实环回 HTTP 服务展示：
  1. 乙台已正式登记第14拍时，从14拍互换被拒（同号复领同一结论）；
  2. 新轮次中从14换角被拒后，改用新请求号从15换角办成（改约）；
  3. 迟交事实按拍位解释角色，互换后的实际提示成员与角色；
  4. 签课与原号复领的结课结果。
"""
import json

from swap_fixture import workshop
from tests import trace


def emit(stage, value):
    print(stage + ' ' + json.dumps(value, ensure_ascii=True, sort_keys=True))


def main():
    with workshop() as (room, relays, restart):
        # 样例一：14 开场，乙台先登记第14拍，原执暂存。
        room.start(14)
        beta_receipt = room.press('B', 14)
        emit('demo.staged_beta_press', beta_receipt)
        rejected = room.swap('change14', 14)
        emit('demo.swap_cut14_rejected', rejected)
        assert rejected['state'] == 'conflict'
        replayed = room.swap('change14', 14)
        emit('demo.swap_cut14_replay', replayed)
        assert replayed == rejected
        # 两台补交第14拍，角色仍为开轮角色。
        room.send('B', [14])
        room.press('A', 14)
        room.send('A', [14])
        emit('demo.cues_after_rejection', trace(room.read()))

    with workshop() as (room, relays, restart):
        # 样例二：13 开场。
        room.start(13)
        room.stage('A', 13)
        room.stage('B', 13)
        room.send('A', [13])
        room.send('B', [13])
        emit('demo.first_cue', trace(room.read()))

        # alpha 实踩14暂存；beta 已通过14且14确空：从14换角拒绝。
        room.press('A', 14)
        room.advance('B', 14)
        refused = room.swap('change14', 14)
        emit('demo.swap_cut14_refused_second_round', refused)
        assert refused['state'] == 'conflict'

        # 改用新请求号从15换角，两台在15前均可办理：办成。
        changed = room.swap('change15', 15)
        emit('demo.swap_cut15_accepted', changed)
        assert changed['state'] == 'swapped'

        room.press('B', 15)
        # 领练先收 beta 的14确空与15实踩，后收 alpha 的14（迟交按事实拍位定角色）。
        room.send('B', [14, 15])
        room.send('A', [14])
        cues = room.read()
        emit('demo.cues_after_late_delivery', trace(cues))
        cue2 = cues['cues'][1]
        assert [(m['station_id'], m['beat'], m['role']) for m in cue2['members']] == \
            [('alpha', 14, 'A'), ('beta', 15, 'A')]

        # 两台实踩16；alpha 先递交时领练等待 beta 的16。
        room.advance('A', 15)
        room.press('A', 16)
        room.press('B', 16)
        room.end('A', 16)
        room.end('B', 16)
        room.send('A', [15, 16], ending=True)
        emit('demo.waiting_for_beta16', trace(room.read()))
        room.send('B', [16], ending=True)
        emit('demo.final_cues', trace(room.read()))

        # 签课并按原号复领原序与计数。
        closed = room.finish()
        emit('demo.closed_recap', {'totals': closed['totals'], 'cues': trace(closed)})
        assert closed['totals'] == {'pair': 3, 'single': 0}
        restart('coach')
        reopened = room.finish('get')
        emit('demo.recap_replay', {'totals': reopened['totals'], 'cues': trace(reopened)})
        assert reopened == closed

    print('SWAP DEMO OK')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
