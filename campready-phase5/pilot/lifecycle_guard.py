"""Shared pilot write lock and path identity (no state transitions)."""

import fcntl
import os
from contextlib import contextmanager
from pathlib import Path


EVIDENCE_ROOT = Path('/Users/smshahinulislam/Desktop/campReady/audit/phase5_5_pilot')
ANNOTATIONS = 'primary_review_annotations.jsonl'
INTAKES = 'intake.jsonl'
OBSERVATIONS = 'observations.jsonl'
CLOSE_MARKER = 'state/close_transaction.json'
CLOSE_EVENT = 'state/close_events.jsonl'
ANCILLARY_LEDGERS = ('secondary_reviews', 'adjudications', 'corrections')


def terminal_artifacts_present(root: Path) -> bool:
    return any(os.path.lexists(root / name) for name in (CLOSE_MARKER, CLOSE_EVENT))


def _same_file(left: Path, right: Path) -> bool:
    try:
        return left.samefile(right)
    except FileNotFoundError:
        return False


def is_production_root(root: Path) -> bool:
    target = EVIDENCE_ROOT.resolve()
    return root == target or _same_file(root, target)


def ledger_target(path: Path, name: str, directory_name: str = 'observations') -> tuple[Path, Path | None]:
    """Return the canonical write target and its pilot root, if protected."""
    actual = path.resolve()
    production = EVIDENCE_ROOT.resolve()
    directory = production / directory_name
    canonical = (directory / name).resolve()
    if (actual == canonical or _same_file(actual, canonical)
            or (actual.name.casefold() == name.casefold()
                and (actual.parent == directory.resolve() or _same_file(actual.parent, directory)))):
        return canonical, production
    if actual.name == name and actual.parent.name == directory_name:
        root = actual.parent.parent
        if (root / 'state' / 'pilot_state.json').exists():
            return actual, root
    return path, None


def lifecycle_lock_path(root: Path) -> Path:
    return root / 'state' / 'pilot_start.lock'


@contextmanager
def lifecycle_lock(root: Path):
    """Always acquire before a ledger lock; never reacquire within a write.

    All guarded appenders hold this lock during the eligibility snapshot and
    through append/fsync. Ledger-only readers never acquire the lifecycle lock.
    """
    path = lifecycle_lock_path(root)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open('a+b') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield
