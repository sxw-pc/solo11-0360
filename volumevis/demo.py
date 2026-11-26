"""Deterministic, inspectable offline recovery for a three-source volume."""

from .authority import ISSUERS
from .routes import ACTIONS
from .store import run

VOLUME = "render-config"
BINDINGS = [
    {"source": "policy", "prefix": "settings", "optional": False},
    {"source": "pod-data", "prefix": "pod", "optional": False},
    {"source": "theme", "prefix": "assets", "optional": True},
]


def run_demo(call):
    call("define-source", source="policy", kind="config-map")
    call("define-source", source="pod-data", kind="downward-data")
    call("define-source", source="theme", kind="synthetic-asset")
    call("define-volume", volume=VOLUME, bindings=BINDINGS)
    call("receive", source="policy", revision=1, files={"format.txt": "alpha"})
    call("receive", source="theme", revision=1, files={"banner.txt": "circles"})

    def grant(identity, kind):
        return call("authorize", grant=identity, volume=VOLUME, kind=kind, issuer=ISSUERS[kind])

    def stage(identity, base, revisions, key):
        return call("stage", volume=VOLUME, candidate=identity, base=base, grant=key,
                    vector=dict(zip(("policy", "pod-data", "theme"), revisions, strict=True)))

    def publish(identity, base, key):
        return call("publish", volume=VOLUME, candidate=identity, base=base, grant=key)

    grant("stage-one", "omit-optional")
    missing = stage("first", 0, [1, 0, 1], "stage-one")
    call("receive", source="pod-data", revision=1, files={"label.txt": "blue"})
    stage("first", 0, [1, 1, 1], "stage-one")
    grant("publish-one", "publish")
    first = publish("first", 0, "publish-one")
    grant("reader-follow", "follow")
    grant("reader-pin", "pinned")
    call("begin-reader", volume=VOLUME, session="renderer", grant="reader-follow")
    call("begin-reader", volume=VOLUME, session="exporter", grant="reader-pin")
    call("open-file", session="renderer", path="settings/format.txt", handle="open-settings")
    call("receive", source="policy", revision=2, files={"format.txt": "beta"})
    grant("stage-two", "omit-optional")
    stage("stale", 1, [2, 1, 1], "stage-two")
    call("withdraw", source="theme", revision=2)
    grant("publish-two", "publish")
    stale = publish("stale", 1, "publish-two")
    grant("stage-three", "omit-optional")
    stage("corrected", 1, [2, 1, 2], "stage-three")
    changes = call("preview-changes", report="publish-review", volume=VOLUME, epoch=1, candidate="corrected")
    second = publish("corrected", 1, "publish-two")
    handle = call("read-open", observation="held-fd", handle="open-settings")
    paths = ["settings/format.txt", "pod/label.txt", "assets/banner.txt"]
    pinned = call("read-bundle", observation="export-view", session="exporter", paths=paths)
    followed = call("read-bundle", observation="render-view", session="renderer", paths=paths)
    call("declare-trial", trial="cohort", volume=VOLUME, target=2, policy="epoch",
         paths=paths, sessions=["renderer", "exporter"])
    call("attach-receipt", trial="cohort", observation="render-view")
    missing_receipt = call("close-trial", trial="cohort")
    call("attach-receipt", trial="cohort", observation="export-view")
    cohort = call("close-trial", trial="cohort")
    blocked = call("retire", volume=VOLUME, epoch=1)
    call("release-file", handle="open-settings")
    call("end-reader", session="exporter")
    grant("rollback-one", "rollback")
    rollback = call("rollback", volume=VOLUME, base=2, target=1, grant="rollback-one")
    retired = call("retire", volume=VOLUME, epoch=1)
    restored = call("read-bundle", observation="restored-view", session="renderer", paths=paths)
    return {"missing": missing, "first": first, "stale": stale, "second": second, "old_handle": handle,
            "pinned": pinned, "followed": followed, "blocked": blocked, "rollback": rollback,
            "retired": retired, "restored": restored, "cohort": cohort, "missing_receipt": missing_receipt,
            "changes": changes}


def demo(db):
    sequence = 0

    def command(action, **payload):
        nonlocal sequence
        sequence += 1
        return run(db, ACTIONS, action, f"demo-{sequence:03d}", payload)

    outcome = run_demo(command)
    expected = {"missing": "required_source_unavailable", "stale": "candidate_source_changed",
                "blocked": "epoch_in_use", "missing_receipt": "visibility_evidence_missing"}
    for key, result in outcome.items():
        if key in expected and result.get("code") == expected[key]:
            continue
        if key not in expected and result["status"] == "accepted":
            continue
        raise ValueError(f"demo cannot proceed at {key}: {result}")
    return outcome
