"""Compare-and-swap publication, compensating rollback and epoch retirement.

When a volume has a registered real mount root, publication and rollback no
longer only move the ledger's active epoch: they first prepare the complete
candidate tree under the persistent root, then make the atomic pointer
replacement the supply promise, and only commit the ledger activation and the
receipt once the replacement has succeeded. A failed replacement leaves the
old pointer serving the old epoch and writes nothing, so a reader can never
observe an arbitrary mix of two generations.
"""

from .assembly import candidate_row, manifest, volume_row
from .authority import consume, permission
from .checks import absent, exact, integer, name, one, require
from .filesystem import MOUNTS
from .paths import fingerprint
from .sources import source_head
from .store import TRANSIENT_RECOVERY


def epoch_row(db, volume, epoch):
    return one(db, "SELECT * FROM volume_epochs WHERE volume=? AND epoch=?", (volume, epoch),
               "epoch_unknown", volume=volume, epoch=epoch)


def epoch_manifest(db, volume, epoch):
    record = epoch_row(db, volume, epoch)
    require(record["state"] != "retired", "epoch_retired", epoch=epoch)
    return manifest(db, record["candidate"])


def mount_row(db, volume):
    return db.execute("SELECT * FROM volume_mounts WHERE volume=?", (volume,)).fetchone()


def mounted_owner(db, volume):
    row = mount_row(db, volume)
    return None if row is None else MOUNTS.owner(row["root"])


def candidate_digest(files):
    return fingerprint(sorted((path, bytes_text.decode("utf-8")) for path, bytes_text in files.items()))


def register_mount(db, data):
    exact(data, ("volume", "root"))
    volume = name(data["volume"])
    volume_row(db, volume)
    root = data["root"]
    require(isinstance(root, str) and root.strip(), "invalid_mount_root")
    absent(db, "SELECT 1 FROM volume_mounts WHERE volume=?", (volume,), "mount_exists")
    absent(db, "SELECT 1 FROM volume_mounts WHERE root=?", (root,), "mount_root_in_use")
    # The operator-managed root is created once and reused by every later command.
    MOUNTS.owner(root)
    db.execute("INSERT INTO volume_mounts VALUES (?,?)", (volume, root))
    return {"volume": volume, "root": root, "decision": "mount-registered"}


def switch(db, volume, base, candidate, action, origin, grant, mount, files, digest):
    epoch = base + 1
    if mount is not None:
        # Full candidate tree must be on disk and complete before the pointer moves.
        mount.prepare(epoch, files, digest)
        # This replacement is the supply commitment: raising here commits nothing.
        mount.activate(epoch, MOUNTS)
    if base:
        db.execute("UPDATE volume_epochs SET state='superseded' WHERE volume=? AND epoch=?", (volume, base))
    db.execute("INSERT INTO volume_epochs VALUES (?,?,?,?,?,?,'active',?)",
               (volume, epoch, base, candidate, action, origin, grant))
    db.execute("UPDATE volumes SET active=? WHERE volume=?", (epoch, volume))
    consume(db, grant, f"{volume}/{epoch}")
    db.execute("INSERT INTO mount_supplies VALUES (?,?,?,?,?,1,1)",
               (volume, epoch, candidate, digest, action))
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
    mount = mounted_owner(db, volume)

    # Recovery window: the pointer already durably serves this candidate but the
    # original process died before journaling its receipt. Redelivery finishes the
    # same supply instead of treating it as an old candidate. A newer source cut
    # does not invalidate a supply that already happened.
    if mount is not None:
        epoch = base + 1
        target = mount.epochs / str(epoch)
        if mount.pointer_epoch() == epoch and target.exists() and mount.digest_of(epoch) == row["digest"]:
            require(row["disposition"] == "staged", "candidate_already_activated", candidate=candidate)
            require(row["base"] == base, "candidate_base_changed", staged_base=row["base"], active=base)
            files = manifest(db, candidate)
            db.execute("UPDATE candidates SET disposition='activated' WHERE candidate=?", (candidate,))
            receipt = switch(db, volume, base, candidate, "publish", None, data["grant"],
                             None, files, row["digest"])
            # Recovery is a process-local observation, never part of the journaled receipt.
            receipt["mount"] = {"root": str(mount.root), "pointer_epoch": epoch}
            TRANSIENT_RECOVERY.set(True)
            return receipt

    require(row["disposition"] == "staged", "candidate_already_activated", candidate=candidate)
    require(row["base"] == base, "candidate_base_changed", staged_base=row["base"], active=base)
    inputs = db.execute("SELECT * FROM candidate_inputs WHERE candidate=? ORDER BY source", (candidate,))
    for entry in inputs:
        highwater = source_head(db, entry["source"])["highwater"]
        require(entry["observed_revision"] == highwater, "candidate_source_changed", source=entry["source"],
                staged=entry["observed_revision"], current=highwater)
    files = manifest(db, candidate)
    digest = candidate_digest(files)
    db.execute("UPDATE candidates SET disposition='activated' WHERE candidate=?", (candidate,))
    receipt = switch(db, volume, base, candidate, "publish", None, data["grant"], mount, files, digest)
    if mount is not None:
        receipt["mount"] = {"root": str(mount.root), "pointer_epoch": receipt["epoch"]}
    return receipt


def rollback(db, data):
    volume, base = base_fields(db, data, "target")
    permission(db, data["grant"], volume, ("rollback",))
    target = integer(data["target"], 1)
    row = epoch_row(db, volume, target)
    require(row["state"] == "superseded", "rollback_target_unavailable", epoch=target, state=row["state"])
    mount = mounted_owner(db, volume)
    files = manifest(db, row["candidate"])
    digest = candidate_digest(files)
    receipt = switch(db, volume, base, row["candidate"], "rollback", target, data["grant"],
                     mount, files, digest)
    if mount is not None:
        receipt["mount"] = {"root": str(mount.root), "pointer_epoch": receipt["epoch"]}
    return receipt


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
