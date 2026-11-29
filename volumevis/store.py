import json
from pathlib import Path
import sqlite3
from contextlib import contextmanager

from .checks import Rejected, name

JOURNAL = """
CREATE TABLE command_journal (
    seq INTEGER PRIMARY KEY,
    request TEXT NOT NULL UNIQUE,
    action TEXT NOT NULL,
    payload TEXT NOT NULL,
    outcome TEXT NOT NULL
) STRICT;
"""


def canonical(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=True, separators=(",", ":"), allow_nan=False)


def connect(path, readonly=False):
    location = Path(path).resolve().as_uri() + "?mode=ro" if readonly else path
    db = sqlite3.connect(location, uri=readonly, isolation_level=None, timeout=10)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA foreign_keys=ON")
    if readonly:
        db.execute("PRAGMA query_only=ON")
    return db


SCHEMA_VERSION = 2

# DDL added when a version-1 ledger is upgraded to the visibility-gate schema.
MIGRATION_STATEMENTS = (
    "ALTER TABLE visibility_trials RENAME TO visibility_trials_v1",
    """CREATE TABLE visibility_trials (
    trial TEXT PRIMARY KEY,
    volume TEXT NOT NULL,
    target INTEGER NOT NULL,
    policy TEXT NOT NULL CHECK(policy IN ('epoch','bytes')),
    gate INTEGER NOT NULL DEFAULT 0 CHECK(gate IN (0,1)),
    status TEXT NOT NULL CHECK(status IN ('collecting','confirmed','divergent','stale')),
    FOREIGN KEY(volume,target) REFERENCES volume_epochs(volume,epoch)
) STRICT""",
    """INSERT INTO visibility_trials(trial,volume,target,policy,gate,status)
SELECT trial,volume,target,policy,0,status FROM visibility_trials_v1""",
    "DROP TABLE visibility_trials_v1",
    """CREATE TABLE visibility_gates (
    volume TEXT PRIMARY KEY REFERENCES volumes(volume),
    trial TEXT NOT NULL,
    target INTEGER NOT NULL,
    FOREIGN KEY(volume,target) REFERENCES volume_epochs(volume,epoch)
) STRICT""",
    """CREATE TABLE visibility_gate_readers (
    volume TEXT NOT NULL REFERENCES visibility_gates(volume),
    session TEXT NOT NULL,
    PRIMARY KEY(volume,session)
) STRICT""",
    """CREATE TABLE visibility_gate_paths (
    volume TEXT NOT NULL REFERENCES visibility_gates(volume),
    path TEXT NOT NULL,
    PRIMARY KEY(volume,path)
) STRICT""",
)


def initialize(db):
    schema = Path(__file__).with_name("schema.sql").read_text(encoding="utf-8")
    db.execute("BEGIN IMMEDIATE")
    try:
        version = db.execute("PRAGMA user_version").fetchone()[0]
        if version == 0:
            for statement in (JOURNAL + schema).split(";"):
                if statement.strip():
                    db.execute(statement)
            db.execute(f"PRAGMA user_version={SCHEMA_VERSION}")
        elif version == 1:
            for statement in MIGRATION_STATEMENTS:
                db.execute(statement)
            db.execute(f"PRAGMA user_version={SCHEMA_VERSION}")
        elif version != SCHEMA_VERSION:
            raise ValueError(f"unsupported schema version {version}")
        db.commit()
    except BaseException:
        db.rollback()
        raise


@contextmanager
def transaction(db, write=False):
    db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
    try:
        yield
        db.commit()
    except BaseException:
        db.rollback()
        raise


def run(db, actions, action, request, payload):
    name(request)
    encoded = canonical(payload)
    with transaction(db, write=True):
        previous = db.execute(
            "SELECT action,payload,outcome FROM command_journal WHERE request=?", (request,)
        ).fetchone()
        if previous is not None:
            if (previous["action"], previous["payload"]) != (action, encoded):
                return {"status": "rejected", "code": "request_conflict"}
            return json.loads(previous["outcome"])
        db.execute("SAVEPOINT business")
        try:
            handler = actions.get(action)
            if handler is None:
                raise Rejected("unknown_action", action=action)
            outcome = {"status": "accepted", **handler(db, payload)}
        except Rejected as error:
            db.execute("ROLLBACK TO business")
            outcome = error.result
        db.execute("RELEASE business")
        db.execute("INSERT INTO command_journal(request,action,payload,outcome) VALUES (?,?,?,?)",
                   (request, action, encoded, canonical(outcome)))
        return outcome
