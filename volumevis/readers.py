"""Reader cohorts, durable reclamation evidence and real open observations.

For a volume with a registered mount, open-file, read-open and read-bundle
serve bytes through that one operator-managed root instead of rebuilding a
temporary tree per process. A bundle takes one pointer snapshot and opens
every path under that single immutable epoch directory, so one bundle can
never mix two generations. Descriptors opened before a switch stay open on
the old immutable directory and keep returning their original evidence.
"""

from .assembly import volume_row
from .authority import consume, permission
from .checks import absent, exact, name, one, require, roster
from .filesystem import descriptor_evidence, observe_bundle, observe_handle
from .paths import asset_path
from .publication import epoch_manifest, mounted_owner
from .store import TRANSIENT_EVIDENCE, canonical


def reader_row(db, session):
    reader = one(db, "SELECT * FROM reader_sessions WHERE session=?", (session,),
                 "reader_unknown", session=session)
    require(reader["state"] == "open", "reader_closed", session=session)
    return reader


def active_epoch(db, reader):
    return volume_row(db, reader["volume"])["active"]


def selected_epoch(reader, active):
    return reader["anchor"] if reader["mode"] == "pinned" else active


def begin_reader(db, data):
    exact(data, ("volume", "session", "grant"))
    volume, session = name(data["volume"]), name(data["session"])
    anchor = volume_row(db, volume)["active"]
    require(anchor != 0, "no_active_epoch")
    mode = permission(db, data["grant"], volume, ("follow", "pinned"))
    absent(db, "SELECT 1 FROM reader_sessions WHERE session=?", (session,), "reader_exists")
    db.execute("INSERT INTO reader_sessions VALUES (?,?,?,?,'open',?)",
               (session, volume, anchor, mode, data["grant"]))
    consume(db, data["grant"], session)
    return {"session": session, "anchor": anchor, "mode": mode}


def open_file(db, data):
    exact(data, ("session", "handle", "path"))
    reader = reader_row(db, name(data["session"]))
    path, handle = asset_path(data["path"]), name(data["handle"])
    active = active_epoch(db, reader)
    selected = selected_epoch(reader, active)
    files = epoch_manifest(db, reader["volume"], selected)
    require(path in files, "path_absent", path=path, epoch=selected)
    mount = mounted_owner(db, reader["volume"])
    if mount is not None:
        # Validate the actual open against the registered mount root. A fresh
        # descriptor supplies the evidence bytes; the durable lease is opened separately.
        with mount.open_at(selected, path) as probe:
            evidence = descriptor_evidence(probe)
        mount.open_lease(handle, selected, path)
    else:
        evidence = observe_handle(path, selected, files, selected, files)["opened"]
    absent(db, "SELECT 1 FROM open_handles WHERE handle=?", (handle,), "handle_exists")
    db.execute("INSERT INTO open_handles VALUES (?,?,?,?,'open')",
               (handle, reader["session"], path, selected))
    return {"handle": handle, "epoch": selected, "path": path, "file": evidence}


def handle_row(db, handle):
    row = one(db, "SELECT * FROM open_handles WHERE handle=?", (handle,), "handle_unknown")
    require(row["state"] == "open", "handle_released", handle=handle)
    return row


def record(db, observation, reader, handle, active, selected, kind, evidence, mount=None):
    absent(db, "SELECT 1 FROM reader_observations WHERE observation=?", (observation,), "observation_exists")
    db.execute("INSERT INTO reader_observations VALUES (?,?,?,?,?,?,?)",
               (observation, reader["session"], handle, active, selected, kind, canonical(evidence)))
    result = {"observation": observation, "active_epoch": active, "read_epoch": selected,
              "kind": kind, "evidence": evidence}
    if mount is not None:
        # The root identity is durable and deterministic; the live pointer is a
        # process-time observation returned to the caller but kept out of the journal.
        root, pointer_epoch = mount
        result["mount"] = {"root": root}
        TRANSIENT_EVIDENCE.set({"mount": {"root": root, "pointer_epoch": pointer_epoch}})
    return result


def read_open(db, data):
    exact(data, ("observation", "handle"))
    observation = name(data["observation"])
    opened = handle_row(db, name(data["handle"]))
    reader = reader_row(db, opened["session"])
    volume, old_epoch = reader["volume"], opened["opened_epoch"]
    active = active_epoch(db, reader)
    mount = mounted_owner(db, volume)
    if mount is not None:
        # The durable lease descriptor stays open across commands under the immutable
        # old epoch directory, so a pointer switch cannot change its bytes. Evidence is
        # read through a fresh descriptor each time so repeated reads are not exhausted.
        mount.open_lease(opened["handle"], old_epoch, opened["path"])
        with mount.open_at(old_epoch, opened["path"]) as held:
            before = descriptor_evidence(held)
        try:
            with mount.open_at(active, opened["path"]) as fresh:
                after = descriptor_evidence(fresh)
        except FileNotFoundError:
            after = None
        evidence = {"opened": before, "fresh": after, "fresh_epoch": active}
        mount_block = (str(mount.root), mount.pointer_epoch())
    else:
        old_files = epoch_manifest(db, volume, old_epoch)
        active_files = epoch_manifest(db, volume, active)
        evidence = observe_handle(opened["path"], old_epoch, old_files, active, active_files)
        mount_block = None
    return record(db, observation, reader, opened["handle"], active, old_epoch, "handle",
                  evidence, mount_block)


def read_bundle(db, data):
    exact(data, ("observation", "session", "paths"))
    observation = name(data["observation"])
    reader = reader_row(db, name(data["session"]))
    paths = [asset_path(path) for path in roster(data["paths"], 32)]
    require(len(paths) == len(set(paths)), "duplicate_read_path")
    active = active_epoch(db, reader)
    selected = selected_epoch(reader, active)
    volume = reader["volume"]
    mount = mounted_owner(db, volume)
    if mount is not None:
        # One ledger-selected epoch directory under the single mount root supplies
        # the whole bundle, so one read can never combine two generations. The live
        # pointer is recorded alongside as independent side evidence.
        evidence = {}
        for path in paths:
            try:
                with mount.open_at(selected, path) as descriptor:
                    evidence[path] = descriptor_evidence(descriptor)
            except FileNotFoundError:
                evidence[path] = None
        mount_block = (str(mount.root), mount.pointer_epoch())
    else:
        evidence_resolved, evidence = observe_bundle(
            paths, selected, epoch_manifest(db, volume, selected),
            active, epoch_manifest(db, volume, active))
        selected = evidence_resolved
        mount_block = None
    return record(db, observation, reader, None, active, selected, "bundle", evidence, mount_block)


def release_file(db, data):
    exact(data, ("handle",))
    handle = handle_row(db, name(data["handle"]))
    reader = reader_row(db, handle["session"])
    mount = mounted_owner(db, reader["volume"])
    if mount is not None:
        mount.close_lease(handle["handle"])
    db.execute("UPDATE open_handles SET state='released' WHERE handle=?", (handle["handle"],))
    return {"handle": handle["handle"], "decision": "released", "epoch": handle["opened_epoch"]}


def end_reader(db, data):
    exact(data, ("session",))
    reader = reader_row(db, name(data["session"]))
    handles = [row[0] for row in db.execute(
        "SELECT handle FROM open_handles WHERE session=? AND state='open' ORDER BY handle", (reader["session"],))]
    require(not handles, "reader_has_open_handles", handles=handles)
    db.execute("UPDATE reader_sessions SET state='closed' WHERE session=?", (reader["session"],))
    return {"session": reader["session"], "decision": "closed"}
