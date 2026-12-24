"""Isolated write-boundary tests; never open the real evidence root for writing."""

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

PHASE5 = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(PHASE5), str(PHASE5 / 'pilot')]

import pilot_store
from annotation_store import AnnotationStore, annotation_id, idempotency_key
from pilot import lifecycle_guard as guard
from pilot_control import initial_state
from test_phase5_5c_pilot_execution import intake, observation


def annotation(number=1):
    row = dict(schema_version='campready.phase5.reviewer_annotation.v1',
               review_item_id=f'cr5ri1-{number:064x}', annotation_version=1,
               supersedes_ref=None, reviewer_id='R-AL', timestamp='2026-11-17T05:13:00Z',
               from_status='NEW', to_status='REVIEWED_VALID', disposition='REVIEWED_VALID',
               reason_code=None, note=None, acknowledged=False, acknowledged_at=None,
               acknowledged_status=None, acknowledged_disposition=None)
    row.update(annotation_id=annotation_id(row), idempotency_key=idempotency_key(row))
    return row


class LifecycleGuardTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.parent = Path(self.tmp.name).resolve()
        self.root = self.parent / 'pilot'
        self.state = self.root / 'state' / 'pilot_state.json'
        self.ledger = self.root / 'observations' / guard.ANNOTATIONS
        pilot_store.initialize_evidence_root(self.root, allow_test_root=True)
        self.state.write_text(json.dumps(initial_state()))
        self.now = datetime.now(timezone.utc)

    def start(self, *, age=timedelta(0), failure_point=None):
        return pilot_store.start_pilot(self.root, owner_authorized=True,
                                       verified_role_binding_digest='a' * 64,
                                       allow_test_root=True, clock=lambda: self.now - age,
                                       _failure_point=failure_point)

    def exercise_production_path(self):
        self.enterContext(patch.object(guard, 'EVIDENCE_ROOT', self.root))

    def test_valid_write_and_idempotent_retry(self):
        self.start()
        self.exercise_production_path()
        row = annotation()
        self.assertEqual(AnnotationStore(self.ledger).append(row), row)
        first = self.ledger.read_bytes()
        self.assertEqual(AnnotationStore(str(self.ledger)).append(row), row)
        self.assertEqual(self.ledger.read_bytes(), first)

    def test_expired_independent_annotation_writer_has_no_side_effect(self):
        self.start(age=timedelta(hours=337))
        self.exercise_production_path()
        with self.assertRaisesRegex(ValueError, 'PILOT_COLLECTION_NOT_ELIGIBLE:HOURS_336'):
            AnnotationStore(self.ledger).append(annotation())
        self.assertFalse(self.ledger.exists())

    def test_inactive_invalid_closed_and_missing_state_reject_new_rows(self):
        self.exercise_production_path()
        for state in (initial_state(), {'state': 'ACTIVE'}, {'state': 'CLOSED'}, None):
            with self.subTest(state=state):
                if state is None:
                    self.state.unlink()
                else:
                    self.state.write_text(json.dumps(state))
                with self.assertRaisesRegex(ValueError, 'VALID_ACTIVE_START_REQUIRED'):
                    AnnotationStore(self.ledger).append(annotation())
                self.assertFalse(self.ledger.exists())

    def test_absolute_relative_parent_and_symlink_aliases_are_equivalent(self):
        self.start(age=timedelta(hours=337))
        self.exercise_production_path()
        root_alias = self.parent / 'alias'
        root_alias.symlink_to(self.root, target_is_directory=True)
        file_alias = self.parent / 'annotation-alias'
        file_alias.symlink_to(self.ledger)
        paths = (self.ledger, os.path.relpath(self.ledger),
                 self.ledger.parent / '..' / 'observations' / self.ledger.name,
                 root_alias / 'observations' / self.ledger.name, file_alias)
        for path in paths:
            with self.subTest(path=path), self.assertRaisesRegex(ValueError, 'HOURS_336'):
                AnnotationStore(path).append(annotation())
        self.assertFalse(self.ledger.exists())

    def test_expired_all_boundaries_reject_and_preserve_existing_bytes(self):
        self.start(age=timedelta(hours=337))
        annotations = AnnotationStore(self.ledger)
        intakes = pilot_store.IntakeStore(self.root, allow_test_root=True)
        observations = pilot_store.PilotStores(self.root, allow_test_root=True).observations
        # The existing clock seam is used only for this isolated fixture.
        annotations.append(annotation())
        intakes.accept(intake(1))
        observations.append(observation(1))
        self.exercise_production_path()
        future = self.now + timedelta(hours=336)

        class ExpiredClock(datetime):
            @classmethod
            def now(cls, tz=None):
                return future

        self.enterContext(patch.object(pilot_store, 'datetime', ExpiredClock))
        # Even explicitly supplying legacy test flags cannot bypass production.
        intakes = pilot_store.IntakeStore(self.root, allow_test_root=True, bypass_start_guard=True)
        observations = pilot_store.PilotStores(self.root, allow_test_root=True, bypass_start_guard=True).observations
        paths = (self.ledger, intakes.path, observations.path)
        snapshot = [path.read_bytes() for path in paths]
        for write, candidate in ((annotations.append, annotation(2)), (intakes.accept, intake(2)),
                                 (observations.append, observation(2))):
            with self.assertRaisesRegex(ValueError, 'HOURS_336'):
                write(candidate)
        self.assertEqual([path.read_bytes() for path in paths], snapshot)
        self.assertEqual(annotations.append(annotation()), annotation())

    def test_non_pilot_annotation_preserves_validation_and_idempotency(self):
        store = AnnotationStore(self.parent / 'other' / guard.ANNOTATIONS)
        row = annotation()
        self.assertEqual(store.append(row), row)
        self.assertEqual(store.append(row), row)
        with self.assertRaisesRegex(ValueError, 'ANNOTATION_SCHEMA_INVALID'):
            store.append({})
        self.assertEqual(store.read_all(), [row])

    def test_recovery_after_interruption_and_guard_exception(self):
        with self.assertRaisesRegex(RuntimeError, 'SIMULATED_INTERRUPTION'):
            self.start(failure_point='after_record')
        with self.assertRaisesRegex(ValueError, 'VALID_ACTIVE_START_REQUIRED'):
            AnnotationStore(self.ledger).append(annotation())
        self.assertFalse(self.ledger.exists())
        self.assertEqual(pilot_store.recover_start(self.root, allow_test_root=True), 'VALID_ACTIVE_START')
        self.assertEqual(AnnotationStore(self.ledger).append(annotation()), annotation())
        self.assertEqual(len((self.state.parent / 'start_events.jsonl').read_text().splitlines()), 1)

    def test_append_holds_lock_through_write_and_blocks_recovery_and_intake(self):
        self.start()
        passed = threading.Event()
        release = threading.Event()
        guarded = pilot_store.require_collection_eligible_locked
        store = AnnotationStore(self.ledger)
        result = {}

        def pause_after_authorization(root):
            guarded(root)
            if threading.current_thread().name == 'annotation':
                passed.set()
                if not release.wait(5):
                    raise RuntimeError('test coordination timeout')

        def launch(name, fn):
            def work():
                try:
                    result[name] = fn()
                except BaseException as exc:
                    result[name] = exc
            thread = threading.Thread(target=work, name=name, daemon=True)
            thread.start()
            return thread

        def simulate_lifecycle_change():
            # Test-only competing state invalidation, not a closeout transaction.
            with guard.lifecycle_lock(self.root):
                self.assertTrue(self.ledger.exists())
                self.state.write_text(json.dumps({'state': 'CLOSED'}))

        with patch.object(pilot_store, 'require_collection_eligible_locked', pause_after_authorization):
            writer = launch('annotation', lambda: store.append(annotation()))
            followers = []
            try:
                self.assertTrue(passed.wait(5))
                self.assertFalse(self.ledger.exists())
                # Check the actual flock from an independent process.
                probe = ('import fcntl,sys\nwith open(sys.argv[1], "rb") as f:\n'
                         ' try: fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)\n'
                         ' except BlockingIOError: sys.exit(73)\n')
                self.assertEqual(subprocess.run([sys.executable, '-c', probe,
                    str(guard.lifecycle_lock_path(self.root))], timeout=5).returncode, 73)
                followers = [launch('change', simulate_lifecycle_change),
                             launch('recovery', lambda: pilot_store.recover_start(self.root, allow_test_root=True)),
                             launch('intake', lambda: pilot_store.IntakeStore(self.root, allow_test_root=True).accept(intake(1)))]
            finally:
                release.set()
                for thread in (writer, *followers):
                    thread.join(5)
                    self.assertFalse(thread.is_alive(), thread.name)
        self.assertEqual(result['annotation'], annotation())
        self.assertIsNone(result['change'])
        self.assertIn(result['recovery'], {'VALID_ACTIVE_START', 'INVALID_START_STATE'})
        accepted = result['intake']
        if isinstance(accepted, Exception):
            self.assertRegex(str(accepted), 'VALID_ACTIVE_START_REQUIRED')
        else:
            self.assertEqual(accepted['intake_sequence'], 1)
        with self.assertRaisesRegex(ValueError, 'VALID_ACTIVE_START_REQUIRED'):
            store.append(annotation(2))

    def test_frozen_count_boundary_gates_new_writes(self):
        self.start()
        store = pilot_store.PilotStores(self.root, allow_test_root=True).observations
        for number in range(1, 101):
            store.append(observation(number))
        with self.assertRaisesRegex(ValueError, 'COUNT_100'):
            store.append(observation(1, observation_id="cr5pilotobs1-" + "0" * 64))
        with self.assertRaisesRegex(ValueError, 'COUNT_100'):
            AnnotationStore(self.ledger).append(annotation())

    def test_trigger_observation_persists_then_blocks_further_collection(self):
        self.start()
        store = pilot_store.PilotStores(self.root, allow_test_root=True).observations
        store.append(observation(1, unsafe_inference=True, comprehension_error_classes=["UNSAFE_INFERENCE"]))
        with self.assertRaisesRegex(ValueError, 'PILOT_STOP_SAFETY_BOUNDARY'):
            pilot_store.IntakeStore(self.root, allow_test_root=True).accept(intake(2))
        self.assertEqual(len(store.read_all()), 1)

    def test_two_distinct_named_errors_trigger_frozen_hold(self):
        self.start()
        store = pilot_store.PilotStores(self.root, allow_test_root=True).observations
        fields = dict(comprehension_error_classes=['GUARD_COMPREHENSION_ERROR'],
                      confirmed_structured_disposition_incompatibility=True,
                      adjudication_required=True, adjudication_completed=True)
        store.append(observation(1, **fields))
        store.append(observation(2, **fields))
        with self.assertRaisesRegex(ValueError, 'PILOT_HOLD_REVIEWER_COMPREHENSION'):
            AnnotationStore(self.ledger).append(annotation())
        self.assertFalse(self.ledger.exists())

    def test_competing_observations_cannot_both_cross_the_count_boundary(self):
        self.start()
        def store():
            return pilot_store.PilotStores(self.root, allow_test_root=True).observations
        for number in range(1, 100):
            store().append(observation(number))
        start = threading.Barrier(2, timeout=5)
        results = {}

        def append(which):
            try:
                start.wait()
                candidate = observation(100, observation_id=f'cr5pilotobs1-{which:064x}')
                store().append(candidate)
                results[which] = 'APPENDED'
            except Exception as exc:
                results[which] = str(exc)

        threads = [threading.Thread(target=append, args=(n,), daemon=True) for n in (1, 2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(5)
            self.assertFalse(thread.is_alive())
        self.assertCountEqual(results.values(), ['APPENDED', 'PILOT_COLLECTION_NOT_ELIGIBLE:COUNT_100'])
        self.assertEqual(len(store().read_all()), 100)

    def test_isolated_intake_alias_cannot_bypass_production(self):
        self.start(age=timedelta(hours=337))
        self.exercise_production_path()
        target = self.root / 'observations' / guard.INTAKES
        other = self.parent / 'other-pilot'
        store = pilot_store.IntakeStore(other, allow_test_root=True, bypass_start_guard=True)
        store.path.parent.mkdir(parents=True)
        store.path.symlink_to(target)
        with self.assertRaisesRegex(ValueError, 'USE_CANONICAL_INTAKE_PATH'):
            store.accept(intake(1))
        self.assertFalse(target.exists())

    def test_standalone_annotation_import_enforces_guard(self):
        self.start(age=timedelta(hours=337))
        code = ('import json,sys\nfrom pathlib import Path\nfrom pilot import lifecycle_guard\n'
                'from annotation_store import AnnotationStore\n'
                'lifecycle_guard.EVIDENCE_ROOT=Path(sys.argv[1])\n'
                'try: AnnotationStore(Path(sys.argv[2])).append(json.loads(sys.argv[3]))\n'
                'except ValueError as exc:\n'
                ' if str(exc).endswith(":HOURS_336"): sys.exit(73)\n raise\n')
        result = subprocess.run([sys.executable, '-c', code, str(self.root), str(self.ledger),
                                 json.dumps(annotation())], cwd=self.parent, timeout=5,
                                env={**os.environ, 'PYTHONPATH': str(PHASE5)})
        self.assertEqual(result.returncode, 73)
        self.assertFalse(self.ledger.exists())
