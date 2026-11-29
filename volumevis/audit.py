from contextlib import closing
import json
import sqlite3

from .checks import Rejected
from .filesystem import MOUNTS
from .store import REPLAY_ACTIVE, canonical, connect, initialize, run, transaction


def tables(db):
    return [row[0] for row in db.execute("""
        SELECT name FROM sqlite_schema
        WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name
    """)]


def rows(db, table):
    # Names come from SQLite's catalog or an allowlisted snapshot selection.
    quoted = '"' + table.replace('"', '""') + '"'
    records = (dict(row) for row in db.execute(f"SELECT * FROM {quoted}"))
    return sorted(records, key=canonical)


def snapshot(db, table):
    with transaction(db):
        business = [name for name in tables(db) if name != "command_journal"]
        if table != "all" and table not in business:
            raise ValueError("unknown snapshot projection")
        selection = business if table == "all" else [table]
        return {name: rows(db, name) for name in selection}


def schema(db):
    return list(map(tuple, db.execute("""
        SELECT type, name, sql FROM sqlite_schema
        WHERE name NOT LIKE 'sqlite_%' ORDER BY type, name
    """)))


def audit(source, actions):
    differences = []
    count = 0
    with closing(connect(":memory:")) as rebuilt, transaction(source):
        initialize(rebuilt)
        if schema(source) != schema(rebuilt):
            differences.append({"kind": "schema_mismatch"})
        if "command_journal" not in tables(source):
            return {"verified": False, "commands": 0,
                    "differences": [*differences, {"kind": "journal_missing"}]}
        for count, record in enumerate(source.execute("""
            SELECT seq,request,action,payload,outcome FROM command_journal ORDER BY seq
        """), 1):
            if record["seq"] != count:
                differences.append({"kind": "sequence_mismatch", "position": count, "seq": record["seq"]})
            try:
                payload = json.loads(record["payload"])
                # Replay must not move or fence the real mount pointer, attach transient
                # evidence, or otherwise diverge from the deterministic journaled receipt.
                with MOUNTS.replay_mode():
                    token = REPLAY_ACTIVE.set(True)
                    try:
                        expected = canonical(run(rebuilt, actions, record["action"],
                                                 record["request"], payload))
                    finally:
                        REPLAY_ACTIVE.reset(token)
                if canonical(payload) != record["payload"]:
                    differences.append({"kind": "input_encoding_mismatch", "seq": record["seq"]})
                if expected != record["outcome"]:
                    differences.append({"kind": "outcome_mismatch", "seq": record["seq"]})
            except (ValueError, Rejected, sqlite3.Error, OSError) as error:
                differences.append({"kind": "replay_error", "seq": record["seq"],
                                    "error": type(error).__name__})
        for table in tables(rebuilt):
            if table not in tables(source) or rows(source, table) != rows(rebuilt, table):
                differences.append({"kind": "projection_mismatch", "table": table})
    return {"verified": not differences, "commands": count, "differences": differences}
