"""Monotonic synthetic asset streams with explicit withdrawal tombstones."""

from .checks import absent, choice, exact, integer, name, one, require, string
from .paths import add_path, asset_path, fingerprint


def define_source(db, data):
    exact(data, ("source", "kind"))
    source = name(data["source"])
    kind = choice(data["kind"], ("config-map", "downward-data", "synthetic-asset"))
    absent(db, "SELECT 1 FROM sources WHERE source=?", (source,), "source_exists")
    db.execute("INSERT INTO sources(source,kind) VALUES (?,?)", (source, kind))
    return {"source": source, "kind": kind, "highwater": 0}


def source_head(db, source):
    return one(db, "SELECT * FROM sources WHERE source=?", (source,), "source_unknown", source=source)


def read_version(db, source, revision):
    return db.execute("SELECT * FROM source_versions WHERE source=? AND revision=?",
                      (source, revision)).fetchone()


def source_files(db, source, revision):
    return db.execute("SELECT path,content FROM source_files WHERE source=? AND revision=? ORDER BY path",
                      (source, revision))


def admit(db, source, revision, disposition, files):
    head = source_head(db, source)
    existing = read_version(db, source, revision)
    digest = fingerprint({"disposition": disposition, "files": files})
    if existing is not None:
        require(digest == existing["digest"], "revision_conflict", source=source, revision=revision)
        return {"source": source, "revision": revision, "disposition": disposition,
                "digest": digest, "highwater": head["highwater"], "duplicate": True}
    require(revision > head["highwater"], "late_source_revision", source=source, revision=revision,
            highwater=head["highwater"])
    db.execute("INSERT INTO source_versions VALUES (?,?,?,?)", (source, revision, disposition, digest))
    db.executemany("INSERT INTO source_files VALUES (?,?,?,?)",
                   [(source, revision, path, content) for path, content in sorted(files.items())])
    db.execute("UPDATE sources SET highwater=? WHERE source=?", (revision, source))
    return {"source": source, "revision": revision, "disposition": disposition,
            "digest": digest, "highwater": revision, "duplicate": False}


def receive(db, data):
    exact(data, ("source", "revision", "files"))
    source, revision = name(data["source"]), integer(data["revision"], 1)
    files = data["files"]
    require(isinstance(files, dict) and 1 <= len(files) <= 32, "invalid_source_files")
    occupied = {}
    for path, content in sorted(files.items()):
        add_path(occupied, asset_path(path), source)
        string(content)
    return admit(db, source, revision, "present", files)


def withdraw(db, data):
    exact(data, ("source", "revision"))
    return admit(db, name(data["source"]), integer(data["revision"], 1), "withdrawn", {})
