"""Compare-and-swap publication, compensating rollback and epoch retirement."""

from .assembly import candidate_row, manifest, volume_row
from .authority import consume, permission
from .checks import absent, exact, integer, name, one, require
from .paths import asset_path, byte_digest
from .sources import source_head


def epoch_row(db, volume, epoch):
    return one(db, "SELECT * FROM volume_epochs WHERE volume=? AND epoch=?", (volume, epoch),
               "epoch_unknown", volume=volume, epoch=epoch)


def epoch_manifest(db, volume, epoch):
    record = epoch_row(db, volume, epoch)
    require(record["state"] != "retired", "epoch_retired", epoch=epoch)
    return manifest(db, record["candidate"])


def switch(db, volume, base, candidate, action, origin, grant):
    epoch = base + 1
    if base:
        db.execute("UPDATE volume_epochs SET state='superseded' WHERE volume=? AND epoch=?", (volume, base))
    db.execute("INSERT INTO volume_epochs VALUES (?,?,?,?,?,?,'active',?)",
               (volume, epoch, base, candidate, action, origin, grant))
    db.execute("UPDATE volumes SET active=? WHERE volume=?", (epoch, volume))
    consume(db, grant, f"{volume}/{epoch}")
    digest = candidate_row(db, candidate, volume)["digest"]
    return {"decision": action, "volume": volume, "epoch": epoch, "previous": base,
            "candidate": candidate, "digest": digest, "rollback_origin": origin}


def base_fields(db, data, object_field):
    exact(data, ("volume", "base", object_field, "grant"))
    volume, base = name(data["volume"]), integer(data["base"])
    active = volume_row(db, volume)["active"]
    require(active == base, "publication_base_changed", active=active, base=base)
    return volume, base


def publish(db, data):
    volume, base = base_fields(db, data, "candidate")
    permission(db, data["grant"], volume, ("publish",))
    candidate = name(data["candidate"])
    row = candidate_row(db, candidate, volume)
    require(row["disposition"] == "staged", "candidate_already_activated", candidate=candidate)
    require(row["base"] == base, "candidate_base_changed", staged_base=row["base"], active=base)
    inputs = db.execute("SELECT * FROM candidate_inputs WHERE candidate=? ORDER BY source", (candidate,))
    for entry in inputs:
        highwater = source_head(db, entry["source"])["highwater"]
        require(entry["observed_revision"] == highwater, "candidate_source_changed", source=entry["source"],
                staged=entry["observed_revision"], current=highwater)
    db.execute("UPDATE candidates SET disposition='activated' WHERE candidate=?", (candidate,))
    result = switch(db, volume, base, candidate, "publish", None, data["grant"])
    result["reviews"] = record_receipts(db, volume, result["epoch"], candidate)
    return result


def rollback(db, data):
    volume, base = base_fields(db, data, "target")
    permission(db, data["grant"], volume, ("rollback",))
    target = integer(data["target"], 1)
    row = epoch_row(db, volume, target)
    require(row["state"] == "superseded", "rollback_target_unavailable", epoch=target, state=row["state"])
    return switch(db, volume, base, row["candidate"], "rollback", target, data["grant"])


def retire(db, data):
    exact(data, ("volume", "epoch"))
    volume, epoch = name(data["volume"]), integer(data["epoch"], 1)
    row = epoch_row(db, volume, epoch)
    require(row["state"] == "superseded", "epoch_not_superseded", state=row["state"])
    pinned = [r[0] for r in db.execute("""
        SELECT session FROM reader_sessions WHERE volume=? AND anchor=? AND mode='pinned' AND state='open'
        ORDER BY session
    """, (volume, epoch))]
    handles = [r[0] for r in db.execute("""
        SELECT h.handle FROM open_handles h JOIN reader_sessions r USING(session)
        WHERE r.volume=? AND h.opened_epoch=? AND h.state='open' ORDER BY h.handle
    """, (volume, epoch))]
    require(not (pinned or handles), "epoch_in_use", sessions=pinned, handles=handles)
    trials = [r[0] for r in db.execute("""
        SELECT trial FROM visibility_trials WHERE volume=? AND target=? AND status='collecting'
        ORDER BY trial
    """, (volume, epoch))]
    require(not trials, "visibility_trial_in_use", trials=trials)
    db.execute("UPDATE volume_epochs SET state='retired' WHERE volume=? AND epoch=?", (volume, epoch))
    return {"decision": "retired", "volume": volume, "epoch": epoch}


def reconcile(db, data):
    """Resolve the same pending release via a scoped forward or incident grant."""
    exact(data, ("volume", "base", "candidate", "target", "grant"))
    volume = name(data["volume"])
    route = permission(db, data["grant"], volume, ("publish", "rollback"))
    common = {key: data[key] for key in ("volume", "base", "grant")}
    if route == "publish":
        return publish(db, {**common, "candidate": data["candidate"]})
    return rollback(db, {**common, "target": data["target"]})


# ---------------------------------------------------------------------------
# Node-local temporary adjustments absorbed into a formal release
# ---------------------------------------------------------------------------


def review_row(db, review):
    return one(db, "SELECT * FROM local_reviews WHERE review=?", (review,),
               "review_unknown", review=review)


def register_review(db, data):
    """The on-call reader registers the exact temporary adjustment to absorb."""
    exact(data, ("review", "volume", "session", "path", "digest", "adjustment", "policy", "grant"))
    review, volume = name(data["review"]), name(data["volume"])
    session, path = name(data["session"]), asset_path(data["path"])
    adjustment = name(data["adjustment"])
    digest = data["digest"]
    require(data["policy"] in ("identity", "expectation"), "invalid_choice",
            value=data["policy"], allowed=["identity", "expectation"])
    permission(db, data["grant"], volume, ("local-review",))
    reader = one(db, "SELECT * FROM reader_sessions WHERE session=?", (session,), "reader_unknown")
    require(reader["volume"] == volume and reader["mode"] == "follow"
            and reader["state"] == "open", "invalid_follow_reader", session=session)
    require(isinstance(digest, str) and len(digest) == 64
            and all(ch in "0123456789abcdef" for ch in digest),
            "invalid_digest", digest=digest)
    absent(db, "SELECT 1 FROM local_reviews WHERE review=?", (review,), "review_exists")
    db.execute("INSERT INTO local_reviews VALUES (?,?,?,?,?,?,?, 'registered')",
               (review, volume, session, path, digest, adjustment, data["policy"]))
    consume(db, data["grant"], review)
    return {"review": review, "volume": volume, "path": path, "adjustment": adjustment,
            "digest": digest, "policy": data["policy"], "decision": "registered"}


def link_review(db, candidate, review):
    row = review_row(db, review)
    candidate = candidate_row(db, candidate, row["volume"])
    absent(db, "SELECT 1 FROM candidate_reviews WHERE candidate=?", (candidate["candidate"],),
           "candidate_review_exists")
    # The formal source must carry the exact registered bytes at the path.
    file_row = db.execute(
        "SELECT content FROM candidate_files WHERE candidate=? AND path=?",
        (candidate["candidate"], row["path"])).fetchone()
    require(file_row is not None, "review_path_absent_from_candidate", path=row["path"])
    require(byte_digest(file_row["content"].encode("utf-8")) == row["digest"],
            "review_bytes_mismatch", review=review)
    db.execute("INSERT INTO candidate_reviews VALUES (?,?)", (candidate["candidate"], review))
    return row


def record_receipts(db, volume, epoch, candidate):
    """Durable formal receipts survive even if node notification is delayed."""
    receipts = []
    for link in db.execute("SELECT * FROM candidate_reviews WHERE candidate=?", (candidate,)):
        review = review_row(db, link["review"])
        require(review["volume"] == volume, "review_volume_mismatch", review=link["review"])
        existing = db.execute(
            "SELECT 1 FROM review_receipts WHERE review=? AND epoch=?", (link["review"], epoch)
        ).fetchone()
        if existing is None:
            row = candidate_row(db, candidate, volume)
            db.execute("INSERT INTO review_receipts VALUES (?,?,?,?,?)",
                       (link["review"], volume, epoch, candidate, row["digest"]))
        receipts.append(link["review"])
    return receipts


def report_settlement(db, data):
    """The node hands back the actual outcome once durable evidence decides."""
    exact(data, ("review", "epoch", "decision", "adjustment", "basis", "grant"))
    review = name(data["review"])
    epoch = integer(data["epoch"], 1)
    require(data["decision"] in ("settled", "retained"), "invalid_choice",
            value=data["decision"], allowed=["settled", "retained"])
    adjustment = name(data["adjustment"])
    require(isinstance(data["basis"], str) and 1 <= len(data["basis"]) <= 128, "invalid_basis")
    basis = data["basis"]
    row = review_row(db, review)
    permission(db, data["grant"], row["volume"], ("local-review",))
    receipt = one(db, "SELECT * FROM review_receipts WHERE review=? AND epoch=?",
                  (review, epoch), "receipt_unknown", review=review, epoch=epoch)
    absent(db, "SELECT 1 FROM local_settlements WHERE review=?", (review,), "settlement_exists")
    require(adjustment == row["adjustment"], "settlement_adjustment_mismatch")
    db.execute("INSERT INTO local_settlements VALUES (?,?,?,?,?,?)",
               (review, row["volume"], epoch, data["decision"], adjustment, basis))
    db.execute("UPDATE local_reviews SET state=? WHERE review=?", (data["decision"], review))
    consume(db, data["grant"], f"settlement/{review}")
    return {"review": review, "epoch": epoch, "decision": data["decision"],
            "receipt_digest": receipt["digest"], "basis": basis}


def local_standing(node_db, review, epoch):
    """Decide whether the reviewed local supply held before the activation.

    The decision uses only durable, causally ordered evidence, never clocks:
      * node event sequence numbers order local writes against local reads;
      * read-bundle observations record the central epoch each read actually
        saw, so they bracket the real activation causally;
      * a delivered receipt is itself evidence the activation already happened
        before any later node event.

    Returns one of:
      "before"  - proven the supply was actually live before the activation;
      "after"   - proven the establishing write happened after the activation;
      "unknown" - durable evidence does not determine the ordering, so the
                  node must keep supplying locally and defer settlement.
    """
    review = node_db.execute("SELECT * FROM node_reviews WHERE review=?", (review,)).fetchone()
    if review is None:
        return "unknown", None
    adjustment = review["adjustment"]
    adjustment_row = node_db.execute(
        "SELECT * FROM node_adjustments WHERE adjustment=?", (adjustment,)).fetchone()
    if adjustment_row is None or adjustment_row["apply_seq"] is None:
        return "unknown", None
    apply_seq = adjustment_row["apply_seq"]

    # A write whose own fence already observed the activated epoch can only
    # have been established after that activation.
    if adjustment_row["fence_epoch"] >= epoch:
        return "after", {"fence_epoch": adjustment_row["fence_epoch"]}

    # Any node event after receipt delivery is causally after the activation.
    receipt = node_db.execute(
        "SELECT * FROM node_receipts WHERE review=? AND epoch=?", (review["review"], epoch)
    ).fetchone()
    if receipt is not None and apply_seq > receipt["delivery_seq"]:
        return "after", {"apply_after_receipt": receipt["delivery_seq"]}

    # An enrolled read that saw an older central epoch while this exact
    # adjustment was already live causally precedes the activation.
    pre_read = node_db.execute("""
        SELECT max(event_seq) AS seq FROM node_observations
        WHERE path=? AND live_seq=? AND active_epoch < ?
    """, (review["path"], apply_seq, epoch)).fetchone()
    if pre_read["seq"] is not None and pre_read["seq"] > apply_seq:
        return "before", {"observation": pre_read["seq"]}

    # The observed ordering genuinely cannot be decided from durable evidence.
    return "unknown", None


def last_pre_activation_supply(node_db, path, epoch):
    """The most recent durable read while the central epoch was still older.

    That read's live generation is the strongest provable statement about what
    the path actually supplied immediately before the activation, without
    trusting clocks or the node's current bytes.
    """
    observation = node_db.execute("""
        SELECT live_seq, digest FROM node_observations
        WHERE path=? AND active_epoch < ?
        ORDER BY event_seq DESC LIMIT 1
    """, (path, epoch)).fetchone()
    if observation is None or observation["live_seq"] == 0:
        return None
    adjustment = node_db.execute(
        "SELECT * FROM node_adjustments WHERE apply_seq=?", (observation["live_seq"],)
    ).fetchone()
    if adjustment is None:
        return None
    return {"live_seq": observation["live_seq"], "digest": adjustment["digest"],
            "adjustment": adjustment["adjustment"]}


def settlement_decision(node_db, review, epoch):
    """Apply the review's contract once the formal activation is real.

    ``identity`` settles only the concrete reviewed adjustment. ``expectation``
    settles when the registered path was actually supplied with equal bytes at
    activation time. Neither contract treats a later local write as a new
    central version. When durable evidence cannot place the node supply
    relative to the activation, the decision defers and the node keeps serving.
    """
    review_row = node_db.execute("SELECT * FROM node_reviews WHERE review=?", (review,)).fetchone()
    if review_row is None:
        return "deferred", "review_unknown"
    if review_row["state"] in ("settled", "retained"):
        return review_row["state"], "already-decided"
    path, adjustment = review_row["path"], review_row["adjustment"]
    apply_row = node_db.execute(
        "SELECT * FROM node_adjustments WHERE adjustment=?", (adjustment,)).fetchone()
    standing, _ = local_standing(node_db, review, epoch)
    if standing == "unknown":
        return "deferred", "ordering_undetermined"

    supply = last_pre_activation_supply(node_db, path, epoch)
    if supply is None:
        # No durable read brackets the activation; the current bytes alone can
        # never justify a settlement.
        return "deferred", "no_pre_activation_observation"

    if review_row["policy"] == "identity":
        if standing == "after":
            return "retained", "established-after-activation"
        if supply["adjustment"] == adjustment:
            return "settled", "identity-supplied-before-activation"
        return "retained", "different-adjustment-live-before-activation"

    # Expectation contract: equal bytes actually live at activation time, no
    # matter which concrete local adjustment supplied them.
    if supply["digest"] == apply_row["digest"]:
        return "settled", "expectation-met-before-activation"
    if standing == "after":
        return "retained", "value-supplied-after-activation"
    return "retained", "different-value-live-before-activation"
