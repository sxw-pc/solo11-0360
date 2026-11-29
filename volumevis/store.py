import json
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
import sqlite3

from .checks import Rejected, name

# Process-local side evidence (e.g. mount crash recovery, live pointer value) that
# must be returned to the caller but can never be part of the deterministic journal.
TRANSIENT_RECOVERY = ContextVar("transient_recovery", default=False)
TRANSIENT_EVIDENCE = ContextVar("transient_evidence", default=None)
REPLAY_ACTIVE = ContextVar("replay_active", default=False)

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


def initialize(db):
    schema = Path(__file__).with_name("schema.sql").read_text(encoding="utf-8")
    db.execute("BEGIN IMMEDIATE")
    try:
        version = db.execute("PRAGMA user_version").fetchone()[0]
        if version == 0:
            for statement in (JOURNAL + schema).split(";"):
                if statement.strip():
                    db.execute(statement)
            db.execute("PRAGMA user_version=1")
        elif version != 1:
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
        # During audit replay the returned value must equal the journaled outcome
        # exactly, so process-local side evidence is suppressed.
        if not REPLAY_ACTIVE.get():
            # Process-local side evidence (e.g. mount crash recovery) never enters the journal.
            if TRANSIENT_RECOVERY.get():
                outcome["recovered"] = True
                TRANSIENT_RECOVERY.set(False)
            side = TRANSIENT_EVIDENCE.get()
            if side:
                outcome.update(side)
                TRANSIENT_EVIDENCE.set(None)
        return outcome
