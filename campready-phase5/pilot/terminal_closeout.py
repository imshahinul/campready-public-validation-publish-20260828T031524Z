"""One historical closeout, not a general-purpose verdict or evidence writer."""

import hashlib
import os
import stat
from datetime import datetime, timezone
from pathlib import Path

from pilot.lifecycle_guard import CLOSE_EVENT, CLOSE_MARKER, lifecycle_lock, lifecycle_lock_path, terminal_artifacts_present
from pilot.pilot_store import (_atomic_json, _fsync_directory, _read_json, canonical_bytes, parse_utc,
                         validate_active_start, validate_evidence_root, EVIDENCE_ROOT)

VERDICT = 'PILOT_INVALID_INSUFFICIENT_EVIDENCE'
DEADLINE = '2026-12-01T04:43:38.951892Z'
START_ID = 'cr5start1-87e927e3fb9c4bd1bca0a784f8b0f1876bbe3ba01230454085f00fee7a1fa72f'
REPORT_NAME = 'campready_phase5_5_final_pilot_closeout_20261224T044313Z.txt'
REPORT_SHA = 'b6dfa3717c01fd0739c8ac832dcfd2604563e381fe9b3340ac09cc1fb4229325'
STATE = 'state/pilot_state.json'
CLOSED_SHA = 'd7ba5eafd52613c7c2301c0d67a10ae8d6a7b9de8676ef9d9e24ed63d31ba18d'
INVENTORY = {
    STATE: '45d731830fce1214e25102ef1a1d3da3bb24abeec6b5e517c3edcf946660ae64',
    'state/start_events.jsonl': 'd4a934e14d9912c7b25a17295fbd0ff73c727ab5eb87e5e62598eaf221a5af6e',
    'state/start_transaction.json': '9a5acfddca37694c85f160421ba7256ee1b15ebdb09be05278212adfdc6c2679',
    'role_bindings.json': 'cfafb977d9ffc23605fcda9112a6c4cf83288a2b925de3c3eb100f91d8b5ac7e',
    'monitoring/20261117T080322Z.json': '23f309d17f747530ad692215428e56f84abad7d0d341e24f196d7b24f6f69aa7',
    'monitoring/20261118T020446Z.json': 'eb027641396f2f20daa9c2224dd5199dd42902242000bda53b68d69ad6dda1fc',
}
EXCLUDED = {
    'dry_run/phase5_5c_dry_run_20261117T034256Z.json': '9eede645aa7b67341fc514eb0aa83e01220a0a9b0ee34d3d0c96f5aa43fb5dae',
}
FROZEN = {
    'protocol.json': 'cd5aa50e11935a12bb60d85fd16ada2649bd01baf4cf8ae7593963e0348b9cd7',
    'protocol.md': '09b3a64cae65c4c244f4a7058457a07d3ae2261a34599287003639b11cb48755',
    'observation.schema.json': 'cac4655e3c2b636465c9817043a216152759fb931a9b0d36f20ee9140bf8e699',
    'pilot_state.schema.json': '30e49c905df57dfbd8d5426c258b59d1e102f684ce3219784edccc79f85aafcf',
    'closeout_rules.json': '07040bae0c5bffdac9c9f21bd5c1e1650cd89b2739b24c902ea913331d3d324e',
}
LOCKS = {'state/pilot_start.lock'} | {
    f'{name}/{name}.jsonl.lock' for name in ('secondary_reviews', 'adjudications', 'corrections')
} | {f'observations/{name}.jsonl.lock' for name in ('intake', 'observations', 'primary_review_annotations')}
STAGING = {str(path) + '.r3.tmp' for path in (CLOSE_MARKER, CLOSE_EVENT, STATE)}


class CloseoutHold(ValueError):
    """Evidence or transaction inconsistency; never publish a new verdict."""


def _sha(payload):
    return hashlib.sha256(payload).hexdigest()


def _file(path):
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise CloseoutHold(f'UNSAFE_PATH:{path.name}')
    return path.read_bytes()


def _record(recorded_at):
    if parse_utc(recorded_at) < parse_utc(DEADLINE):
        raise CloseoutHold('WINDOW_NOT_ENDED')
    binding = dict(schema_version='campready.phase5.terminal_closeout.v1', verdict=VERDICT,
                   deadline=DEADLINE, start_transaction_id=START_ID,
                   report={'name': REPORT_NAME, 'sha256': REPORT_SHA}, inventory=dict(INVENTORY),
                   excluded_prestart=dict(EXCLUDED), frozen=dict(FROZEN), closed_state_sha256=CLOSED_SHA)
    return dict(binding, transaction_id='cr5close1-' + _sha(canonical_bytes(binding)),
                recorded_at=recorded_at)


def _artifact(path):
    raw = _file(path)
    value = _read_json(path)
    if raw != canonical_bytes(value) + b'\n':
        raise CloseoutHold(f'INVALID_ARTIFACT:{path.name}')
    return value


def _marker(root):
    path = root / CLOSE_MARKER
    if not os.path.lexists(path):
        return None
    marker = _artifact(path)
    record = _record(marker['record']['recorded_at'])
    if marker.get('status') not in ('PREPARED', 'COMMITTED') or marker != dict(status=marker['status'], record=record):
        raise CloseoutHold('INVALID_CLOSE_MARKER')
    return marker


def _check_prefix(root, marker):
    """Validate only the durable transaction and original start lineage."""
    event_path = root / CLOSE_EVENT
    has_event = os.path.lexists(event_path)
    if has_event and (marker is None or _artifact(event_path) != marker['record']):
        raise CloseoutHold('CONFLICTING_CLOSE_EVENT')
    state_sha = _sha(_file(root / STATE))
    if state_sha == CLOSED_SHA and has_event:
        closed = True
    elif state_sha == INVENTORY[STATE] and (marker is None or marker['status'] == 'PREPARED'):
        closed = False
    else:
        raise CloseoutHold('CONFLICTING_PILOT_STATE')
    if marker and marker['status'] == 'COMMITTED' and not closed:
        raise CloseoutHold('INCOMPLETE_COMMIT')
    for name in ('state/start_events.jsonl', 'state/start_transaction.json'):
        if _sha(_file(root / name)) != INVENTORY[name]:
            raise CloseoutHold('CONFLICTING_START_LINEAGE')
    return has_event, closed


def _inventory(root, closed, prepared):
    expected = dict(INVENTORY, **EXCLUDED)
    if closed:
        expected[STATE] = CLOSED_SHA
    found = set()

    def scan(directory):
        for path in directory.iterdir():
            name = path.relative_to(root).as_posix()
            info = path.lstat()
            if stat.S_ISDIR(info.st_mode):
                if name in expected or name in LOCKS or name in (CLOSE_MARKER, CLOSE_EVENT) or name in STAGING:
                    raise CloseoutHold(f'UNEXPECTED_DIRECTORY:{name}')
                scan(path)
            elif not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise CloseoutHold(f'UNSAFE_EVIDENCE:{name}')
            elif name in expected:
                if _sha(_file(path)) != expected[name]:
                    raise CloseoutHold(f'CHANGED_EVIDENCE:{name}')
                found.add(name)
            elif name not in LOCKS and name not in STAGING and not (prepared and name in (CLOSE_MARKER, CLOSE_EVENT)):
                raise CloseoutHold(f'NEW_PILOT_EVIDENCE:{name}')

    scan(root)
    if found != expected.keys():
        raise CloseoutHold('MISSING_PILOT_EVIDENCE')


def _verify(root, closed, prepared):
    if _sha(_file(root.parent / REPORT_NAME)) != REPORT_SHA:
        raise CloseoutHold('WRONG_CLOSEOUT_REPORT')
    for name, digest in FROZEN.items():
        if _sha(_file(Path(__file__).with_name(name))) != digest:
            raise CloseoutHold(f'CHANGED_FROZEN_ARTIFACT:{name}')
    _inventory(root, closed, prepared)


def _write(path, value):
    # Use an R3-specific staging path; never touch start-transaction staging.
    staging = path.with_name(path.name + '.r3.tmp')
    if os.path.lexists(staging):
        _file(staging)
        staging.unlink()
    _atomic_json(path, value, temp_name=staging.name)
    os.replace(staging, path)
    _fsync_directory(path.parent)


def _result(classification, record=None, reason=None):
    result = {'pilot_classification': classification}
    if record is not None:
        result['closeout'] = record
    if reason is not None:
        result['reason'] = reason
    return result


def terminal_status(root=EVIDENCE_ROOT, *, allow_test_root=False):
    """Read-only. Never reevaluate a committed historical verdict against later evidence."""
    root = validate_evidence_root(root, allow_test_root=allow_test_root)
    if not terminal_artifacts_present(root):
        try:
            if _read_json(root / STATE).get('state') == 'CLOSED':
                return _result('HOLD', reason='MISSING_CLOSE_ARTIFACTS')
        except ValueError:
            pass  # The start classifier still owns missing or invalid preterminal state.
        return None
    try:
        marker = _marker(root)
        _check_prefix(root, marker)
        if marker is None:
            raise CloseoutHold('MISSING_CLOSE_MARKER')
        if marker['status'] == 'COMMITTED':
            return _result('VALID_CLOSED', marker['record'])
        return _result('HOLD', reason='TERMINAL_RECOVERY_REQUIRED')
    except (OSError, ValueError, KeyError, TypeError) as exc:
        return _result('HOLD', reason=str(exc))


def close_pilot(root=EVIDENCE_ROOT, *, owner_authorized, allow_test_root=False):
    """Prepare and commit, or resume an existing transaction under the same lock."""
    return _transact(root, owner_authorized, allow_test_root, prepare=True)


def recover_closeout(root=EVIDENCE_ROOT, *, owner_authorized, allow_test_root=False):
    """Resume only a published PREPARED intent; never initiate a close."""
    return _transact(root, owner_authorized, allow_test_root, prepare=False)


def _transact(root, owner_authorized, allow_test_root, *, prepare):
    if owner_authorized is not True:
        raise ValueError('OWNER_CLOSEOUT_AUTHORIZATION_REQUIRED')
    root = validate_evidence_root(root, allow_test_root=allow_test_root)
    try:
        lock = lifecycle_lock_path(root)
        if not stat.S_ISDIR(lock.parent.lstat().st_mode):
            raise CloseoutHold('UNSAFE_STATE_DIRECTORY')
        if os.path.lexists(lock):
            _file(lock)
        with lifecycle_lock(root):
            marker = _marker(root)
            if marker is None and not prepare and not terminal_artifacts_present(root):
                if _read_json(root / STATE).get('state') == 'CLOSED':
                    raise CloseoutHold('MISSING_CLOSE_ARTIFACTS')
                return _result('NO_CLOSE_TRANSACTION')
            has_event, closed = _check_prefix(root, marker)
            if marker and marker['status'] == 'COMMITTED':
                _fsync_directory(lock.parent)
                return _result('VALID_CLOSED', marker['record'])
            _verify(root, closed, marker is not None)
            if marker is None:
                if validate_active_start(root, allow_test_root=True) != 'VALID_ACTIVE_START':
                    raise CloseoutHold('VALID_ACTIVE_START_REQUIRED')
                record = _record(datetime.now(timezone.utc).isoformat().replace('+00:00', 'Z'))
                _write(root / CLOSE_MARKER, dict(status='PREPARED', record=record))
            else:
                record = marker['record']
            if not has_event:
                _write(root / CLOSE_EVENT, record)
            if not closed:
                state = dict(_read_json(root / STATE), state='CLOSED')
                if _sha(canonical_bytes(state) + b'\n') != CLOSED_SHA:
                    raise CloseoutHold('INVALID_CLOSED_PROJECTION')
                _write(root / STATE, state)
            _verify(root, True, True)
            prepared = dict(status='PREPARED', record=record)
            if _marker(root) != prepared or _check_prefix(root, prepared) != (True, True):
                raise CloseoutHold('INVALID_PRECOMMIT_PREFIX')
            _write(root / CLOSE_MARKER, dict(status='COMMITTED', record=record))
            return _result('VALID_CLOSED', record)
    except (OSError, ValueError, KeyError, TypeError) as exc:
        return _result('HOLD', reason=str(exc))
