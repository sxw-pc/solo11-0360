"""Preflight a candidate against an installed epoch, including provenance changes."""

from .assembly import candidate_row
from .checks import absent, exact, integer, name
from .paths import byte_digest
from .publication import epoch_row


def entries(db, candidate):
    return {row["path"]: row for row in db.execute("""
        SELECT path,source,revision,source_path,content FROM candidate_files WHERE candidate=? ORDER BY path
    """, (candidate,))}


def identity(row):
    if row is None:
        return (None, None, None)
    return (row["source"], row["revision"], byte_digest(row["content"].encode("utf-8")))


def classify(before, after):
    if before is None:
        return "added"
    if after is None:
        return "removed"
    if before["content"] != after["content"]:
        return "modified"
    for field in ("source", "revision", "source_path"):
        if before[field] != after[field]:
            return "provenance-only"
    return None


def preview(db, data):
    exact(data, ("report", "volume", "epoch", "candidate"))
    volume, candidate = name(data["volume"]), name(data["candidate"])
    report, epoch = name(data["report"]), integer(data["epoch"], 1)
    previous = epoch_row(db, volume, epoch)
    candidate_row(db, candidate, volume)
    absent(db, "SELECT 1 FROM change_reports WHERE report=?", (report,), "change_report_exists")
    before, after = entries(db, previous["candidate"]), entries(db, candidate)
    changes = []
    for path in sorted(before.keys() | after.keys()):
        state = classify(before.get(path), after.get(path))
        if state is not None:
            changes.append((report, path, state, *identity(before.get(path)), *identity(after.get(path))))
    db.execute("INSERT INTO change_reports VALUES (?,?,?,?,?)", (report, volume, epoch, candidate, len(changes)))
    db.executemany("INSERT INTO change_entries VALUES (?,?,?,?,?,?,?,?,?)", changes)
    return {"report": report, "base_epoch": epoch, "candidate": candidate,
            "changes": {path: state for _, path, state, *_ in changes}}
