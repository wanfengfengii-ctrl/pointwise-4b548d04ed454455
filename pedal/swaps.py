from pedal.session import load_session
from protocol import ApiError, integer, transaction


SCHEMA = '''
CREATE TABLE IF NOT EXISTS swap_holds (
    round_id TEXT NOT NULL REFERENCES sessions(round_id),
    request_id TEXT NOT NULL,
    cut_beat TEXT NOT NULL,
    state TEXT NOT NULL CHECK (state IN ('pending','swapped','conflict')),
    PRIMARY KEY (round_id, request_id)
);
'''


def _find_hold(db, round_id, request_id):
    row = db.execute('SELECT cut_beat, state FROM swap_holds WHERE round_id = ? AND request_id = ?',
                     (round_id, request_id)).fetchone()
    return None if row is None else (int(row[0]), row[1])


def _find_state(db, round_id, state):
    row = db.execute('''
        SELECT request_id, cut_beat FROM swap_holds WHERE round_id = ? AND state = ?
    ''', (round_id, state)).fetchone()
    return None if row is None else (row[0], int(row[1]))


def get_pending_hold(db, round_id):
    return _find_state(db, round_id, 'pending')


def _local_conflict(session, cut_beat):
    # 本站已结束、正式实踩在切换拍或其后、或已通过（含越过）切换拍。
    if session.terminal_beat is not None:
        return True
    if session.last_press is not None and session.last_press >= cut_beat:
        return True
    if session.passed_beat is not None and session.passed_beat >= cut_beat:
        return True
    return False


def handle_swap(db, round_id, station_id, request_id, cut_beat, phase):
    integer(cut_beat)
    if phase not in ('prepare', 'commit', 'cancel'):
        raise ApiError(400, 'invalid_phase')
    with transaction(db):
        session = load_session(db, round_id, station_id)
        existing = _find_hold(db, round_id, request_id)
        if phase == 'prepare':
            if existing is not None:
                old_cut, old_state = existing
                if old_cut != cut_beat:
                    raise ApiError(409, 'swap_replay_conflict')
                return {'state': 'conflict' if old_state == 'conflict' else 'pending'}
            if get_pending_hold(db, round_id) is not None:
                raise ApiError(409, 'swap_busy')
            if _find_state(db, round_id, 'swapped') is not None or _local_conflict(session, cut_beat):
                db.execute('INSERT INTO swap_holds VALUES (?, ?, ?, ?)',
                           (round_id, request_id, str(cut_beat), 'conflict'))
                return {'state': 'conflict'}
            db.execute('INSERT INTO swap_holds VALUES (?, ?, ?, ?)',
                       (round_id, request_id, str(cut_beat), 'pending'))
            return {'state': 'pending'}
        if existing is None:
            raise ApiError(404, 'swap_unknown')
        old_cut, old_state = existing
        if old_cut != cut_beat:
            raise ApiError(409, 'swap_replay_conflict')
        target = 'swapped' if phase == 'commit' else 'conflict'
        if old_state == 'pending':
            db.execute('UPDATE swap_holds SET state = ? WHERE round_id = ? AND request_id = ?',
                       (target, round_id, request_id))
        return {'state': target}
