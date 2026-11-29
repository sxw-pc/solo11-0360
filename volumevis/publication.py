"""Compare-and-swap publication, compensating rollback and epoch retirement."""

from .assembly import candidate_row, manifest, volume_row
from .authority import consume, permission
from .checks import exact, integer, name, one, require
from .localstore import (
    LocalBudget,
    budget as check_budget,
    retire_originals,
    root_name,
)
from .sources import source_head


def crash_hook_enabled():
    import os
    return os.environ.get("VOLUMEVIS_CRASH_HOOK") == "retire-first-migration"


def epoch_row(db, volume, epoch):
    return one(db, "SELECT * FROM volume_epochs WHERE volume=? AND epoch=?", (volume, epoch),
               "epoch_unknown", volume=volume, epoch=epoch)


def epoch_manifest(db, volume, epoch):
    record = epoch_row(db, volume, epoch)
    require(record["state"] != "retired", "epoch_retired", epoch=epoch)
    return manifest(db, record["candidate"])


def epoch_payload(db, volume, epoch):
    """Manifest bytes for an epoch even after it retired.

    The ordinary read path refuses a retired epoch through
    :func:`epoch_manifest`.  A budgeted local reader, by contrast, serves bytes
    from physical evidence it retained or had independently handed over, and
    only consults the ledger to learn which bytes a claim promised.
    """
    record = epoch_row(db, volume, epoch)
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
    return switch(db, volume, base, candidate, "publish", None, data["grant"])


def rollback(db, data):
    volume, base = base_fields(db, data, "target")
    permission(db, data["grant"], volume, ("rollback",))
    target = integer(data["target"], 1)
    row = epoch_row(db, volume, target)
    require(row["state"] == "superseded", "rollback_target_unavailable", epoch=target, state=row["state"])
    return switch(db, volume, base, row["candidate"], "rollback", target, data["grant"])


def _retire_blockers(db, volume, epoch):
    pinned = [r[0] for r in db.execute("""
        SELECT session FROM reader_sessions WHERE volume=? AND anchor=? AND mode='pinned' AND state='open'
        ORDER BY session
    """, (volume, epoch))]
    handles = [r[0] for r in db.execute("""
        SELECT h.handle FROM open_handles h JOIN reader_sessions r USING(session)
        WHERE r.volume=? AND h.opened_epoch=? AND h.state='open' ORDER BY h.handle
    """, (volume, epoch))]
    trials = [r[0] for r in db.execute("""
        SELECT trial FROM visibility_trials WHERE volume=? AND target=? AND status='collecting'
        ORDER BY trial
    """, (volume, epoch))]
    return pinned, handles, trials


def retire(db, data):
    exact(data, ("volume", "epoch"), optional=("root", "contract", "write_limit"))
    volume, epoch = name(data["volume"]), integer(data["epoch"], 1)
    row = epoch_row(db, volume, epoch)
    require(row["state"] == "superseded", "epoch_not_superseded", state=row["state"])
    pinned, handles, trials = _retire_blockers(db, volume, epoch)
    require(not trials, "visibility_trial_in_use", trials=trials)

    if "root" not in data:
        # Ordinary historical store: readers and held descriptors block reclaim.
        require(not (pinned or handles), "epoch_in_use", sessions=pinned, handles=handles)
        db.execute("UPDATE volume_epochs SET state='retired' WHERE volume=? AND epoch=?", (volume, epoch))
        return {"decision": "retired", "volume": volume, "epoch": epoch}

    # Budgeted retirement: the persistent root's local entities decide the
    # physical fate.  A pinned cohort still anchors the epoch logically.
    require(not pinned, "epoch_in_use", sessions=pinned, handles=[])
    root = root_name(data["root"])
    contract = data.get("contract")
    require(contract in ("retain", "independent"), "invalid_contract", contract=contract)
    write_limit = check_budget(data.get("write_limit"), "write_limit")
    store = LocalBudget.open(db, root, volume)
    require(store.contract == contract, "local_contract_mismatch",
            root=root, expected=store.contract, given=contract)

    originals = [entity for entity in store.live_entities()
                 if entity["kind"] == "original" and entity["origin_epoch"] == epoch]
    if contract == "retain":
        # The contract keeps the original generation's physical reservation,
        # including the held open's bytes.  Retiring while compliant occupancy
        # remains must be refused; originals are never detached or deleted.
        require(not originals, "retirement_retained",
                epoch=epoch, entities=[entity["entity_id"] for entity in originals])
        db.execute("UPDATE volume_epochs SET state='retired' WHERE volume=? AND epoch=?", (volume, epoch))
        return {"decision": "retired", "volume": volume, "epoch": epoch, "contract": contract,
                "payload_written": 0, "resident_bytes": store.resident_bytes(),
                "managed_bytes": store.managed_bytes(), "reserved_bytes": store.reserved_bytes()}

    # Independent contract: deliver standalone evidence for every registered
    # claim (delivered bundles and the held open), then end every original
    # physical entity of the retiring generation.  Only byte ranges already
    # required by delivered results or the held open are handed over; nothing
    # is pre-stored for hypothetical future reads.
    written = retire_originals(store, write_limit, epoch, crash=crash_hook_enabled())
    remaining = [entity["entity_id"] for entity in store.live_entities()
                 if entity["kind"] == "original" and entity["origin_epoch"] == epoch]
    require(not remaining, "retirement_handoff_incomplete", entities=remaining)
    store.assert_claims_served()
    db.execute("UPDATE volume_epochs SET state='retired' WHERE volume=? AND epoch=?", (volume, epoch))
    return {"decision": "retired", "volume": volume, "epoch": epoch, "contract": contract,
            "payload_written": written, "resident_bytes": store.resident_bytes(),
            "managed_bytes": store.managed_bytes(), "reserved_bytes": store.reserved_bytes()}


def reconcile(db, data):
    """Resolve the same pending release via a scoped forward or incident grant."""
    exact(data, ("volume", "base", "candidate", "target", "grant"))
    volume = name(data["volume"])
    route = permission(db, data["grant"], volume, ("publish", "rollback"))
    common = {key: data[key] for key in ("volume", "base", "grant")}
    if route == "publish":
        return publish(db, {**common, "candidate": data["candidate"]})
    return rollback(db, {**common, "target": data["target"]})
