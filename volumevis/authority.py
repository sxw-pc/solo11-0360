"""Offline role attestations scoped to a volume and a single operation."""

from .checks import absent, choice, exact, name, one, require

ISSUERS = {
    "omit-optional": "config-steward",
    "carry-optional": "continuity-steward",
    "publish": "release-controller",
    "rollback": "incident-controller",
    "follow": "reader-owner",
    "pinned": "consistency-owner",
    # The node on-call's central-side authority: register a review and report
    # its actual settlement. Node write/read/retention grants live only in the
    # independent node ledger and never appear in the central grant table.
    "local-review": "node-oncall",
}


def authorize(db, data):
    exact(data, ("grant", "volume", "kind", "issuer"))
    grant, volume = name(data["grant"]), name(data["volume"])
    kind = choice(data["kind"], tuple(ISSUERS))
    require(data["issuer"] == ISSUERS[kind], "wrong_authority", expected=ISSUERS[kind])
    one(db, "SELECT active FROM volumes WHERE volume=?", (volume,), "volume_unknown")
    absent(db, "SELECT 1 FROM grants WHERE grant_id=?", (grant,), "grant_exists")
    db.execute("INSERT INTO grants VALUES (?,?,?,?,NULL)", (grant, volume, kind, data["issuer"]))
    return {"grant": grant, "kind": kind, "volume": volume}


def permission(db, grant, volume, kinds):
    row = one(db, "SELECT * FROM grants WHERE grant_id=?", (name(grant),), "grant_unknown")
    require(row["volume"] == volume and row["kind"] in kinds, "grant_scope_mismatch")
    require(row["used_by"] is None, "grant_consumed", used_by=row["used_by"])
    return row["kind"]


def consume(db, grant, subject):
    db.execute("UPDATE grants SET used_by=? WHERE grant_id=?", (subject, grant))
