"""Terminal transaction tests; all writes use disposable roots."""

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from test_phase5_5k_r2_lifecycle_guard import annotation, intake, observation, initial_state, pilot_store
from annotation_store import AnnotationStore
from pilot import terminal_closeout as terminal
from pilot_operator import PilotOperator


class TerminalTests(unittest.TestCase):
    def setUp(self):
        self.parent = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.root = self.parent / 'pilot'
        self.kwargs = {'owner_authorized': True, 'allow_test_root': True}
        pilot_store.initialize_evidence_root(self.root, allow_test_root=True)
        self.state = self.root / terminal.STATE
        pilot_store._atomic_json(self.state, initial_state())
        pilot_store.start_pilot(self.root, verified_role_binding_digest='a' * 64, **self.kwargs)
        self.report = self.parent / terminal.REPORT_NAME
        self.report.write_bytes(b'synthetic historical invalid closeout\n')
        for name in set(terminal.INVENTORY) - {terminal.STATE, 'state/start_events.jsonl', 'state/start_transaction.json'}:
            path = self.root / name
            path.parent.mkdir(exist_ok=True)
            path.write_bytes(name.encode())
        active = pilot_store._read_json(self.state)
        closed = pilot_store.canonical_bytes(dict(active, state='CLOSED')) + b'\n'
        self.enterContext(patch.multiple(terminal,
            INVENTORY={name: terminal._sha((self.root / name).read_bytes()) for name in terminal.INVENTORY},
            EXCLUDED={}, CLOSED_SHA=terminal._sha(closed), REPORT_SHA=terminal._sha(self.report.read_bytes()),
            START_ID=active['start_transaction_id'], DEADLINE='2020-01-01T00:00:00Z'))

    def close(self):
        return terminal.close_pilot(self.root, **self.kwargs)

    def recover(self):
        return terminal.recover_closeout(self.root, **self.kwargs)

    def status(self):
        return PilotOperator(self.root, allow_test_root=True).status()

    def snapshot(self):
        return {p.relative_to(self.root): p.read_bytes() for p in self.root.rglob('*') if p.is_file()}

    def interrupt(self, name, occurrence=1, *, after=True):
        original = terminal._write
        calls = 0

        def write(path, value):
            nonlocal calls
            if path == self.root / name:
                calls += 1
            interrupt = path == self.root / name and calls == occurrence
            if not interrupt or after:
                original(path, value)
            if interrupt:
                raise RuntimeError('interrupted')

        with patch.object(terminal, '_write', side_effect=write):
            with self.assertRaisesRegex(RuntimeError, 'interrupted'):
                self.close()

    def assert_closed(self, result):
        self.assertEqual(result['pilot_classification'], 'VALID_CLOSED')
        record = result['closeout']
        self.assertEqual(record['verdict'], 'PILOT_INVALID_INSUFFICIENT_EVIDENCE')
        self.assertEqual(record['report']['sha256'], terminal.REPORT_SHA)
        self.assertEqual(record['inventory'], terminal.INVENTORY)
        self.assertEqual(record['deadline'], terminal.DEADLINE)
        self.assertEqual(record['start_transaction_id'], terminal.START_ID)
        event = self.root / terminal.CLOSE_EVENT
        self.assertEqual(event.read_bytes(), pilot_store.canonical_bytes(record) + b'\n')
        self.assertEqual(pilot_store._read_json(self.state)['state'], 'CLOSED')
        self.assertEqual(self.status(), result)

    def test_closure_replay_is_byte_stable_and_later_evidence_does_not_reopen(self):
        result = self.close()
        self.assert_closed(result)
        (self.root / 'maintenance' / 'later.jsonl').write_text('out of band\n')
        (self.root / 'monitoring' / 'later.json').write_text('{}\n')
        before = self.snapshot()
        self.assertEqual(self.status(), result)
        self.assertEqual(self.close(), result)
        self.assertEqual(self.recover(), result)
        self.assertEqual(self.snapshot(), before)

    def test_preprepare_interruption_does_not_initiate_recovery(self):
        before = self.snapshot()
        self.interrupt(terminal.CLOSE_MARKER, after=False)
        self.assertEqual(self.recover()['pilot_classification'], 'NO_CLOSE_TRANSACTION')
        self.assertEqual(self.snapshot(), before)
        self.assert_closed(self.close())

    def check_recovery(self, name, occurrence=1):
        self.interrupt(name, occurrence)
        prepared = pilot_store._read_json(self.root / terminal.CLOSE_MARKER)['record']
        result = self.recover()
        self.assert_closed(result)
        self.assertEqual(result['closeout'], prepared)
        before = self.snapshot()
        self.assertEqual(self.recover(), result)
        self.assertEqual(self.snapshot(), before)

    def test_recovery_after_prepare(self):
        self.check_recovery(terminal.CLOSE_MARKER)

    def test_recovery_after_event(self):
        self.check_recovery(terminal.CLOSE_EVENT)

    def test_recovery_after_closed_state(self):
        self.check_recovery(terminal.STATE)

    def test_recovery_after_commit(self):
        self.check_recovery(terminal.CLOSE_MARKER, 2)

    def test_recovery_replays_staging_after_interrupted_replacement(self):
        self.interrupt(terminal.CLOSE_MARKER)
        staging = self.root / (terminal.CLOSE_EVENT + '.r3.tmp')
        staging.write_bytes(b'partial')
        self.assert_closed(self.recover())
        self.assertFalse(staging.exists())

    def test_discovered_evidence_holds_before_prepare(self):
        for name in ('maintenance/unregistered.jsonl', 'monitoring/new.json', 'observations/intake.jsonl',
                     'secondary_reviews/new.jsonl', 'adjudications/new.jsonl', 'corrections/new.jsonl', 'stop_events/new.json'):
            with self.subTest(name=name):
                path = self.root / name
                path.write_text('unexpected')
                self.assertRegex(self.close()['reason'], 'NEW_PILOT_EVIDENCE')
                self.assertFalse((self.root / terminal.CLOSE_MARKER).exists())
                path.unlink()

    def test_wrong_report_and_changed_evidence_hold(self):
        report = self.report.read_bytes()
        self.report.write_bytes(report + b' ')
        self.assertEqual(self.close()['reason'], 'WRONG_CLOSEOUT_REPORT')
        self.report.write_bytes(report)
        evidence = self.root / 'role_bindings.json'
        evidence.write_text('changed')
        self.assertEqual(self.close()['reason'], 'CHANGED_EVIDENCE:role_bindings.json')
        evidence.unlink()
        self.assertEqual(self.close()['reason'], 'MISSING_PILOT_EVIDENCE')
        self.assertFalse((self.root / terminal.CLOSE_MARKER).exists())

    def test_late_precommit_discovery_holds_without_verdict(self):
        original = terminal._write

        def write(path, value):
            original(path, value)
            if path == self.state:
                (self.root / 'maintenance' / 'discovered.jsonl').write_text('unexpected')

        with patch.object(terminal, '_write', side_effect=write):
            self.assertRegex(self.close()['reason'], 'NEW_PILOT_EVIDENCE')
        self.assertEqual(self.status()['pilot_classification'], 'HOLD')
        self.assertEqual(self.recover()['pilot_classification'], 'HOLD')
        self.assertEqual(pilot_store._read_json(self.root / terminal.CLOSE_MARKER)['status'], 'PREPARED')

    def test_conflicting_partial_event_holds_without_overwrite(self):
        self.interrupt(terminal.CLOSE_EVENT)
        event = self.root / terminal.CLOSE_EVENT
        event.write_bytes(b'{}\n')
        before = self.snapshot()
        self.assertEqual(self.recover()['reason'], 'CONFLICTING_CLOSE_EVENT')
        self.assertEqual(self.status()['pilot_classification'], 'HOLD')
        self.assertEqual(self.snapshot(), before)

    def test_committed_event_tampering_does_not_return_valid_close(self):
        self.assert_closed(self.close())
        (self.root / terminal.CLOSE_EVENT).unlink()
        self.assertEqual(self.status()['pilot_classification'], 'HOLD')
        self.assertEqual(self.recover()['pilot_classification'], 'HOLD')

    def test_concurrent_close_publishes_same_record_once(self):
        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(self.close) for _ in range(2)]
            first, second = [future.result(timeout=5) for future in futures]
        self.assertEqual(first, second)
        self.assert_closed(first)

    def test_pending_and_committed_deny_cooperating_new_writes_and_start_recovery(self):
        self.interrupt(terminal.CLOSE_MARKER)
        stores = pilot_store.PilotStores(self.root, allow_test_root=True, bypass_start_guard=True)
        intake_store = pilot_store.IntakeStore(self.root, allow_test_root=True, bypass_start_guard=True)
        annotation_store = AnnotationStore(self.root / 'observations/primary_review_annotations.jsonl')
        for finish in (False, True):
            if finish:
                self.assert_closed(self.recover())
            with self.assertRaises(ValueError):
                annotation_store.append(annotation())
            with self.assertRaisesRegex(ValueError, 'PILOT_TERMINAL_TRANSITION'):
                intake_store.accept(intake(1))
            with self.assertRaisesRegex(ValueError, 'PILOT_TERMINAL_TRANSITION'):
                stores.observations.append(observation(1))
            for ancillary in (stores.secondary_reviews, stores.adjudications, stores.corrections):
                writer = pilot_store.AppendOnlyJsonl(ancillary.path, 'id', lambda _: None)
                with self.assertRaisesRegex(ValueError, 'PILOT_TERMINAL_TRANSITION'):
                    writer.append({'id': 'new'})
                self.assertFalse(ancillary.path.exists())
            self.assertEqual(pilot_store.recover_start(self.root, allow_test_root=True), 'INVALID_START_STATE')
            with self.assertRaisesRegex(ValueError, 'START_STATE_INVALID'):
                pilot_store.start_pilot(self.root, verified_role_binding_digest='a' * 64, **self.kwargs)

    def test_owner_authorization_and_window_are_required(self):
        with self.assertRaisesRegex(ValueError, 'OWNER_CLOSEOUT_AUTHORIZATION_REQUIRED'):
            terminal.close_pilot(self.root, allow_test_root=True, owner_authorized=False)
        with patch.object(terminal, 'DEADLINE', '9999-01-01T00:00:00Z'):
            self.assertEqual(self.close()['reason'], 'WINDOW_NOT_ENDED')
        self.assertFalse((self.root / terminal.CLOSE_MARKER).exists())

    def test_missing_both_terminal_artifacts_does_not_look_unstarted(self):
        self.assert_closed(self.close())
        (self.root / terminal.CLOSE_EVENT).unlink()
        (self.root / terminal.CLOSE_MARKER).unlink()
        self.assertEqual(self.status()['reason'], 'MISSING_CLOSE_ARTIFACTS')
        self.assertEqual(self.recover()['reason'], 'MISSING_CLOSE_ARTIFACTS')

    def test_ancillary_pilot_writer_before_close_does_not_silently_disappear(self):
        path = self.root / 'secondary_reviews' / 'secondary_reviews.jsonl'
        writer = pilot_store.AppendOnlyJsonl(path, 'id', lambda _: None)
        writer.append({'id': 'new'})
        self.assertRegex(self.close()['reason'], 'NEW_PILOT_EVIDENCE')
        self.assertFalse((self.root / terminal.CLOSE_MARKER).exists())
        unrelated = pilot_store.AppendOnlyJsonl(self.parent / 'other.jsonl', 'id', lambda _: None)
        self.assertEqual(unrelated.append({'id': 'other'}), {'id': 'other'})
