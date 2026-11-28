from cues.pairing import CueMember, make_cue_draft, partner_beats, press_order_key
from intake.evidence import confirmed_presses, get_beat_evidence, missing_beats
from intake.swaps import get_pending_swap, get_swapped_swap
from lesson.seating import ROLES


def _role_for(roles, station, beat, swap):
    original = roles[station]
    if swap is not None and beat >= swap.cut_beat:
        return 'B' if original == 'A' else 'A'
    return original


def decide_next_cue(db, snapshot, used):
    roles = {station: role for role, station in snapshot.stations.items()}
    swap = get_swapped_swap(db, snapshot.round_id)
    pending = get_pending_swap(db, snapshot.round_id)
    candidates = (
        CueMember(fact.station_id, _role_for(roles, fact.station_id, fact.beat, swap),
                  fact.beat, fact.event_id)
        for fact in confirmed_presses(db, snapshot.round_id)
        if (fact.station_id, fact.event_id) not in used
    )
    first = min(candidates, key=press_order_key, default=None)
    if first is None:
        return None
    for role in ROLES:
        station = snapshot.stations[role]
        last_earlier = first.beat if role < first.role else first.beat - 1
        if missing_beats(db, snapshot, station, snapshot.start_beat, last_earlier):
            return None
    other_station = next(station for station in snapshot.stations.values()
                         if station != first.station_id)
    draft = make_cue_draft(first)
    for beat in partner_beats(first):
        fact = get_beat_evidence(db, snapshot, other_station, beat)
        if fact.kind in ('unknown', 'pending_press'):
            return None
        if fact.kind == 'press' and (other_station, fact.event_id) not in used:
            partner = CueMember(other_station, _role_for(roles, other_station, beat, swap),
                                beat, fact.event_id)
            draft = make_cue_draft(first, partner)
            break
    # 待续互换期间，成员拍位会因互换结果改角色的提示暂缓发行。
    if pending is not None and any(member.beat >= pending.cut_beat for member in draft.members):
        return None
    return draft
