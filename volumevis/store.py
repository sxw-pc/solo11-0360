import json
from pathlib import Path
import secrets
import sqlite3
from contextlib import contextmanager

from .checks import Rejected, name

JOURNAL = """
CREATE TABLE command_journal (
    seq INTEGER PRIMARY KEY,
    request TEXT NOT NULL UNIQUE,
    action TEXT NOT NULL,
    payload TEXT NOT NULL,
    outcome TEXT NOT NULL,
    redacted_by TEXT
) STRICT;
"""

EXPIRED_PREFIX = "expired:"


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


def _redacted_match(stored_payload, action, encoded):
    """Compare a redacted journal entry against a fresh input.

    Expiry replaces original bytes with digest-bearing markers, so a replay of the
    same request no longer has identical canonical text. Marked leaves act as
    wildcards while every structural field, identifier and unmarked leaf still
    participates in the equality check.
    """
    def walk(stored, candidate):
        if isinstance(stored, dict):
            return (isinstance(candidate, dict) and stored.keys() == candidate.keys()
                    and all(walk(stored[key], candidate[key]) for key in stored))
        if isinstance(stored, list):
            return (isinstance(candidate, list) and len(stored) == len(candidate)
                    and all(walk(a, b) for a, b in zip(stored, candidate)))
        if isinstance(stored, str) and stored.startswith(EXPIRED_PREFIX):
            return True
        return stored == candidate

    try:
        return walk(json.loads(stored_payload), json.loads(encoded))
    except (TypeError, ValueError):
        return False


def initialize(db):
    schema = Path(__file__).with_name("schema.sql").read_text(encoding="utf-8")
    db.execute("BEGIN IMMEDIATE")
    try:
        version = db.execute("PRAGMA user_version").fetchone()[0]
        if version == 0:
            for statement in (JOURNAL + schema).split(";"):
                if statement.strip():
                    db.execute(statement)
            db.execute("INSERT INTO ledger_identity(node_id) VALUES (?)", (secrets.token_hex(16),))
            db.execute("PRAGMA user_version=2")
        elif version == 1:
            # Rebuild the journal to add the redaction column; business projections stay untouched.
            db.execute("ALTER TABLE command_journal RENAME TO command_journal_v1")
            for statement in JOURNAL.split(";"):
                if statement.strip():
                    db.execute(statement)
            db.execute("""
                INSERT INTO command_journal(seq,request,action,payload,outcome,redacted_by)
                SELECT seq,request,action,payload,outcome,NULL FROM command_journal_v1
            """)
            db.execute("DROP TABLE command_journal_v1")
            for statement in schema.split(";"):
                if statement.strip():
                    db.execute(statement)
            db.execute("INSERT INTO ledger_identity(node_id) VALUES (?)", (secrets.token_hex(16),))
            db.execute("PRAGMA user_version=2")
        elif version != 2:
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


def run(db, actions, action, request, payload, context=None):
    name(request)
    encoded = canonical(payload)
    if action == "expire":
        # Expiry spans several committed transactions and an external custody
        # handoff, so it cannot run inside the ordinary single-transaction path.
        from .expiry import run_expire
        return run_expire(db, request, payload, context)
    with transaction(db, write=True):
        previous = db.execute(
            "SELECT action,payload,outcome,redacted_by FROM command_journal WHERE request=?", (request,)
        ).fetchone()
        if previous is not None:
            if previous["redacted_by"] is not None:
                if previous["action"] != action or not _redacted_match(
                        previous["payload"], action, encoded):
                    return {"status": "rejected", "code": "request_conflict"}
                return json.loads(previous["outcome"])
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
