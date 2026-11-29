"""Compile an immutable, provenance-bearing candidate from one source cut."""

from .authority import consume, permission
from .checks import absent, exact, integer, name, one, require, roster
from .paths import add_path, asset_path, fingerprint
from .sources import read_version, source_files, source_head


def volume_row(db, volume):
    return one(db, "SELECT * FROM volumes WHERE volume=?", (volume,), "volume_unknown", volume=volume)


def define_volume(db, data):
    exact(data, ("volume", "bindings"))
    volume = name(data["volume"])
    bindings = []
    seen = set()
    absent(db, "SELECT 1 FROM volumes WHERE volume=?", (volume,), "volume_exists")
    for binding in roster(data["bindings"], 16):
        exact(binding, ("source", "prefix", "optional"))
        source, prefix = name(binding["source"]), asset_path(binding["prefix"], empty=True)
        source_head(db, source)
        require(source not in seen, "duplicate_binding", source=source)
        require(type(binding["optional"]) is bool, "invalid_optional_flag", source=source)
        seen.add(source)
        bindings.append((volume, source, prefix, binding["optional"]))
    require(any(not row[3] for row in bindings), "required_binding_missing")
    db.execute("INSERT INTO volumes(volume) VALUES (?)", (volume,))
    db.executemany("INSERT INTO bindings VALUES (?,?,?,?)", bindings)
    return {"volume": volume, "bindings": sorted(seen)}


def prior_selection(db, volume, base, source):
    row = db.execute("""
        SELECT i.selected_revision FROM volume_epochs e JOIN candidate_inputs i USING(candidate)
        WHERE e.volume=? AND e.epoch=? AND i.source=?
    """, (volume, base, source)).fetchone()
    return None if row is None else row[0]


def select_sources(db, volume, base, vector, policy):
    bindings = list(db.execute("SELECT * FROM bindings WHERE volume=? ORDER BY source", (volume,)))
    names = [row["source"] for row in bindings]
    require(isinstance(vector, dict) and set(vector) == set(names), "incomplete_source_vector", sources=names)
    selections = []
    for binding in bindings:
        source = binding["source"]
        observed = integer(vector[source])
        current = source_head(db, source)["highwater"]
        require(observed == current, "source_cut_stale", source=source, expected=current, observed=observed)
        row = read_version(db, source, observed)
        if row is not None and row["disposition"] == "present":
            selected, method = observed, "current"
        else:
            require(binding["optional"], "required_source_unavailable", source=source, revision=observed)
            selected = prior_selection(db, volume, base, source) if policy == "carry-optional" else None
            method = "carried" if selected is not None else "omitted"
        selections.append((source, observed, selected, method, binding["prefix"]))
    return selections


def merge_files(db, selections):
    occupancy = {}
    merged = []
    for source, _, selected, _, prefix in selections:
        if selected is None:
            continue
        for row in source_files(db, source, selected):
            source_path = row["path"]
            target = asset_path(f"{prefix}/{source_path}" if prefix else source_path)
            add_path(occupancy, target, source)
            merged.append((target, row["content"], source, selected, source_path))
    return sorted(merged)


def stage(db, data):
    exact(data, ("volume", "candidate", "base", "vector", "grant"), ("review",))
    volume, candidate, base = name(data["volume"]), name(data["candidate"]), integer(data["base"])
    active = volume_row(db, volume)["active"]
    require(active == base, "publication_base_changed", active=active, base=base)
    policy = permission(db, data["grant"], volume, ("omit-optional", "carry-optional"))
    absent(db, "SELECT 1 FROM candidates WHERE candidate=?", (candidate,), "candidate_exists")
    selections = select_sources(db, volume, base, data["vector"], policy)
    merged = merge_files(db, selections)
    digest = fingerprint([(path, content) for path, content, *_ in merged])
    db.execute("""
        INSERT INTO candidates(candidate,volume,base,policy,digest,file_count,grant_id)
        VALUES (?,?,?,?,?,?,?)
    """, (candidate, volume, base, policy, digest, len(merged), data["grant"]))
    db.executemany("INSERT INTO candidate_inputs VALUES (?,?,?,?,?)",
                   [(candidate, *row[:4]) for row in selections])
    db.executemany("INSERT INTO candidate_files VALUES (?,?,?,?,?,?)",
                   [(candidate, *row) for row in merged])
    review = None
    if "review" in data:
        from .publication import link_review
        review = link_review(db, candidate, name(data["review"]))["review"]
    consume(db, data["grant"], candidate)
    return {"candidate": candidate, "base": base, "policy": policy, "digest": digest,
            "paths": [row[0] for row in merged], "review": review,
            "selections": {s: {"observed": o, "selected": r, "method": m} for s, o, r, m, _ in selections}}


def candidate_row(db, candidate, volume):
    return one(db, "SELECT * FROM candidates WHERE candidate=? AND volume=?", (candidate, volume),
               "candidate_unknown", candidate=candidate)


def manifest(db, candidate):
    return {row["path"]: row["content"].encode("utf-8") for row in db.execute(
        "SELECT path,content FROM candidate_files WHERE candidate=? ORDER BY path", (candidate,))}
