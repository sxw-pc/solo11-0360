"""Compare-and-swap publication, compensating rollback and epoch retirement."""

from .assembly import candidate_row, manifest, volume_row
from .authority import consume, permission
from .checks import exact, integer, name, one, require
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
    return switch(db, volume, base, candidate, "publish", None, data["grant"])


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
