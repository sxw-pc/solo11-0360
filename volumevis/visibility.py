"""Prove a named reader cohort observed a specific epoch or exact byte bundle."""

import json

from .checks import absent, choice, exact, integer, name, one, require, roster
from .paths import asset_path, byte_digest
from .publication import epoch_manifest, epoch_row
from .store import canonical


def distinct(items, validate):
    values = sorted(validate(item) for item in roster(items, 32))
    require(len(set(values)) == len(values), "duplicate_trial_member")
    return values


def declare_trial(db, data):
    exact(data, ("trial", "volume", "target", "sessions", "paths", "policy"))
    trial, volume, target = name(data["trial"]), name(data["volume"]), integer(data["target"], 1)
    policy = choice(data["policy"], ("epoch", "bytes"))
    members = distinct(data["sessions"], name)
    paths = distinct(data["paths"], asset_path)
    epoch = epoch_row(db, volume, target)
    require(epoch["state"] != "retired", "epoch_retired", epoch=target)
    absent(db, "SELECT 1 FROM visibility_trials WHERE trial=?", (trial,), "trial_exists")
    for session in members:
        row = one(db, "SELECT volume,state FROM reader_sessions WHERE session=?", (session,), "reader_unknown")
        require(row["volume"] == volume and row["state"] == "open", "invalid_trial_reader", session=session)
    db.execute("INSERT INTO visibility_trials VALUES (?,?,?,?,'collecting')", (trial, volume, target, policy))
    db.executemany("INSERT INTO visibility_receipts(trial,session) VALUES (?,?)",
                   [(trial, session) for session in members])
    db.executemany("INSERT INTO visibility_paths VALUES (?,?)", [(trial, path) for path in paths])
    return {"trial": trial, "target": target, "readers": members, "paths": paths, "policy": policy}


def collecting(db, trial):
    row = one(db, "SELECT * FROM visibility_trials WHERE trial=?", (trial,), "trial_unknown")
    require(row["status"] == "collecting", "trial_closed", status=row["status"])
    return row


def attach_receipt(db, data):
    exact(data, ("trial", "observation"))
    trial, observation = name(data["trial"]), name(data["observation"])
    specification = collecting(db, trial)
    read = one(db, "SELECT * FROM reader_observations WHERE observation=?", (observation,), "observation_unknown")
    member = one(db, "SELECT * FROM visibility_receipts WHERE trial=? AND session=?", (trial, read["session"]),
                 "observation_outside_cohort", session=read["session"])
    require(member["observation"] is None, "trial_reader_already_evidenced", session=read["session"])
    absent(db, "SELECT 1 FROM visibility_receipts WHERE observation=?", (observation,), "observation_already_used")
    require(read["kind"] == "bundle", "coherent_bundle_required")
    require(read["active_epoch"] >= specification["target"], "observation_precedes_target")
    observed = json.loads(read["evidence"])
    paths = [record[0] for record in db.execute("SELECT path FROM visibility_paths WHERE trial=? ORDER BY path", (trial,))]
    require(sorted(observed) == paths, "receipt_path_set_mismatch", expected=paths)
    target_manifest = epoch_manifest(db, specification["volume"], specification["target"])
    differences = []
    for path in paths:
        actual = observed[path]
        expected = target_manifest.get(path)
        actual_digest = None if actual is None else actual["digest"]
        expected_digest = None if expected is None else byte_digest(expected)
        if actual_digest != expected_digest:
            differences.append({"path": path, "expected": expected_digest, "actual": actual_digest})
    if specification["policy"] == "epoch" and read["read_epoch"] != specification["target"]:
        differences.append({"expected_epoch": specification["target"], "actual_epoch": read["read_epoch"]})
    db.execute("""
        UPDATE visibility_receipts SET observation=?,qualified=?,findings=? WHERE trial=? AND session=?
    """, (observation, not differences, canonical(differences), trial, read["session"]))
    return {"trial": trial, "session": read["session"], "qualified": not differences, "differences": differences}


def close_trial(db, data):
    exact(data, ("trial",))
    trial = name(data["trial"])
    specification = collecting(db, trial)
    rows = list(db.execute("SELECT * FROM visibility_receipts WHERE trial=? ORDER BY session", (trial,)))
    missing = [row["session"] for row in rows if row["observation"] is None]
    require(not missing, "visibility_evidence_missing", readers=missing)
    divergent = [row["session"] for row in rows if not row["qualified"]]
    decision = "divergent" if divergent else "confirmed"
    db.execute("UPDATE visibility_trials SET status=? WHERE trial=?", (decision, trial))
    return {"trial": trial, "decision": decision, "target": specification["target"], "divergent": divergent,
            "observations": [row["observation"] for row in rows]}
