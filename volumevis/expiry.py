"""Expiry of retained synthetic file originals under an independent-custody contract.

An expiry targets one exact source revision by its (source, revision) coordinates,
never by byte content: identical bytes legally retained by another source or
revision are untouched. It only removes material whose read, assembly and
rollback rights have all ended, while generations, watermarks, consumed grants
and refusal facts remain as historical evidence.

The flow has three separately committed phases so a process exit at any window
is recoverable:

  0. register  - eligibility checks, inventory and custody package, ledger row
  1. handoff   - originals persist in the independent custodian (no shared commit)
  2. purge     - online cells are redacted, completion receipt is journaled

After the purge commits, no backup taken inside this system can restore the
online originals; only an explicitly authorized audit may replay them from the
custodian, and ordinary reads never borrow custody authority.
"""

import hashlib
import json

from .checks import Rejected, exact, integer, name, require
from .store import canonical, transaction


def digest_text(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def marker_from_digest(digest):
    return f"expired:{digest}"


def node_id(db):
    return db.execute("SELECT node_id FROM ledger_identity").fetchone()[0]


def eligibility(db, source, revision):
    version = db.execute(
        "SELECT * FROM source_versions WHERE source=? AND revision=?", (source, revision)).fetchone()
    require(version is not None, "source_unknown", source=source, revision=revision)
    head = db.execute("SELECT highwater FROM sources WHERE source=?", (source,)).fetchone()[0]
    require(not (version["disposition"] == "present" and head == revision),
            "expiry_revision_still_head", source=source, revision=revision, highwater=head)
    staged = [row[0] for row in db.execute("""
        SELECT DISTINCT c.candidate FROM candidate_files f JOIN candidates c USING(candidate)
        WHERE f.source=? AND f.revision=? AND c.disposition='staged' ORDER BY c.candidate
    """, (source, revision))]
    require(not staged, "expiry_material_staged", source=source, revision=revision, candidates=staged)
    epochs = [dict(volume=row[0], epoch=row[1], state=row[2]) for row in db.execute("""
        SELECT DISTINCT e.volume, e.epoch, e.state FROM volume_epochs e
        JOIN candidate_files f ON f.candidate=e.candidate
        WHERE f.source=? AND f.revision=? AND e.state != 'retired' ORDER BY e.volume, e.epoch
    """, (source, revision))]
    require(not epochs, "expiry_material_in_use", source=source, revision=revision, epochs=epochs)


def provenance_map(db):
    return {
        (row["volume"], row["epoch"], row["path"]): (row["source"], row["revision"])
        for row in db.execute("""
            SELECT e.volume, e.epoch, f.path, f.source, f.revision
            FROM volume_epochs e JOIN candidate_files f ON f.candidate=e.candidate
        """)
    }


def handle_volume(db, handle):
    row = db.execute("""
        SELECT r.volume, h.opened_epoch, h.path FROM open_handles h
        JOIN reader_sessions r ON r.session=h.session WHERE h.handle=?
    """, (handle,)).fetchone()
    return None if row is None else (row["volume"], row["opened_epoch"], row["path"])


def scan(db, source, revision):
    """Collect every online leaf holding the revision's originals, before purging."""
    coords = (source, revision)
    provenance = provenance_map(db)
    file_inventory, observation_plans, request_plans = [], {}, {}

    for row in db.execute(
            "SELECT path,content FROM source_files WHERE source=? AND revision=? ORDER BY path", coords):
        file_inventory.append(("source_file", f"{source}/{revision}/{row['path']}", row["path"],
                               digest_text(row["content"])))
    for row in db.execute("""
        SELECT candidate,path,content FROM candidate_files
        WHERE source=? AND revision=? ORDER BY candidate,path
    """, coords):
        file_inventory.append(("candidate_file", f"{row['candidate']}/{row['path']}", row["path"],
                               digest_text(row["content"])))

    for row in db.execute("""
        SELECT o.*, r.volume FROM reader_observations o
        JOIN reader_sessions r ON r.session=o.session ORDER BY o.observation
    """):
        evidence = json.loads(row["evidence"])
        leaves = []
        if row["kind"] == "bundle":
            for path, entry in evidence.items():
                if entry is not None and provenance.get((row["volume"], row["read_epoch"], path)) == coords:
                    leaves.append((f"bundle:{path}", path, entry["text"], entry["digest"]))
        else:
            handle = db.execute("SELECT * FROM open_handles WHERE handle=?", (row["handle"],)).fetchone()
            if handle is not None:
                if evidence["opened"] is not None and provenance.get(
                        (row["volume"], handle["opened_epoch"], handle["path"])) == coords:
                    leaves.append(("handle:opened", handle["path"], evidence["opened"]["text"],
                                   evidence["opened"]["digest"]))
                if evidence["fresh"] is not None and provenance.get(
                        (row["volume"], row["active_epoch"], handle["path"])) == coords:
                    leaves.append(("handle:fresh", handle["path"], evidence["fresh"]["text"],
                                   evidence["fresh"]["digest"]))
        if leaves:
            observation_plans[row["observation"]] = leaves
            for leaf, path, text, text_digest in leaves:
                file_inventory.append(("observation", f"{row['observation']}|{leaf}", path, text_digest))

    for row in db.execute("SELECT * FROM command_journal ORDER BY seq"):
        payload, outcome = json.loads(row["payload"]), json.loads(row["outcome"])
        leaves = _journal_leaves(db, row["action"], payload, outcome, provenance, coords)
        if leaves:
            request_plans[row["request"]] = {"action": row["action"], "payload": payload,
                                             "outcome": outcome, "leaves": leaves}
            basis = canonical({"payload": payload, "outcome": outcome})
            file_inventory.append(("journal_request", row["request"], None,
                                   hashlib.sha256(basis.encode("ascii")).hexdigest()))
    return file_inventory, observation_plans, request_plans


def _journal_leaves(db, action, payload, outcome, provenance, coords):
    leaves = []
    if action == "receive" and (payload.get("source"), payload.get("revision")) == coords:
        leaves.extend(("receive:file:" + path, path, text, digest_text(text))
                      for path, text in sorted(payload["files"].items()))
        return leaves
    if action == "read-bundle" and outcome.get("evidence"):
        volume = db.execute("SELECT volume FROM reader_sessions WHERE session=?",
                            (payload["session"],)).fetchone()[0]
        for path, entry in outcome["evidence"].items():
            if entry is not None and provenance.get((volume, outcome["read_epoch"], path)) == coords:
                leaves.append((f"bundle:{path}", path, entry["text"], entry["digest"]))
    elif action in ("read-open", "open-file") and outcome.get("evidence", outcome.get("file")):
        handle = payload.get("handle") or outcome.get("handle")
        located = handle_volume(db, handle)
        if located is None:
            return leaves
        volume, opened_epoch, path = located
        evidence = outcome.get("evidence")
        if evidence is not None:
            if evidence["opened"] is not None and provenance.get((volume, opened_epoch, path)) == coords:
                leaves.append(("handle:opened", path, evidence["opened"]["text"],
                               evidence["opened"]["digest"]))
            if evidence["fresh"] is not None and provenance.get(
                    (volume, outcome["active_epoch"], path)) == coords:
                leaves.append(("handle:fresh", path, evidence["fresh"]["text"],
                               evidence["fresh"]["digest"]))
        elif outcome["file"] is not None and provenance.get((volume, opened_epoch, path)) == coords:
            leaves.append(("open:file", path, outcome["file"]["text"], outcome["file"]["digest"]))
    return leaves


def redact_evidence(evidence, leaves):
    result = json.loads(json.dumps(evidence))
    wanted = {leaf[0] for leaf in leaves}
    if "opened" in result or "fresh" in result:
        for key in ("opened", "fresh"):
            if result[key] is not None and f"handle:{key}" in wanted:
                text_digest = next(leaf[3] for leaf in leaves if leaf[0] == f"handle:{key}")
                result[key] = {**result[key], "text": marker_from_digest(text_digest), "expired": True}
        return result
    for leaf, path, _text, text_digest in leaves:
        if leaf.startswith("bundle:") and result.get(path) is not None:
            result[path] = {**result[path], "text": marker_from_digest(text_digest), "expired": True}
    return result


def redact_request(plan):
    payload, outcome = json.loads(json.dumps(plan["payload"])), json.loads(json.dumps(plan["outcome"]))
    wanted = {leaf[0] for leaf in plan["leaves"]}
    if plan["action"] == "receive":
        payload["files"] = {path: marker_from_digest(text_digest)
                            for _leaf, path, _text, text_digest in plan["leaves"]}
        return payload, outcome
    if "evidence" in outcome:
        outcome["evidence"] = redact_evidence(outcome["evidence"], plan["leaves"])
    if outcome.get("file") is not None and "open:file" in wanted:
        text_digest = next(leaf[3] for leaf in plan["leaves"] if leaf[0] == "open:file")
        outcome["file"] = {**outcome["file"], "text": marker_from_digest(text_digest), "expired": True}
    return payload, outcome


def build_package(db, expiration, source, revision, inventory, observation_plans, request_plans):
    files = {row["path"]: row["content"] for row in db.execute(
        "SELECT path,content FROM source_files WHERE source=? AND revision=? ORDER BY path", (source, revision))}
    observations = {}
    for observation, leaves in sorted(observation_plans.items()):
        observations[observation] = [
            {"leaf": leaf, "path": path, "text": text, "digest": text_digest}
            for leaf, path, text, text_digest in leaves]
    requests, request_leaves = {}, {}
    for request, plan in sorted(request_plans.items()):
        requests[request] = {"action": plan["action"], "payload": plan["payload"],
                             "outcome": plan["outcome"]}
        request_leaves[request] = [
            {"leaf": leaf, "path": path, "digest": text_digest}
            for leaf, path, _text, text_digest in plan["leaves"]]
    return {
        "ledger_node": node_id(db), "source": source, "revision": revision,
        "version_digest": db.execute(
            "SELECT digest FROM source_versions WHERE source=? AND revision=?", (source, revision)).fetchone()[0],
        "expiration": expiration, "files": dict(sorted(files.items())),
        "observations": observations, "requests": requests, "request_leaves": request_leaves,
        "inventory": [{"record_type": t, "record_key": k, "path": p, "digest": d}
                      for t, k, p, d in sorted(inventory)],
    }


def custody_token(db, source, revision):
    basis = canonical([node_id(db), source, revision])
    return hashlib.sha256(basis.encode("ascii")).hexdigest()


def _journal_refusal(db, request, payload, error):
    outcome = error.result
    db.execute("INSERT INTO command_journal(request,action,payload,outcome) VALUES (?,?,?,?)",
               (request, "expire", canonical(payload), canonical(outcome)))
    return outcome


def run_expire(db, request, data, context=None):
    name(request)
    exact(data, ("expiration", "source", "revision"))
    expiration, source = name(data["expiration"]), name(data["source"])
    revision = integer(data["revision"], 1)
    fault = getattr(context, "fault", None)
    custodian = getattr(context, "custodian", None)

    with transaction(db, write=True):
        prior = db.execute(
            "SELECT outcome FROM command_journal WHERE request=?", (request,)).fetchone()
        if prior is not None:
            return json.loads(prior["outcome"])
        registered = db.execute(
            "SELECT * FROM expirations WHERE request=?", (request,)).fetchone()
        if registered is None:
            duplicate = db.execute(
                "SELECT expiration FROM expirations WHERE source=? AND revision=?",
                (source, revision)).fetchone()
            if duplicate is not None:
                return _journal_refusal(db, request, data,
                                        Rejected("expiration_exists", source=source, revision=revision,
                                                 expiration=duplicate["expiration"]))
            try:
                eligibility(db, source, revision)
            except Rejected as error:
                return _journal_refusal(db, request, data, error)
            inventory, observation_plans, request_plans = scan(db, source, revision)
            package = build_package(db, expiration, source, revision, inventory,
                                    observation_plans, request_plans)
            token = custody_token(db, source, revision)
            db.execute("""
                INSERT INTO expirations(expiration,request,ledger_node,source,revision,state,
                                        digest,file_count,record_count,custody_token)
                VALUES (?,?,?,?,?,'registered',?,?,?,?)
            """, (expiration, request, package["ledger_node"], source, revision, package["version_digest"],
                  len(package["files"]), len(inventory), token))
            db.executemany("""
                INSERT INTO expiry_inventory(expiration,record_type,record_key,path,digest)
                VALUES (?,?,?,?,?)
            """, [(expiration, *row) for row in sorted(inventory)])
            state = {"package": package, "token": token, "observation_plans": observation_plans,
                     "request_plans": request_plans}
        else:
            state = None
    if fault == "after_register":
        raise RuntimeError("injected exit after registration commit")
    return _resume(db, request, expiration, source, revision, custodian, fault, state)


def _resume(db, request, expiration, source, revision, custodian, fault, state):
    row = db.execute("SELECT * FROM expirations WHERE request=?", (request,)).fetchone()
    require(custodian is not None, "custodian_unconfigured")
    token = row["custody_token"]
    if row["state"] == "registered":
        if state is not None:
            package = state["package"]
        else:
            package = custodian.retrieve(token)
            if package is None:
                # A previous process died (or found the custodian unreachable) before
                # handoff. The online originals are still intact at this state, so the
                # package can be rebuilt deterministically and delivered once.
                inventory, observation_plans, request_plans = scan(db, source, revision)
                package = build_package(db, expiration, source, revision, inventory,
                                        observation_plans, request_plans)
        custodian.handoff(token, package)
        with transaction(db, write=True):
            db.execute("UPDATE expirations SET state='delivered' WHERE request=?", (request,))
        if fault == "after_handoff":
            raise RuntimeError("injected exit after custody handoff")
    return _purge(db, request, expiration, source, revision, custodian, token, fault)


def _purge(db, request, expiration, source, revision, custodian, token, fault):
    row = db.execute("SELECT * FROM expirations WHERE request=?", (request,)).fetchone()
    with transaction(db, write=True):
        receipt = db.execute(
            "SELECT outcome FROM command_journal WHERE request=?", (request,)).fetchone()
        if receipt is not None:
            return json.loads(receipt["outcome"])
        counts = {"source_files": 0, "candidate_files": 0, "observations": 0, "requests": 0}
        if row["state"] != "expired":
            _, observation_plans, request_plans = scan(db, source, revision)
            counts["source_files"] = db.execute(
                "UPDATE source_files SET content=NULL WHERE source=? AND revision=?",
                (source, revision)).rowcount
            counts["candidate_files"] = db.execute(
                "UPDATE candidate_files SET content=NULL WHERE source=? AND revision=?",
                (source, revision)).rowcount
            for observation, leaves in observation_plans.items():
                record = db.execute(
                    "SELECT evidence FROM reader_observations WHERE observation=?", (observation,)).fetchone()
                redacted = canonical(redact_evidence(json.loads(record["evidence"]), leaves))
                db.execute("UPDATE reader_observations SET evidence=? WHERE observation=?",
                           (redacted, observation))
            counts["observations"] = len(observation_plans)
            for request_id, plan in request_plans.items():
                record = db.execute(
                    "SELECT payload,outcome FROM command_journal WHERE request=?", (request_id,)).fetchone()
                payload, outcome = redact_request({**plan, "payload": json.loads(record["payload"]),
                                                   "outcome": json.loads(record["outcome"])})
                db.execute("""
                    UPDATE command_journal SET payload=?,outcome=?,redacted_by=? WHERE request=?
                """, (canonical(payload), canonical(outcome), expiration, request_id))
            counts["requests"] = len(request_plans)
            db.execute("UPDATE expirations SET state='expired' WHERE request=?", (request,))
        outcome = {"status": "accepted", "decision": "expired", "expiration": expiration,
                   "source": source, "revision": revision, "state": "expired",
                   "custody_token": token, "purged": counts, "digest": row["digest"]}
        db.execute("""
            INSERT INTO command_journal(request,action,payload,outcome,redacted_by)
            VALUES (?,?,?,?,?)
        """, (request, "expire", canonical({"expiration": expiration, "source": source,
                                            "revision": revision}), canonical(outcome), expiration))
    db.execute("VACUUM")
    if fault == "after_purge":
        raise RuntimeError("injected exit after purge commit")
    return outcome
