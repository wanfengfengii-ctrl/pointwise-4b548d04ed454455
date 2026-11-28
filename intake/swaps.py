import json
import os
from dataclasses import dataclass
from http.client import HTTPException

from lesson.rounds import get_round
from protocol import ApiError, identifier, integer, post, transaction
from recap.archive import recap_id_for_round


SCHEMA = '''
CREATE TABLE IF NOT EXISTS swaps (
    round_id TEXT NOT NULL REFERENCES rounds(round_id),
    request_id TEXT NOT NULL,
    cut_beat TEXT NOT NULL,
    state TEXT NOT NULL CHECK (state IN ('pending','swapped','conflict')),
    PRIMARY KEY (round_id, request_id)
);
'''

STATION_PORT_ENV = 'POINTWISE_STATION_PORTS'


@dataclass(frozen=True)
class SwapRecord:
    round_id: str
    request_id: str
    cut_beat: int
    state: str

    def wire(self):
        return {'round_id': self.round_id, 'request_id': self.request_id,
                'cut_beat': self.cut_beat, 'state': self.state}


def _find_swap(db, round_id, request_id):
    row = db.execute('''
        SELECT cut_beat, state FROM swaps WHERE round_id = ? AND request_id = ?
    ''', (round_id, request_id)).fetchone()
    if row is None:
        return None
    return SwapRecord(round_id, request_id, int(row[0]), row[1])


def get_pending_swap(db, round_id):
    row = db.execute('''
        SELECT request_id, cut_beat FROM swaps WHERE round_id = ? AND state = 'pending'
    ''', (round_id,)).fetchone()
    return None if row is None else SwapRecord(round_id, row[0], int(row[1]), 'pending')


def get_swapped_swap(db, round_id):
    row = db.execute('''
        SELECT request_id, cut_beat FROM swaps WHERE round_id = ? AND state = 'swapped'
    ''', (round_id,)).fetchone()
    return None if row is None else SwapRecord(round_id, row[0], int(row[1]), 'swapped')


def _save(db, record):
    db.execute('INSERT INTO swaps VALUES (?, ?, ?, ?)',
               (record.round_id, record.request_id, str(record.cut_beat), record.state))


def _set_state(db, record, state):
    db.execute('UPDATE swaps SET state = ? WHERE round_id = ? AND request_id = ?',
               (state, record.round_id, record.request_id))
    return SwapRecord(record.round_id, record.request_id, record.cut_beat, state)


def _round_closed(db, round_id):
    return recap_id_for_round(db, round_id) is not None


def _local_conflict(db, snapshot, cut_beat):
    # 任一台已在领练端正式登记结束。
    if db.execute('SELECT 1 FROM endings WHERE round_id = ? LIMIT 1',
                  (snapshot.round_id,)).fetchone() is not None:
        return True
    # 正式实踩或确空（已通过）到达切换拍或其后。pending_press 只是通知，不算凭据。
    return db.execute('''
        SELECT 1 FROM received_beats
        WHERE round_id = ? AND kind IN ('press', 'empty') AND CAST(beat AS INTEGER) >= ?
        LIMIT 1
    ''', (snapshot.round_id, cut_beat)).fetchone() is not None


def _station_ports():
    raw = os.environ.get(STATION_PORT_ENV)
    if not raw:
        return {}
    try:
        table = json.loads(raw)
    except (ValueError, TypeError):
        return {}
    return table if isinstance(table, dict) else {}


def _call_station(snapshot, station_id, record, phase):
    port = _station_ports().get(station_id)
    if port is None:
        return None
    try:
        return post(port, '/swap', {'round_id': snapshot.round_id, 'station_id': station_id,
                                    'request_id': record.request_id, 'cut_beat': record.cut_beat,
                                    'phase': phase})
    except (OSError, HTTPException, ApiError):
        return None


def _prepare_stations(db, snapshot, record):
    """返回 True 表示两台都已暂缓；False 表示有台拒绝；None 表示失答待续。"""
    prepared = []
    for station_id in snapshot.stations.values():
        reply = _call_station(snapshot, station_id, record, 'prepare')
        if reply is None:
            return None
        state = reply.get('state')
        if state == 'conflict':
            prepared.append(False)
        elif state == 'pending':
            prepared.append(True)
        else:
            return None
    return all(prepared)


def _broadcast(snapshot, record):
    # 终局通知尽力送达；台端按 (round_id, request_id) 幂等处理，失答后由原号续办补发。
    phase = 'commit' if record.state == 'swapped' else 'cancel'
    for station_id in snapshot.stations.values():
        _call_station(snapshot, station_id, record, phase)


def _settle(db, snapshot, record, state):
    with transaction(db):
        record = _set_state(db, record, state)
    _broadcast(snapshot, record)
    return record


def request_swap(db, round_id, request_id, cut_beat):
    identifier(round_id)
    identifier(request_id)
    integer(cut_beat)
    snapshot = get_round(db, round_id)
    if cut_beat < snapshot.start_beat:
        raise ApiError(400, 'invalid_cut_beat')
    with transaction(db):
        existing = _find_swap(db, round_id, request_id)
        if existing is not None:
            if existing.cut_beat != cut_beat:
                raise ApiError(409, 'swap_replay_conflict')
            record = existing
        else:
            if get_pending_swap(db, round_id) is not None:
                raise ApiError(409, 'swap_busy')
            # 一轮只能换成一次；已换成或已结课的新单直接冲突，不占用互换位置。
            if (get_swapped_swap(db, round_id) is not None or _round_closed(db, round_id)
                    or _local_conflict(db, snapshot, cut_beat)):
                record = SwapRecord(round_id, request_id, cut_beat, 'conflict')
                _save(db, record)
                return record.wire()
            record = SwapRecord(round_id, request_id, cut_beat, 'pending')
            _save(db, record)
    if record.state in ('swapped', 'conflict'):
        # 终局复领：补发幂等通知，保证重开或丢通知后的台端最终解暂缓。
        _broadcast(snapshot, record)
        return record.wire()
    prepared = _prepare_stations(db, snapshot, record)
    if prepared is None:
        # 任一端失答：保持待续，原请求稍后续办。
        return record.wire()
    if not prepared:
        return _settle(db, snapshot, record, 'conflict').wire()
    with transaction(db):
        # 暂缓期间仍可能收到此前已登记动作的递交，终裁前以领练库正式登记再核一次。
        if _round_closed(db, round_id) or _local_conflict(db, snapshot, cut_beat):
            record = _set_state(db, record, 'conflict')
        else:
            record = _set_state(db, record, 'swapped')
    _broadcast(snapshot, record)
    return record.wire()
