"""Reader cohorts, durable reclamation evidence and real open observations."""

from .assembly import volume_row
from .authority import consume, permission
from .checks import absent, exact, name, one, require, roster
from .filesystem import observe_bundle, observe_handle
from .paths import asset_path
from .publication import epoch_manifest
from .store import canonical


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
    # Validate the actual open and record the exact bytes that the lease protects.
    evidence = observe_handle(path, selected, files, selected, files)["opened"]
    absent(db, "SELECT 1 FROM open_handles WHERE handle=?", (handle,), "handle_exists")
    db.execute("INSERT INTO open_handles VALUES (?,?,?,?,'open')",
               (handle, reader["session"], path, selected))
    return {"handle": handle, "epoch": selected, "path": path, "file": evidence}


def handle_row(db, handle):
    row = one(db, "SELECT * FROM open_handles WHERE handle=?", (handle,), "handle_unknown")
    require(row["state"] == "open", "handle_released", handle=handle)
    return row


def record(db, observation, reader, handle, active, selected, kind, evidence):
    absent(db, "SELECT 1 FROM reader_observations WHERE observation=?", (observation,), "observation_exists")
    db.execute("INSERT INTO reader_observations VALUES (?,?,?,?,?,?,?)",
               (observation, reader["session"], handle, active, selected, kind, canonical(evidence)))
    return {"observation": observation, "active_epoch": active, "read_epoch": selected,
            "kind": kind, "evidence": evidence}


def read_open(db, data):
    exact(data, ("observation", "handle"))
    observation = name(data["observation"])
    opened = handle_row(db, name(data["handle"]))
    reader = reader_row(db, opened["session"])
    volume, old_epoch = reader["volume"], opened["opened_epoch"]
    active = active_epoch(db, reader)
    old_files, active_files = epoch_manifest(db, volume, old_epoch), epoch_manifest(db, volume, active)
    evidence = observe_handle(opened["path"], old_epoch, old_files, active, active_files)
    return record(db, observation, reader, opened["handle"], active, old_epoch, "handle", evidence)


def read_bundle(db, data):
    exact(data, ("observation", "session", "paths"))
    observation = name(data["observation"])
    reader = reader_row(db, name(data["session"]))
    paths = [asset_path(path) for path in roster(data["paths"], 32)]
    require(len(paths) == len(set(paths)), "duplicate_read_path")
    active = active_epoch(db, reader)
    selected = selected_epoch(reader, active)
    volume = reader["volume"]
    resolved, evidence = observe_bundle(paths, selected, epoch_manifest(db, volume, selected),
                                        active, epoch_manifest(db, volume, active))
    return record(db, observation, reader, None, active, resolved, "bundle", evidence)


def release_file(db, data):
    exact(data, ("handle",))
    handle = handle_row(db, name(data["handle"]))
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
