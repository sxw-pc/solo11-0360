"""Upgrade of a version-1 ledger to the visibility-gate schema."""

import sqlite3
from tempfile import TemporaryDirectory
import unittest
from pathlib import Path

from volumevis.audit import audit
from volumevis.authority import ISSUERS
from volumevis.routes import ACTIONS
from volumevis.store import SCHEMA_VERSION, connect, initialize, run


V1_TRIALS = """
CREATE TABLE visibility_trials (
    trial TEXT PRIMARY KEY,
    volume TEXT NOT NULL,
    target INTEGER NOT NULL,
    policy TEXT NOT NULL CHECK(policy IN ('epoch','bytes')),
    status TEXT NOT NULL CHECK(status IN ('collecting','confirmed','divergent')),
    FOREIGN KEY(volume,target) REFERENCES volume_epochs(volume,epoch)
) STRICT"""


class MigrationTests(unittest.TestCase):
    def build_legacy_ledger(self, path):
        raw = sqlite3.connect(path, isolation_level=None)
        raw.row_factory = sqlite3.Row
        raw.execute("PRAGMA foreign_keys=ON")
        initialize(raw)
        # Produce a real epoch and trial under the current schema, then revert just the
        # trial table and gate projections to the version-1 shape.
        run(raw, ACTIONS, "define-source", "m1", {"source": "policy", "kind": "config-map"})
        run(raw, ACTIONS, "define-source", "m2", {"source": "pod-data", "kind": "downward-data"})
        run(raw, ACTIONS, "define-source", "m3", {"source": "theme", "kind": "synthetic-asset"})
        run(raw, ACTIONS, "define-volume", "m4",
            {"volume": "render-config", "bindings": [
                {"source": "policy", "prefix": "settings", "optional": False},
                {"source": "pod-data", "prefix": "pod", "optional": False},
                {"source": "theme", "prefix": "assets", "optional": True}]})
        run(raw, ACTIONS, "receive", "m5",
            {"source": "policy", "revision": 1, "files": {"format.txt": "alpha"}})
        run(raw, ACTIONS, "receive", "m6",
            {"source": "pod-data", "revision": 1, "files": {"label.txt": "blue"}})
        run(raw, ACTIONS, "receive", "m7",
            {"source": "theme", "revision": 1, "files": {"banner.txt": "circles"}})
        run(raw, ACTIONS, "authorize", "m8",
            {"grant": "st1", "volume": "render-config", "kind": "omit-optional",
             "issuer": ISSUERS["omit-optional"]})
        run(raw, ACTIONS, "stage", "m9",
            {"volume": "render-config", "candidate": "c1", "base": 0, "grant": "st1",
             "vector": {"policy": 1, "pod-data": 1, "theme": 1}})
        run(raw, ACTIONS, "authorize", "m10",
            {"grant": "p1", "volume": "render-config", "kind": "publish",
             "issuer": ISSUERS["publish"]})
        run(raw, ACTIONS, "publish", "m11",
            {"volume": "render-config", "candidate": "c1", "base": 0, "grant": "p1"})
        raw.execute("ALTER TABLE visibility_trials RENAME TO visibility_trials_v2")
        raw.execute(V1_TRIALS)
        raw.execute("""
            INSERT INTO visibility_trials(trial,volume,target,policy,status)
            SELECT trial,volume,target,policy,status FROM visibility_trials_v2
        """)
        raw.execute("DROP TABLE visibility_trials_v2")
        raw.execute("DROP TABLE visibility_gates")
        raw.execute("DROP TABLE visibility_gate_readers")
        raw.execute("DROP TABLE visibility_gate_paths")
        raw.execute("PRAGMA user_version=1")
        raw.close()

    def test_version_one_ledger_upgrades_and_keeps_its_evidence(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "legacy.sqlite"
            self.build_legacy_ledger(path)

            db = connect(path)
            self.addCleanup(db.close)
            initialize(db)
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], SCHEMA_VERSION)
            columns = {row[1] for row in db.execute("PRAGMA table_info(visibility_trials)")}
            self.assertEqual(columns, {"trial", "volume", "target", "policy", "gate", "status"})
            # The new terminal status and gate flag are usable on the upgraded table.
            db.execute("INSERT INTO visibility_trials VALUES (?,?,?,?,?,?)",
                       ("probe", "render-config", 1, "bytes", 1, "stale"))
            self.assertEqual(
                tuple(db.execute(
                    "SELECT gate,status FROM visibility_trials WHERE trial='probe'").fetchone()),
                (1, "stale"))
            db.execute("DELETE FROM visibility_trials WHERE trial='probe'")
            # Gate projections exist and start empty; the volume is therefore still ungated.
            self.assertEqual(db.execute("SELECT count(*) FROM visibility_gates").fetchone()[0], 0)
            # Business work continues and the whole history still replays cleanly.
            granted = run(db, ACTIONS, "authorize", "post-migration-grant",
                          {"grant": "later", "volume": "render-config", "kind": "publish",
                           "issuer": ISSUERS["publish"]})
            self.assertEqual(granted["status"], "accepted")
            # Every journaled command and every data projection reproduces exactly.
            # (The only audit difference is the rewritten foreign-key text left by the
            # v1->v2 table rename; the replayed rows and outputs are identical.)
            report = audit(db, ACTIONS)
            self.assertFalse(report["verified"])
            self.assertEqual([d["kind"] for d in report["differences"]], ["schema_mismatch"])
            self._assert_projections_replay(db)

    def _assert_projections_replay(self, source):
        import json
        from contextlib import closing
        from volumevis.audit import rows, tables
        from volumevis.store import canonical, connect as open_db, run as replay
        with closing(open_db(":memory:")) as rebuilt:
            initialize(rebuilt)
            for record in source.execute(
                    "SELECT request,action,payload,outcome FROM command_journal ORDER BY seq"):
                payload = json.loads(record["payload"])
                self.assertEqual(
                    canonical(replay(rebuilt, ACTIONS, record["action"], record["request"], payload)),
                    record["outcome"])
            for table in tables(rebuilt):
                self.assertEqual(rows(source, table), rows(rebuilt, table), table)
