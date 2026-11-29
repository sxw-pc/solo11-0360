"""Reader cohorts, durable reclamation evidence and real open observations."""

from .assembly import volume_row
from .authority import consume, permission
from .checks import absent, exact, integer, name, one, require, roster
from .filesystem import observe_bundle, observe_handle
from .node import REPLAY
from .paths import asset_path, byte_digest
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


def record_node_read(db, data):
    """Persist the node's real read attestation without re-deriving its bytes.

    The node opens its own staged file or the formal volume file. The central
    ledger only verifies that every ``local`` claim names a path registered for
    that enrolled follower, then records the node's actual evidence verbatim so
    the two stores never disagree about what the workload really read.
    """
    exact(data, ("observation", "session", "paths", "sources", "evidence", "active_epoch"))
    observation = name(data["observation"])
    reader = reader_row(db, name(data["session"]))
    require(reader["mode"] == "follow", "invalid_follow_reader", session=reader["session"])
    paths = [asset_path(path) for path in roster(data["paths"], 32)]
    require(isinstance(data["sources"], dict) and set(data["sources"]) == set(paths),
            "invalid_local_sources")
    require(isinstance(data["evidence"], dict) and set(data["evidence"]) == set(paths),
            "invalid_local_sources")
    volume = reader["volume"]
    evidence = {}
    for path in paths:
        source = data["sources"][path]
        require(source in ("local", "volume"), "invalid_choice", value=source)
        if source == "local":
            one(db, """
                SELECT r.path FROM local_reviews r
                WHERE r.volume=? AND r.session=? AND r.path=?
            """, (volume, reader["session"], path), "path_not_enrolled", path=path)
            require(data["evidence"][path] is not None, "local_source_not_served", path=path)
        evidence[path] = data["evidence"][path]
    active = integer(data["active_epoch"], 0)
    require(active == active_epoch(db, reader), "node_read_epoch_stale",
            observed=active, active=active_epoch(db, reader))
    return record(db, observation, reader, None, active, active, "bundle", evidence)


def node_read_bundle(store, data, central, event_seq):
    """The enrolled follower's real read against local staging or the volume.

    The node opens its actual staged file when a temporary supply is live for
    the registered path; otherwise it reconstructs the formal active epoch and
    opens the real volume file. Each path's evidence names its source, and the
    observation is durable node evidence carrying the central epoch it saw.
    """
    exact(data, ("observation", "volume", "session", "paths", "grant"),
          ("active_epoch", "_replay_evidence"))
    observation = name(data["observation"])
    volume, session = name(data["volume"]), name(data["session"])
    paths = [asset_path(path) for path in roster(data["paths"], 32)]
    require(len(paths) == len(set(paths)), "duplicate_read_path")
    store.permit(data["grant"], volume, ("node-read",))
    for path in paths:
        row = store.enrollment(volume, path)
        require(row is not None and row["session"] == session, "path_not_enrolled", path=path)
    if not REPLAY.get():
        reader = one(central, "SELECT * FROM reader_sessions WHERE session=?", (session,),
                     "reader_unknown")
        require(reader["volume"] == volume and reader["mode"] == "follow"
                and reader["state"] == "open", "invalid_follow_reader", session=session)
    absent(store.db, "SELECT 1 FROM node_observations WHERE observation=?", (observation,),
           "observation_exists")

    # One stable read of the central active epoch: the node may read central
    # published state, but never central private/uncommitted state.
    if REPLAY.get():
        active = integer(data["active_epoch"], 0)
        # Audit replay has no real staging directory. The durable node
        # observations still record source, sequence and digest; the original
        # real file evidence is preserved in the journaled outcome and carried
        # into the replay rather than re-derived.
    else:
        active = volume_row(central, volume)["active"]
        store.cached_epoch(active)

    volume_files = {} if REPLAY.get() else epoch_manifest(central, volume, active)
    evidence = {}
    sources = {}
    for path in paths:
        if REPLAY.get():
            # Reconstruct the recorded observation from the journal payload's
            # embedded evidence so replay matches the original real read.
            recorded = data["_replay_evidence"][path]
            evidence[path] = recorded
            sources[path] = "local" if recorded is not None and recorded.get("source") == "local" \
                else "volume"
            recorded_seq = recorded.get("live_seq", 0) if recorded is not None else 0
        else:
            live_seq, descriptor = store.disk.open_live(path)
            if descriptor is not None:
                with descriptor:
                    value = descriptor.read()
                evidence[path] = {"bytes": len(value), "digest": byte_digest(value),
                                  "text": value.decode("utf-8"), "source": "local",
                                  "live_seq": live_seq}
                sources[path] = "local"
                recorded_seq = live_seq
            else:
                formal = volume_files.get(path)
                if formal is None:
                    evidence[path] = None
                    recorded_seq = 0
                else:
                    evidence[path] = {"bytes": len(formal), "digest": byte_digest(formal),
                                      "text": formal.decode("utf-8"), "source": "volume"}
                    recorded_seq = 0
                sources[path] = "volume"
        store.db.execute("""
            INSERT INTO node_observations VALUES (?,?,?,?,?,?,?,?,?)
        """, (observation, volume, session, path, active, recorded_seq, sources[path],
              None if evidence[path] is None else evidence[path]["digest"], event_seq))
    store.spend(data["grant"], observation)

    # Mirror the attestation into the central journal when this is a live run.
    # Under audit replay the central store is read-only and the original
    # evidence is already part of the replayed central journal.
    if not REPLAY.get():
        central_payload = {"observation": observation, "session": session, "paths": paths,
                           "sources": sources, "evidence": evidence, "active_epoch": active}
        from .store import run as central_run
        from .routes import ACTIONS
        central_run(central, ACTIONS, "record-node-read", f"node-{observation}", central_payload)
    return {"observation": observation, "active_epoch": active, "read_epoch": active,
            "kind": "bundle", "evidence": evidence, "sources": sources}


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
