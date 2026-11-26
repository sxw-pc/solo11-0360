from contextlib import closing
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from threading import Barrier, Thread
import unittest

from .support import Ledger, demo, run, ACTIONS, audit, snapshot, connect, initialize


class ReplayTests(unittest.TestCase):
    def probes(self):
        return [
            ("DELETE FROM source_versions", "source_versions"),
            ("DELETE FROM volume_epochs", "volume_epochs"),
            ("DELETE FROM reader_observations", "reader_observations"),
            ("DELETE FROM command_journal WHERE seq=1", "sequence_mismatch"),
            ("UPDATE command_journal SET outcome='{}' WHERE seq=1", "outcome_mismatch"),
            ("UPDATE command_journal SET payload='{}' WHERE seq=1", "outcome_mismatch"),
        ]

    def setUp(self):
        self.directory = TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.path = Path(self.directory.name) / "demo.sqlite"
        with closing(connect(self.path)) as db:
            initialize(db)
            self.result = demo(db)

    def test_clean_audit_and_snapshots_are_readonly(self):
        before = self.path.read_bytes()
        with closing(connect(self.path, readonly=True)) as db:
            first = snapshot(db, "all")
            report = audit(db, ACTIONS)
            self.assertTrue(report["verified"], report)
            self.assertGreater(report["commands"], 20)
            self.assertEqual(snapshot(db, "all"), first)
            with self.assertRaises(sqlite3.OperationalError):
                db.execute("DELETE FROM command_journal")
        self.assertEqual(self.path.read_bytes(), before)

    def test_audit_rebuilds_each_projection_and_original_output(self):
        for sql, expected in self.probes():
            with self.subTest(sql=sql):
                altered = self.path.with_name("altered.sqlite")
                altered.write_bytes(self.path.read_bytes())
                with closing(sqlite3.connect(altered, isolation_level=None)) as mutable:
                    mutable.execute(sql)
                with closing(connect(altered, True)) as db:
                    result = audit(db, ACTIONS)
                    self.assertFalse(result["verified"], result)
                    self.assertIn(expected, str(result["differences"]))

    def test_reusing_demo_journal_has_identical_outputs(self):
        with closing(connect(self.path)) as db:
            before = snapshot(db, "all")
            self.assertEqual(demo(db), self.result)
            self.assertEqual(snapshot(db, "all"), before)
            self.assertTrue(audit(db, ACTIONS)["verified"])

    def test_concurrent_retry_is_one_original_command(self):
        gate = Barrier(2)
        output = []
        errors = []

        def worker():
            try:
                with closing(connect(self.path)) as db:
                    gate.wait(timeout=5)
                    output.append(run(db, ACTIONS, "unknown", "same-retry", {"x": 1}))
            except BaseException as error:
                errors.append(error)

        threads = [Thread(target=worker) for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(10)
        self.assertEqual(errors, [])
        self.assertEqual(output, [{"status": "rejected", "code": "unknown_action", "action": "unknown"}] * 2)
        with closing(connect(self.path)) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM command_journal WHERE request='same-retry'").fetchone()[0], 1)
            self.assertEqual(run(db, ACTIONS, "unknown", "same-retry", {"x": 2})["code"], "request_conflict")
