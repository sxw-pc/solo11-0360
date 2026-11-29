"""Independent custody for originals removed from the online ledger.

The custodian persists in its own SQLite database and is owned by a separate
process boundary: the running ledger never shares a transaction with it. An
expiry registers inside the ledger first, hands the originals over here, and
only then purges the online copies. Handoffs are keyed by a deterministic token
derived from the ledger node and source revision, so a repeated delivery after
a crash is idempotent and never creates a second copy or re-executes anything.
"""

import json
import sqlite3
from pathlib import Path


class CustodyUnavailable(Exception):
    """The custodian cannot currently accept or serve a handoff."""


SCHEMA = """
CREATE TABLE custody_handoffs (
    token TEXT PRIMARY KEY,
    ledger_node TEXT NOT NULL,
    source TEXT NOT NULL,
    revision INTEGER NOT NULL,
    package TEXT NOT NULL,
    UNIQUE(ledger_node,source,revision)
) STRICT;
"""


class Custodian:
    def __init__(self, path, *, available=True):
        self.path = None if path == ":memory:" else str(path)
        self.available = available
        self._memory = None
        if self.path is None:
            self._memory = sqlite3.connect(":memory:", isolation_level=None)
            self._memory.row_factory = sqlite3.Row
            self._initialize(self._memory)

    def _initialize(self, db):
        db.execute("PRAGMA foreign_keys=ON")
        for statement in SCHEMA.split(";"):
            if statement.strip():
                db.execute(statement)

    def _connect(self):
        if not self.available:
            raise CustodyUnavailable("custodian offline")
        if self._memory is not None:
            return self._memory
        Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        db = sqlite3.connect(self.path, isolation_level=None, timeout=10)
        db.row_factory = sqlite3.Row
        created = db.execute(
            "SELECT 1 FROM sqlite_schema WHERE type='table' AND name='custody_handoffs'").fetchone() is None
        if created:
            self._initialize(db)
        return db

    def handoff(self, token, package):
        """Persist one node-scoped package. Re-delivering the same token is a no-op."""
        db = self._connect()
        existing = db.execute(
            "SELECT package FROM custody_handoffs WHERE token=?", (token,)).fetchone()
        if existing is not None:
            if existing["package"] != json.dumps(package, sort_keys=True, separators=(",", ":")):
                raise CustodyUnavailable("handoff token reused with a different package")
            return False
        db.execute("INSERT INTO custody_handoffs VALUES (?,?,?,?,?)",
                   (token, package["ledger_node"], package["source"], package["revision"],
                    json.dumps(package, sort_keys=True, separators=(",", ":"), ensure_ascii=False)))
        return True

    def retrieve(self, token):
        db = self._connect()
        row = db.execute("SELECT package FROM custody_handoffs WHERE token=?", (token,)).fetchone()
        if row is None:
            return None
        return json.loads(row["package"])

    def holds(self, token):
        return self.retrieve(token) is not None

    def close(self):
        if self._memory is not None:
            self._memory.close()
            self._memory = None
