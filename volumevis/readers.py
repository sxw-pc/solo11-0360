"""Reader cohorts, durable reclamation evidence and real open observations."""

from .assembly import volume_row
from .authority import consume, permission
from .checks import absent, exact, name, one, require, roster
from .filesystem import observe_bundle, observe_handle
from .localstore import (
    LocalBudget,
    budget as check_budget,
    claim_disk_bytes,
    execute_plan,
    install_epoch,
    locate_content,
    original_id,
    plan_bundle,
    root_name,
)
from .paths import asset_path
from .publication import epoch_manifest, epoch_payload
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
    exact(data, ("observation", "handle"),
          optional=("root", "write_limit", "space_limit"))
    observation = name(data["observation"])
    if "root" not in data:
        opened = handle_row(db, name(data["handle"]))
        reader = reader_row(db, opened["session"])
        volume, old_epoch = reader["volume"], opened["opened_epoch"]
        active = active_epoch(db, reader)
        old_files, active_files = epoch_manifest(db, volume, old_epoch), epoch_manifest(db, volume, active)
        evidence = observe_handle(opened["path"], old_epoch, old_files, active, active_files)
        return record(db, observation, reader, opened["handle"], active, old_epoch, "handle", evidence)

    # Budgeted path: the durable local claim survives OS lease release, so a
    # released handle may still be re-read from genuinely retained files.  The
    # old epoch may already be retired, so its promised bytes come through the
    # candidate ledger rather than the retired-epoch guard.
    opened = one(db, "SELECT * FROM open_handles WHERE handle=?", (name(data["handle"]),),
                 "handle_unknown")
    reader = reader_row(db, opened["session"])
    volume, old_epoch = reader["volume"], opened["opened_epoch"]
    active = active_epoch(db, reader)
    old_files = epoch_payload(db, volume, old_epoch)
    active_files = epoch_manifest(db, volume, active)
    evidence, accounting = _budgeted_handle(db, data, opened, reader, old_epoch, active,
                                            old_files, active_files)
    result = record(db, observation, reader, opened["handle"], active, old_epoch, "handle", evidence)
    result.update(accounting)
    return result


def _budgeted_handle(db, data, opened, reader, old_epoch, active, old_files, active_files):
    write_limit = check_budget(data.get("write_limit"), "write_limit")
    space_limit = check_budget(data.get("space_limit"), "space_limit")
    store = LocalBudget.open(db, root_name(data["root"]), reader["volume"])
    path = opened["path"]
    needs = {path: old_files[path]}
    # The held side must keep its exact open-time bytes durably available.
    existing = store.claim(opened["handle"])
    if existing is None:
        protected = _leased_original_entities(db, store, reader["volume"])
        plan = plan_bundle(store, needs, write_limit, space_limit,
                           protected_needs=(path,), protected_entities=protected,
                           read_epoch=old_epoch)
        written = execute_plan(
            store, plan,
            [(opened["handle"], "handle", old_epoch, path, old_files[path])],
            space_limit=space_limit)
    else:
        plan, written = None, 0
    claim = store.claim(opened["handle"])
    # Real descriptor semantics: open the held file now and read after any
    # pointer change, exactly like the temporary-volume observation.
    with store.open_claim_descriptor(claim) as descriptor:
        before = _evidence(descriptor.read())
    fresh = None
    if path in active_files:
        found = locate_content(store, active_files[path])
        require(found is not None, "local_fresh_unavailable", path=path)
        entity, offset = found
        temporary = {"entity_id": entity["entity_id"], "offset": offset,
                     "size": len(active_files[path])}
        with store.open_claim_descriptor(temporary) as descriptor:
            fresh = _evidence(descriptor.read())
    evidence = {"opened": before, "fresh": fresh, "fresh_epoch": active}
    store.assert_claims_served()
    store.assert_within(space_limit)
    accounting = {
        "payload_written": written,
        "resident_bytes": store.resident_bytes(),
        "managed_bytes": store.managed_bytes(),
        "reserved_bytes": store.reserved_bytes(),
    }
    return evidence, accounting


def _leased_original_entities(db, store, volume):
    """Original local entities backing still-open leases on this volume.

    A lease protects its open-time bytes even before the budgeted read path has
    materialized a durable local claim for them.
    """
    rows = db.execute("""
        SELECT h.opened_epoch AS epoch, h.path AS path
        FROM open_handles h JOIN reader_sessions r USING(session)
        WHERE r.volume=? AND h.state='open'
    """, (volume,))
    protected = set()
    for row in rows:
        entity_id = original_id(row["epoch"], row["path"])
        if store.entity(entity_id) is not None:
            protected.add(entity_id)
    return protected


def _evidence(value):
    from .paths import byte_digest
    return {"bytes": len(value), "digest": byte_digest(value), "text": value.decode("utf-8")}


def read_bundle(db, data):
    exact(data, ("observation", "session", "paths"),
          optional=("root", "write_limit", "space_limit"))
    observation = name(data["observation"])
    reader = reader_row(db, name(data["session"]))
    paths = [asset_path(path) for path in roster(data["paths"], 32)]
    require(len(paths) == len(set(paths)), "duplicate_read_path")
    active = active_epoch(db, reader)
    selected = selected_epoch(reader, active)
    volume = reader["volume"]
    if "root" not in data:
        resolved, evidence = observe_bundle(paths, selected, epoch_manifest(db, volume, selected),
                                            active, epoch_manifest(db, volume, active))
        return record(db, observation, reader, None, active, resolved, "bundle", evidence)
    write_limit = check_budget(data.get("write_limit"), "write_limit")
    space_limit = check_budget(data.get("space_limit"), "space_limit")
    store = LocalBudget.open(db, root_name(data["root"]), volume)
    manifest = epoch_manifest(db, volume, selected)
    needs = {path: manifest[path] for path in paths if path in manifest}
    require(len(needs) <= 6, "local_bundle_too_large")
    protected = _leased_original_entities(db, store, volume)
    # Whole-package feasibility is decided before touching a single byte.
    plan = plan_bundle(store, needs, write_limit, space_limit,
                       protected_entities=protected, read_epoch=selected)
    new_claims = [
        (f"{observation}:{path}", "bundle", selected, path, needs[path])
        for path in sorted(needs)
    ]
    written = execute_plan(store, plan, new_claims, space_limit=space_limit)
    evidence = {}
    for path in paths:
        if path not in needs:
            evidence[path] = None
            continue
        claim = store.claim(f"{observation}:{path}")
        evidence[path] = claim_disk_bytes(store, claim)
    # The evidence must match the manifest bytes the ledger itself promises.
    for path, payload in needs.items():
        require(evidence[path]["text"] == payload.decode("utf-8"),
                "local_evidence_mismatch", path=path)
    store.assert_claims_served()
    store.assert_within(space_limit)
    result = record(db, observation, reader, None, active, selected, "bundle", evidence)
    result.update({
        "payload_written": written,
        "resident_bytes": store.resident_bytes(),
        "managed_bytes": store.managed_bytes(),
        "reserved_bytes": store.reserved_bytes(),
    })
    return result


def install_local(db, data):
    """Really materialize an installed generation into a persistent local root."""
    exact(data, ("root", "volume", "contract", "epoch", "files"))
    volume = name(data["volume"])
    contract = data["contract"]
    require(contract in ("retain", "independent"), "invalid_contract", contract=contract)
    epoch = data["epoch"]
    require(type(epoch) is int and epoch >= 1, "invalid_install_epoch", epoch=epoch)
    root = root_name(data["root"])
    existing = db.execute("SELECT 1 FROM local_roots WHERE root=?", (root,)).fetchone()
    if existing is None:
        store = LocalBudget.create(db, root, volume, contract)
    else:
        store = LocalBudget.open(db, root, volume)
        require(store.contract == contract, "local_contract_mismatch",
                root=root, expected=store.contract, given=contract)
    # The installed bytes must be exactly what the published manifest holds.
    manifest = epoch_manifest(db, volume, epoch)
    files = data["files"]
    require(isinstance(files, dict) and 1 <= len(files) <= 6, "invalid_local_files")
    normalized = {}
    for path, content in sorted(files.items()):
        asset = asset_path(path)
        require(asset in manifest, "install_path_not_manifested", path=asset, epoch=epoch)
        require(manifest[asset].decode("utf-8") == content, "install_content_mismatch", path=asset)
        normalized[asset] = content
    install_epoch(store, epoch, normalized)
    store.assert_claims_served()
    return {"root": root, "volume": volume, "contract": contract, "epoch": epoch,
            "resident_bytes": store.resident_bytes(),
            "managed_bytes": store.managed_bytes(),
            "reserved_bytes": store.reserved_bytes(),
            "paths": sorted(normalized)}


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
