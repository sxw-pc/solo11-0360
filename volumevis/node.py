"""The workload node's durable temporary supply, separate from the central ledger.

The central publication database and this node database are two independent
SQLite stores committed by different processes. Nothing here joins a central
and a node transaction: cross-store hand-offs are durable review and receipt
rows exchanged as credentials and actual results. A node process may exit and
reopen its root; the journal plus the on-disk generations reconcile recovery.
"""

from contextlib import contextmanager
from contextvars import ContextVar

from .checks import Rejected, absent, exact, integer, name, one, require, string
from .filesystem import NodeVolume
from .paths import asset_path, byte_digest
from .store import canonical, connect, transaction

# When set, node handlers run inside an in-memory audit replay. They must not
# touch the real node root and must skip every write to the central database.
REPLAY = ContextVar("node_audit_replay", default=False)

NODE_ISSUERS = {
    "node-enroll": "node-oncall",
    "node-write": "node-oncall",
    "node-retain": "node-oncall",
    "node-read": "node-oncall",
}

NODE_SCHEMA = """
CREATE TABLE node_grants (
    grant_id TEXT PRIMARY KEY,
    volume TEXT NOT NULL,
    kind TEXT NOT NULL,
    issuer TEXT NOT NULL,
    used_by TEXT
) STRICT;

CREATE TABLE node_enrollments (
    volume TEXT NOT NULL,
    path TEXT NOT NULL,
    session TEXT NOT NULL,
    state TEXT NOT NULL CHECK(state IN ('active','withdrawn')),
    PRIMARY KEY(volume,path)
) STRICT;

CREATE TABLE node_adjustments (
    adjustment TEXT PRIMARY KEY,
    volume TEXT NOT NULL,
    path TEXT NOT NULL,
    digest TEXT NOT NULL,
    staged_seq INTEGER NOT NULL,
    apply_seq INTEGER,
    fence_epoch INTEGER NOT NULL DEFAULT 0,
    state TEXT NOT NULL CHECK(state IN ('staged','applied','removed','settled','restored'))
) STRICT;

CREATE TABLE node_reviews (
    review TEXT PRIMARY KEY,
    volume TEXT NOT NULL,
    path TEXT NOT NULL,
    adjustment TEXT NOT NULL,
    policy TEXT NOT NULL CHECK(policy IN ('identity','expectation')),
    state TEXT NOT NULL CHECK(state IN ('registered','settled','retained','deferred'))
) STRICT;

CREATE TABLE node_receipts (
    review TEXT PRIMARY KEY REFERENCES node_reviews(review),
    volume TEXT NOT NULL,
    epoch INTEGER NOT NULL,
    candidate TEXT NOT NULL,
    digest TEXT NOT NULL,
    delivery_seq INTEGER NOT NULL,
    decision TEXT NOT NULL CHECK(decision IN ('settled','retained','deferred'))
) STRICT;

CREATE TABLE node_retention (
    token TEXT PRIMARY KEY,
    volume TEXT NOT NULL,
    path TEXT NOT NULL,
    adjustment TEXT NOT NULL,
    digest TEXT NOT NULL,
    state TEXT NOT NULL CHECK(state IN ('held','consumed','restored'))
) STRICT;

CREATE TABLE node_observations (
    observation TEXT PRIMARY KEY,
    volume TEXT NOT NULL,
    session TEXT NOT NULL,
    path TEXT NOT NULL,
    active_epoch INTEGER NOT NULL,
    live_seq INTEGER NOT NULL,
    source TEXT NOT NULL CHECK(source IN ('local','volume')),
    digest TEXT,
    event_seq INTEGER NOT NULL
) STRICT;
"""


def initialize_node(db):
    from .store import JOURNAL
    db.execute("BEGIN IMMEDIATE")
    try:
        existing = db.execute(
            "SELECT 1 FROM sqlite_schema WHERE type='table' AND name='command_journal'"
        ).fetchone()
        if existing is None:
            for statement in (JOURNAL + NODE_SCHEMA).split(";"):
                if statement.strip():
                    db.execute(statement)
        db.commit()
    except BaseException:
        db.rollback()
        raise


class NodeStore:
    """One node root with its own SQLite ledger and real staging directory."""

    def __init__(self, db, root):
        self.db = db
        self.disk = NodeVolume(root)
        self.last_epoch = 0

    def cached_epoch(self, observed):
        # The node only learns central epochs from real reads or delivered
        # receipts. It never queries central private state during its own
        # commit, and never trusts a clock.
        if observed is not None and observed > self.last_epoch:
            self.last_epoch = observed
        return self.last_epoch

    def grant(self, data, central=None, event_seq=None):
        exact(data, ("grant", "volume", "kind", "issuer"))
        grant, volume = name(data["grant"]), name(data["volume"])
        require(data["kind"] in NODE_ISSUERS, "invalid_choice", value=data["kind"])
        require(data["issuer"] == NODE_ISSUERS[data["kind"]], "wrong_authority",
                expected=NODE_ISSUERS[data["kind"]])
        absent(self.db, "SELECT 1 FROM node_grants WHERE grant_id=?", (grant,), "grant_exists")
        self.db.execute("INSERT INTO node_grants VALUES (?,?,?,?,NULL)",
                        (grant, volume, data["kind"], data["issuer"]))
        return {"grant": grant, "kind": data["kind"], "volume": volume}

    def permit(self, grant, volume, kinds):
        row = one(self.db, "SELECT * FROM node_grants WHERE grant_id=?", (name(grant),), "grant_unknown")
        require(row["volume"] == volume and row["kind"] in kinds, "grant_scope_mismatch")
        require(row["used_by"] is None, "grant_consumed", used_by=row["used_by"])
        return row["kind"]

    def spend(self, grant, subject):
        self.db.execute("UPDATE node_grants SET used_by=? WHERE grant_id=?", (subject, grant))

    def enrollment(self, volume, path):
        return self.db.execute(
            "SELECT * FROM node_enrollments WHERE volume=? AND path=?", (volume, path)
        ).fetchone()

    def require_enrolled(self, volume, path):
        row = self.enrollment(volume, path)
        require(row is not None and row["state"] == "active", "path_not_enrolled", path=path)
        return row

    def enroll(self, data, central, event_seq):
        exact(data, ("volume", "session", "path", "grant"))
        volume, session, path = name(data["volume"]), name(data["session"]), asset_path(data["path"])
        self.permit(data["grant"], volume, ("node-enroll",))
        existing = self.enrollment(volume, path)
        require(existing is None, "path_already_enrolled", path=path)
        if not REPLAY.get():
            reader = one(central, "SELECT * FROM reader_sessions WHERE session=?", (session,),
                         "reader_unknown")
            require(reader["volume"] == volume and reader["mode"] == "follow"
                    and reader["state"] == "open", "invalid_follow_reader", session=session)
        self.db.execute("INSERT INTO node_enrollments VALUES (?,?,?, 'active')",
                        (volume, path, session))
        self.spend(data["grant"], f"{volume}/{path}")
        return {"volume": volume, "path": path, "session": session, "decision": "enrolled"}

    def accept(self, data, central, event_seq):
        exact(data, ("volume", "path", "adjustment", "content", "grant"))
        volume, path = name(data["volume"]), asset_path(data["path"])
        adjustment = name(data["adjustment"])
        string(data["content"])
        self.require_enrolled(volume, path)
        self.permit(data["grant"], volume, ("node-write",))
        absent(self.db, "SELECT 1 FROM node_adjustments WHERE adjustment=?", (adjustment,),
               "adjustment_exists")
        content = data["content"].encode("utf-8")
        digest = byte_digest(content)
        if not REPLAY.get():
            self.disk.stage_adjustment(adjustment, path, content)
        self.db.execute("""
            INSERT INTO node_adjustments(adjustment,volume,path,digest,staged_seq,state)
            VALUES (?,?,?,?,?,'staged')
        """, (adjustment, volume, path, digest, event_seq))
        self.spend(data["grant"], adjustment)
        return {"adjustment": adjustment, "path": path, "digest": digest, "decision": "accepted"}

    def applied_seq(self, adjustment):
        row = one(self.db, "SELECT * FROM node_adjustments WHERE adjustment=?", (adjustment,),
                  "adjustment_unknown", adjustment=adjustment)
        require(row["state"] in ("staged", "applied"), "adjustment_not_pending",
                adjustment=adjustment, state=row["state"])
        return row

    def apply(self, data, central, event_seq):
        exact(data, ("volume", "path", "adjustment", "grant"), ("fence_epoch",))
        volume, path = name(data["volume"]), asset_path(data["path"])
        adjustment = name(data["adjustment"])
        self.require_enrolled(volume, path)
        self.permit(data["grant"], volume, ("node-write",))
        row = self.applied_seq(adjustment)
        require(row["path"] == path and row["volume"] == volume, "adjustment_path_mismatch")
        if row["state"] == "applied":
            return {"adjustment": adjustment, "seq": row["apply_seq"], "decision": "already-applied"}
        content = None if REPLAY.get() else self.disk.staged_bytes(adjustment, path)
        if not REPLAY.get():
            require(content is not None, "staged_bytes_missing", adjustment=adjustment)
            require(byte_digest(content) == row["digest"], "staged_bytes_corrupt")
        seq = event_seq
        if not REPLAY.get():
            self.disk.install_generation(seq, path, content)
            self.disk.activate(path, seq)
            self.disk.discard_staging(adjustment)
            fence = self.last_epoch
        else:
            # The fence is the central epoch the original apply actually
            # observed, frozen into the journaled payload for self-contained
            # replay without a central connection.
            fence = integer(data["fence_epoch"], 0)
        self.db.execute("""
            UPDATE node_adjustments SET apply_seq=?, fence_epoch=?, state='applied'
            WHERE adjustment=?
        """, (seq, fence, adjustment))
        return {"adjustment": adjustment, "seq": seq, "decision": "applied",
                "fence_epoch": fence}

    def remove(self, data, central, event_seq):
        exact(data, ("volume", "path", "adjustment", "grant"))
        volume, path = name(data["volume"]), asset_path(data["path"])
        adjustment = name(data["adjustment"])
        self.require_enrolled(volume, path)
        self.permit(data["grant"], volume, ("node-write",))
        row = self.applied_seq(adjustment)
        require(row["path"] == path, "adjustment_path_mismatch")
        if not REPLAY.get():
            self.disk.remove(path)
        self.db.execute("UPDATE node_adjustments SET state='removed' WHERE adjustment=?", (adjustment,))
        return {"adjustment": adjustment, "decision": "removed"}

    def retain(self, data, central, event_seq):
        exact(data, ("volume", "path", "adjustment", "token", "grant"))
        volume, path = name(data["volume"]), asset_path(data["path"])
        adjustment, token = name(data["adjustment"]), name(data["token"])
        self.require_enrolled(volume, path)
        self.permit(data["grant"], volume, ("node-retain",))
        row = one(self.db, "SELECT * FROM node_adjustments WHERE adjustment=?", (adjustment,),
                  "adjustment_unknown", adjustment=adjustment)
        require(row["path"] == path and row["volume"] == volume, "adjustment_path_mismatch")
        absent(self.db, "SELECT 1 FROM node_retention WHERE token=?", (token,), "retention_exists")
        if not REPLAY.get():
            content = self.disk.generation_bytes(row["apply_seq"], path)
            require(content is not None and byte_digest(content) == row["digest"],
                    "retention_source_missing", adjustment=adjustment)
            self.disk.retain_copy(token, path, content)
        self.db.execute("INSERT INTO node_retention VALUES (?,?,?,?,?, 'held')",
                        (token, volume, path, adjustment, row["digest"]))
        self.spend(data["grant"], token)
        return {"token": token, "adjustment": adjustment, "digest": row["digest"],
                "decision": "retained"}

    def restore(self, data, central, event_seq):
        exact(data, ("volume", "path", "token", "grant"), ("fence_epoch",))
        volume, path = name(data["volume"]), asset_path(data["path"])
        token = name(data["token"])
        self.require_enrolled(volume, path)
        self.permit(data["grant"], volume, ("node-retain",))
        kept = one(self.db, "SELECT * FROM node_retention WHERE token=?", (token,),
                   "retention_unknown", token=token)
        require(kept["path"] == path and kept["volume"] == volume, "retention_path_mismatch")
        # A retained copy of an adjustment the formal release genuinely
        # absorbed can never come back as a temporary override.
        settled = self.db.execute(
            "SELECT 1 FROM node_adjustments WHERE adjustment=? AND state='settled'",
            (kept["adjustment"],)).fetchone()
        require(settled is None, "retention_adjustment_settled", adjustment=kept["adjustment"])
        require(kept["state"] == "held", "retention_unavailable", state=kept["state"])
        content = None if REPLAY.get() else self.disk.retained_bytes(token, path)
        if not REPLAY.get():
            require(content is not None, "retention_copy_missing", token=token)
            require(byte_digest(content) == kept["digest"], "retention_copy_corrupt")
            fence = self.last_epoch
        else:
            fence = integer(data["fence_epoch"], 0)
        seq = event_seq
        new_adjustment = f"{token}-restore"
        if not REPLAY.get():
            self.disk.install_generation(seq, path, content)
            self.disk.activate(path, seq)
        self.db.execute("""
            INSERT INTO node_adjustments(adjustment,volume,path,digest,staged_seq,apply_seq,
                                         fence_epoch,state)
            VALUES (?,?,?,?,?,?,?,'applied')
        """, (new_adjustment, volume, path, kept["digest"], seq, seq, fence))
        self.db.execute("UPDATE node_retention SET state='restored' WHERE token=?", (token,))
        self.spend(data["grant"], new_adjustment)
        return {"adjustment": new_adjustment, "token": token, "seq": seq,
                "decision": "restored", "fence_epoch": fence}

    def register_review(self, data, central, event_seq):
        exact(data, ("review", "volume", "path", "adjustment", "policy", "grant"))
        review, volume = name(data["review"]), name(data["volume"])
        path, adjustment = asset_path(data["path"]), name(data["adjustment"])
        require(data["policy"] in ("identity", "expectation"), "invalid_choice",
                value=data["policy"], allowed=["identity", "expectation"])
        self.require_enrolled(volume, path)
        self.permit(data["grant"], volume, ("node-write",))
        row = one(self.db, "SELECT * FROM node_adjustments WHERE adjustment=?", (adjustment,),
                  "adjustment_unknown", adjustment=adjustment)
        require(row["path"] == path and row["volume"] == volume, "adjustment_path_mismatch")
        absent(self.db, "SELECT 1 FROM node_reviews WHERE review=?", (review,), "review_exists")
        if not REPLAY.get():
            central_row = one(central, "SELECT * FROM local_reviews WHERE review=?", (review,),
                              "review_unknown", review=review)
            require(central_row["adjustment"] == adjustment
                    and central_row["digest"] == row["digest"]
                    and central_row["path"] == path and central_row["volume"] == volume
                    and central_row["policy"] == data["policy"], "review_evidence_mismatch")
        self.db.execute("INSERT INTO node_reviews VALUES (?,?,?,?,?, 'registered')",
                        (review, volume, path, adjustment, data["policy"]))
        self.spend(data["grant"], review)
        return {"review": review, "adjustment": adjustment, "policy": data["policy"],
                "decision": "registered"}

    def observe(self, data, central, event_seq):
        from .readers import node_read_bundle
        return node_read_bundle(self, data, central, event_seq)

    def deliver_receipt(self, data, central, event_seq):
        """Formal receipt delivery; redelivery returns the same real receipt."""
        exact(data, ("review",), ("epoch", "candidate", "digest"))
        review = name(data["review"])
        existing = self.db.execute(
            "SELECT * FROM node_receipts WHERE review=?", (review,)).fetchone()
        if existing is not None:
            return {"review": review, "epoch": existing["epoch"],
                    "candidate": existing["candidate"], "digest": existing["digest"],
                    "decision": existing["decision"], "redelivered": True}
        local_review = one(self.db, "SELECT * FROM node_reviews WHERE review=?", (review,),
                           "review_unknown", review=review)
        if REPLAY.get():
            # Audit replay has no central connection; the original receipt
            # fields travel in the journaled payload.
            epoch, candidate, digest = integer(data["epoch"], 1), name(data["candidate"]), \
                data["digest"]
            require(isinstance(digest, str) and len(digest) == 64, "invalid_digest")
        else:
            receipt = one(central, "SELECT * FROM review_receipts WHERE review=? ORDER BY epoch DESC",
                          (review,), "receipt_unknown", review=review)
            # Only an actually activated formal release can settle anything.
            one(central, """
                SELECT e.epoch FROM volume_epochs e JOIN review_receipts r USING(volume,epoch)
                WHERE r.review=? AND e.state IN ('active','superseded','retired')
            """, (review,), "receipt_not_activated", review=review)
            epoch, candidate, digest = receipt["epoch"], receipt["candidate"], receipt["digest"]
        from .publication import settlement_decision
        decision, basis = settlement_decision(self.db, review, epoch)
        self.db.execute("INSERT INTO node_receipts VALUES (?,?,?,?,?,?,?)",
                        (review, local_review["volume"], epoch, candidate, digest,
                         event_seq, decision))
        if decision in ("settled", "retained"):
            self.db.execute("UPDATE node_reviews SET state=? WHERE review=?", (decision, review))
            if decision == "settled":
                self.db.execute(
                    "UPDATE node_adjustments SET state='settled' WHERE adjustment=?",
                    (local_review["adjustment"],))
                # A formally absorbed adjustment's retained copy can never be
                # restored as a temporary override.
                self.db.execute(
                    "UPDATE node_retention SET state='consumed' WHERE adjustment=?",
                    (local_review["adjustment"],))
        else:
            self.db.execute("UPDATE node_reviews SET state='deferred' WHERE review=?", (review,))
        if not REPLAY.get() and decision in ("settled", "retained"):
            self._report_to_central(central, review, epoch, decision, basis)
        return {"review": review, "epoch": epoch, "candidate": candidate, "digest": digest,
                "decision": decision, "basis": basis, "redelivered": False}

    def _report_to_central(self, central, review, epoch, decision, basis):
        from .routes import ACTIONS
        from .store import run as central_run
        local_review = self.db.execute(
            "SELECT * FROM node_reviews WHERE review=?", (review,)).fetchone()
        grant = f"settle-{review}"
        central_run(central, ACTIONS, "authorize", f"grant-settle-{review}", {
            "grant": grant, "volume": local_review["volume"], "kind": "local-review",
            "issuer": "node-oncall"})
        central_run(central, ACTIONS, "report-settlement", f"settle-{review}", {
            "review": review, "epoch": epoch, "decision": decision,
            "adjustment": local_review["adjustment"], "basis": "durable-evidence",
            "grant": grant})

    def settle_pending(self, data, central, event_seq):
        """Re-evaluate deferred reviews once more durable evidence exists."""
        exact(data, ("review",))
        review = name(data["review"])
        local_review = one(self.db, "SELECT * FROM node_reviews WHERE review=?", (review,),
                           "review_unknown", review=review)
        receipt = one(self.db, "SELECT * FROM node_receipts WHERE review=?", (review,),
                      "receipt_unknown", review=review)
        from .publication import settlement_decision
        decision, basis = settlement_decision(self.db, review, receipt["epoch"])
        if decision == "deferred":
            return {"review": review, "decision": "deferred", "basis": basis}
        self.db.execute("UPDATE node_receipts SET decision=? WHERE review=?", (decision, review))
        self.db.execute("UPDATE node_reviews SET state=? WHERE review=?", (decision, review))
        if decision == "settled":
            self.db.execute(
                "UPDATE node_adjustments SET state='settled' WHERE adjustment=?",
                (local_review["adjustment"],))
            self.db.execute(
                "UPDATE node_retention SET state='consumed' WHERE adjustment=?",
                (local_review["adjustment"],))
        if not REPLAY.get():
            self._report_to_central(central, review, receipt["epoch"], decision, basis)
        return {"review": review, "epoch": receipt["epoch"], "decision": decision, "basis": basis}

    def recover(self, data, central, event_seq):
        exact(data, (), ("_replay_adoptions",))
        if REPLAY.get():
            # Replay has no staging directory; the genuinely discovered
            # orphans were frozen into the journaled payload by the live run.
            orphans = data["_replay_adoptions"]
        else:
            journalized = {row[0] for row in self.db.execute(
                "SELECT apply_seq FROM node_adjustments WHERE apply_seq IS NOT NULL")}
            orphan_seqs = self.disk.scan_orphans(journalized)
            orphans = []
            for seq in orphan_seqs:
                base = self.disk.generations / str(seq)
                files = [child for child in base.rglob("*") if child.is_file()]
                require(len(files) == 1, "orphan_generation_ambiguous", seq=seq)
                path = files[0].relative_to(base).as_posix()
                content = files[0].read_bytes()
                orphans.append({"seq": seq, "path": path, "digest": byte_digest(content),
                                "volume": self._orphan_volume(path)})
        adopted = []
        relinked = []
        for entry in orphans:
            seq, path = entry["seq"], entry["path"]
            # The replacement genuinely happened; only the completion record
            # was lost. Adopt it without inventing its timing fence.
            adjustment = f"recovered-{seq}"
            self.db.execute("""
                INSERT INTO node_adjustments(adjustment,volume,path,digest,staged_seq,apply_seq,
                                             fence_epoch,state)
                VALUES (?,?,?,?,?,?,0,'applied')
            """, (adjustment, entry["volume"], path, entry["digest"], seq, seq))
            # Reviews whose adjustment vanished with the lost completion now
            # point at the adopted supply carrying the same registered path.
            for link in self.db.execute("""
                SELECT review FROM node_reviews WHERE path=? AND state='registered'
            """, (path,)):
                self.db.execute(
                    "UPDATE node_reviews SET adjustment=? WHERE review=?",
                    (adjustment, link["review"]))
                relinked.append(link["review"])
            adopted.append(adjustment)
        return {"decision": "recovered", "adopted": sorted(adopted),
                "relinked_reviews": sorted(set(relinked)), "adoptions": orphans}

    def _orphan_volume(self, path):
        row = self.db.execute(
            "SELECT volume FROM node_enrollments WHERE path=? ORDER BY volume LIMIT 1", (path,)
        ).fetchone()
        require(row is not None, "orphan_generation_unknown_path", path=path)
        return row["volume"]


def open_node(path, root):
    db = connect(path)
    initialize_node(db)
    return NodeStore(db, root)


def node_run(store, central, action, request, payload):
    """Journal one node command, assigning its durable event sequence."""
    name(request)
    encoded = canonical(payload)
    with transaction(store.db, write=True):
        previous = store.db.execute(
            "SELECT action,payload,outcome FROM command_journal WHERE request=?", (request,)
        ).fetchone()
        if previous is not None:
            if (previous["action"], previous["payload"]) != (action, encoded):
                return {"status": "rejected", "code": "request_conflict"}
            import json
            return json.loads(previous["outcome"])
        store.db.execute("SAVEPOINT business")
        event_seq = store.db.execute("SELECT count(*) AS n FROM command_journal").fetchone()["n"] + 1
        try:
            handler = NODE_ACTIONS.get(action)
            if handler is None:
                raise Rejected("unknown_action", action=action)
            outcome = {"status": "accepted", **handler(store, payload, central, event_seq)}
        except Rejected as error:
            store.db.execute("ROLLBACK TO business")
            outcome = error.result
        store.db.execute("RELEASE business")
        # Enrich receipt/read/apply payloads with the central facts they
        # observed so an audit replay is self-contained without a central
        # connection.
        journal_payload = dict(payload)
        # Replay-only carriers: a live run re-derives and freezes the same
        # facts; a replay reuses the exact frozen values from the journal.
        replay_evidence = journal_payload.pop("_replay_evidence", None)
        replay_adoptions = journal_payload.pop("_replay_adoptions", None)
        if action == "node-deliver-receipt" and outcome.get("status") != "rejected" \
                and "epoch" in outcome and "epoch" not in payload:
            journal_payload = {**journal_payload, "epoch": outcome["epoch"],
                               "candidate": outcome["candidate"], "digest": outcome["digest"]}
        elif action == "node-read-bundle" and outcome.get("status") != "rejected" \
                and "active_epoch" not in payload:
            journal_payload = {**journal_payload, "active_epoch": outcome["active_epoch"]}
        elif action == "node-read-bundle" and replay_evidence is not None:
            # Keep the live journal's payload shape (no evidence carrier); the
            # original real evidence lives only in the recorded outcome.
            pass
        elif action == "node-apply" and outcome.get("status") == "accepted" \
                and "fence_epoch" not in payload:
            journal_payload = {**journal_payload, "fence_epoch": outcome["fence_epoch"]}
        elif action == "node-restore" and outcome.get("status") == "accepted" \
                and "fence_epoch" not in payload:
            journal_payload = {**journal_payload, "fence_epoch": outcome["fence_epoch"]}
        elif action == "node-recover" and outcome.get("status") == "accepted":
            # Live runs freeze the disk-discovered orphans; replay reuses the
            # exact frozen list so the persisted payload is identical.
            if replay_adoptions is not None:
                journal_payload = {**journal_payload,
                                   "_replay_adoptions": replay_adoptions}
            else:
                journal_payload = {**journal_payload,
                                   "_replay_adoptions": outcome["adoptions"]}
        store.db.execute(
            "INSERT INTO command_journal(request,action,payload,outcome) VALUES (?,?,?,?)",
            (request, action, canonical(journal_payload), canonical(outcome)))
        return outcome


NODE_ACTIONS = {
    "node-authorize": NodeStore.grant,
    "node-enroll": NodeStore.enroll,
    "node-accept": NodeStore.accept,
    "node-apply": NodeStore.apply,
    "node-remove": NodeStore.remove,
    "node-retain": NodeStore.retain,
    "node-restore": NodeStore.restore,
    "node-register-review": NodeStore.register_review,
    "node-read-bundle": NodeStore.observe,
    "node-deliver-receipt": NodeStore.deliver_receipt,
    "node-settle-pending": NodeStore.settle_pending,
    "node-recover": NodeStore.recover,
}


@contextmanager
def node_replay():
    token = REPLAY.set(True)
    try:
        yield
    finally:
        REPLAY.reset(token)


def node_audit(source):
    """Replay the node journal into a fresh in-memory node ledger.

    The replay runs under the REPLAY context so handlers never touch the real
    staging directory or the central database. Each original request is fed
    through the same journaled ``node_run`` path, then outcomes and every
    node-owned projection are compared. Both stores keep independent journals.
    """
    import json
    import sqlite3
    from contextlib import closing

    from .audit import rows, schema
    from .checks import Rejected
    from .store import canonical, connect as connect_memory, transaction

    node_tables = {
        "command_journal", "node_grants", "node_enrollments", "node_adjustments",
        "node_reviews", "node_receipts", "node_retention", "node_observations",
    }
    differences = []
    count = 0
    with closing(connect_memory(":memory:")) as rebuilt, transaction(source):
        initialize_node(rebuilt)
        replay_store = NodeStore.__new__(NodeStore)
        replay_store.db = rebuilt
        replay_store.disk = None
        replay_store.last_epoch = 0
        if schema(source) != schema(rebuilt):
            differences.append({"kind": "schema_mismatch"})
        token = REPLAY.set(True)
        try:
            for count, record in enumerate(source.execute("""
                SELECT seq,request,action,payload,outcome FROM command_journal ORDER BY seq
            """), 1):
                if record["seq"] != count:
                    differences.append({"kind": "sequence_mismatch", "position": count,
                                        "seq": record["seq"]})
                try:
                    payload = json.loads(record["payload"])
                    # Real file evidence cannot be re-derived without the
                    # staging directory; carry the journaled evidence into the
                    # replay so the read reproduces its original real result.
                    # node-recover's disk-discovered orphans are already frozen
                    # in its journaled payload as _replay_adoptions.
                    if record["action"] == "node-read-bundle":
                        payload["_replay_evidence"] = json.loads(record["outcome"])["evidence"]
                    outcome = canonical(node_run(replay_store, None, record["action"],
                                                 record["request"], payload))
                    if outcome != record["outcome"]:
                        differences.append({"kind": "outcome_mismatch", "seq": record["seq"]})
                except (ValueError, Rejected, sqlite3.Error, OSError) as error:
                    differences.append({"kind": "replay_error", "seq": record["seq"],
                                        "error": type(error).__name__})
        finally:
            REPLAY.reset(token)
        for table in sorted(node_tables):
            if rows(source, table) != rows(rebuilt, table):
                differences.append({"kind": "projection_mismatch", "table": table})
    return {"verified": not differences, "commands": count, "differences": differences}
