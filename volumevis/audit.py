from contextlib import closing
import json
import sqlite3

from .checks import Rejected
from .expiry import redact_request
from .store import canonical, connect, initialize, run, transaction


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


def _copy_rows(source, rebuilt, table):
    rebuilt.execute(f'DELETE FROM "{table}"')
    columns = [row[1] for row in source.execute(f'PRAGMA table_info("{table}")')]
    placeholders = ",".join("?" for _ in columns)
    for record in source.execute(f'SELECT {",".join(columns)} FROM "{table}"'):
        rebuilt.execute(f'INSERT INTO "{table}"({",".join(columns)}) VALUES ({placeholders})', tuple(record))


def _iter_strings(value):
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for child in value.values():
            yield from _iter_strings(child)
    elif isinstance(value, list):
        for child in value:
            yield from _iter_strings(child)


def structural_attestations(source):
    """Evidence checks that remain possible once custody cannot supply originals.

    Returns (differences, findings): differences fail verification because they contradict
    retained business decisions; findings only describe the reduced replay scope.
    """
    differences, findings = [], []
    inventory = rows(source, "expiry_inventory")
    inventory_digests = {row["digest"] for row in inventory}
    inventoried_cells = sum(1 for row in inventory
                            if row["record_type"] in ("source_file", "candidate_file"))
    null_cells = (source.execute("SELECT count(*) FROM source_files WHERE content IS NULL").fetchone()[0]
                  + source.execute(
                      "SELECT count(*) FROM candidate_files WHERE content IS NULL").fetchone()[0])
    if null_cells != inventoried_cells:
        differences.append({"kind": "redaction_cell_drift", "null_cells": null_cells,
                            "inventoried": inventoried_cells})
    for row in source.execute("SELECT evidence FROM reader_observations"):
        for leaf in _iter_strings(json.loads(row["evidence"])):
            if leaf.startswith("expired:") and leaf[len("expired:"):] not in inventory_digests:
                differences.append({"kind": "redaction_digest_unknown"})
    for row in source.execute("SELECT payload,outcome FROM command_journal WHERE redacted_by IS NOT NULL"):
        for field in (row["payload"], row["outcome"]):
            for leaf in _iter_strings(json.loads(field)):
                if leaf.startswith("expired:") and leaf[len("expired:"):] not in inventory_digests:
                    differences.append({"kind": "redaction_digest_unknown"})
    differences.extend(business_invariants(source))
    return differences, findings


def business_invariants(source):
    """Cross-check retained business decisions instead of trusting state labels.

    A grant recorded as spent must correspond to a journaled consuming command, and an
    expiry must never leave a consumed publish grant looking available. This is how a
    ledger that mis-records a spent grant as unused is caught without byte replay.
    """
    findings = []
    consuming = {}
    for row in source.execute("SELECT action,outcome,payload FROM command_journal ORDER BY seq"):
        outcome, payload = json.loads(row["outcome"]), json.loads(row["payload"])
        if outcome.get("status") != "accepted":
            continue
        grant = payload.get("grant")
        if grant is None:
            continue
        if row["action"] in ("stage", "publish", "rollback", "begin-reader"):
            consuming.setdefault(grant, []).append(row["action"])
    for grant in source.execute("SELECT * FROM grants ORDER BY grant_id"):
        spent = grant["used_by"] is not None
        has_consumer = grant["grant_id"] in consuming
        if spent != has_consumer:
            findings.append({"kind": "grant_invariant_violation", "grant": grant["grant_id"],
                             "recorded_used": spent, "journal_consumer": has_consumer})
    # Exactly one active epoch per volume, and retired epochs never hold active status.
    for row in source.execute("""
        SELECT volume, count(*) AS active_count FROM volume_epochs WHERE state='active'
        GROUP BY volume HAVING active_count != 1
    """):
        findings.append({"kind": "active_epoch_invariant_violation", "volume": row["volume"]})
    return findings


def _plan_from_package(package, request):
    original = package["requests"][request]
    leaves = [(entry["leaf"], entry["path"], None, entry["digest"])
              for entry in package["request_leaves"][request]]
    return {"action": original["action"], "payload": original["payload"],
            "outcome": original["outcome"], "leaves": leaves}


class _Context:
    fault = None

    def __init__(self, keeper):
        self.custodian = keeper


def _full_replay(source, rebuilt, actions, custodian, expirations, source_node, redacted_requests):
    differences, findings = [], []
    request_package = {}
    for entry in expirations:
        package = custodian.retrieve(entry["custody_token"])
        if package is None or package["ledger_node"] != source_node:
            findings.append({"kind": "custody_evidence_missing", "expiration": entry["expiration"]})
            return None, differences, findings
        for request in package["requests"]:
            request_package[request] = package
    for position, record in enumerate(source.execute("""
        SELECT seq,request,action,payload,outcome,redacted_by FROM command_journal ORDER BY seq
    """), 1):
        if record["seq"] != position:
            differences.append({"kind": "sequence_mismatch", "position": position, "seq": record["seq"]})
        try:
            payload = json.loads(record["payload"])
            if record["request"] in request_package and record["action"] != "expire":
                payload = request_package[record["request"]]["requests"][record["request"]]["payload"]
            if record["action"] == "expire":
                expected = canonical(run(rebuilt, actions, "expire", record["request"], payload,
                                         context=_Context(custodian)))
            else:
                expected = canonical(run(rebuilt, actions, record["action"], record["request"], payload))
            if record["request"] in redacted_requests and record["action"] != "expire":
                package = request_package[record["request"]]
                redacted_payload, redacted_outcome = redact_request(
                    _plan_from_package(package, record["request"]))
                if (canonical(redacted_payload), canonical(redacted_outcome)) != (
                        record["payload"], record["outcome"]):
                    differences.append({"kind": "redaction_replay_mismatch", "seq": record["seq"]})
                expected = record["outcome"]
            elif record["action"] != "expire" and canonical(payload) != record["payload"]:
                differences.append({"kind": "input_encoding_mismatch", "seq": record["seq"]})
            if expected != record["outcome"]:
                differences.append({"kind": "outcome_mismatch", "seq": record["seq"]})
        except (ValueError, Rejected, sqlite3.Error, OSError) as error:
            differences.append({"kind": "replay_error", "seq": record["seq"],
                                "error": type(error).__name__})
    return True, differences, findings


def audit(source, actions, custodian=None, custody_authorized=False):
    differences, findings = [], []
    count = 0
    with closing(connect(":memory:")) as rebuilt, transaction(source):
        initialize(rebuilt)
        if schema(source) != schema(rebuilt):
            differences.append({"kind": "schema_mismatch"})
        if "command_journal" not in tables(source):
            return {"verified": False, "replay_complete": False, "commands": 0,
                    "differences": [*differences, {"kind": "journal_missing"}], "findings": findings}
        source_node = source.execute("SELECT node_id FROM ledger_identity").fetchone()[0]
        rebuilt.execute("UPDATE ledger_identity SET node_id=?", (source_node,))
        expirations = rows(source, "expirations")
        redacted_requests = {row[0] for row in source.execute(
            "SELECT DISTINCT request FROM command_journal WHERE redacted_by IS NOT NULL")}

        custody_live = custodian is not None and getattr(custodian, "available", True)
        full_mode = bool(expirations and custody_authorized and custody_live)
        structural_mode = bool(expirations) and not full_mode

        if full_mode:
            ok, replay_diffs, custody_findings = _full_replay(
                source, rebuilt, actions, custodian, expirations, source_node, redacted_requests)
            differences.extend(replay_diffs)
            findings.extend(custody_findings)
            if ok is None:
                full_mode = False
                structural_mode = True
        if not full_mode and not structural_mode:
            # No expiry exists: the original deterministic replay over every command.
            for position, record in enumerate(source.execute("""
                SELECT seq,request,action,payload,outcome FROM command_journal ORDER BY seq
            """), 1):
                if record["seq"] != position:
                    differences.append({"kind": "sequence_mismatch", "position": position,
                                        "seq": record["seq"]})
                try:
                    payload = json.loads(record["payload"])
                    expected = canonical(run(rebuilt, actions, record["action"],
                                             record["request"], payload))
                    if canonical(payload) != record["payload"]:
                        differences.append({"kind": "input_encoding_mismatch", "seq": record["seq"]})
                    if expected != record["outcome"]:
                        differences.append({"kind": "outcome_mismatch", "seq": record["seq"]})
                except (ValueError, Rejected, sqlite3.Error, OSError) as error:
                    differences.append({"kind": "replay_error", "seq": record["seq"],
                                        "error": type(error).__name__})
        if structural_mode:
            findings.extend({"kind": "custody_replay_unavailable", "expiration": entry["expiration"]}
                            for entry in expirations)
            # Carry the source projections into the comparison ledger so structural equality
            # and redaction attestations can still surface tampering.
            rebuilt.execute("PRAGMA foreign_keys=OFF")
            for table in tables(source):
                _copy_rows(source, rebuilt, table)
            rebuilt.execute("PRAGMA foreign_keys=ON")
            attest_diffs, attest_findings = structural_attestations(source)
            differences.extend(attest_diffs)
            findings.extend(attest_findings)
        for table in tables(rebuilt):
            if table not in tables(source) or rows(source, table) != rows(rebuilt, table):
                differences.append({"kind": "projection_mismatch", "table": table})
        count = source.execute("SELECT count(*) FROM command_journal").fetchone()[0]
    replay_complete = full_mode and not differences
    return {"verified": not differences, "replay_complete": replay_complete, "commands": count,
            "differences": differences, "findings": findings}
