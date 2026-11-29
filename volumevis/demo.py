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


def gate_demo(call):
    """Exercise the publication visibility gate on a second volume.

    A byte trial on epoch 1 enables the gate with a fixed two-reader roster.
    The gate then holds a routine publish until the active generation earns its
    own confirmed round, a one-reader ordinary trial cannot fill it, and a
    rollback overtakes a collecting gate round into a stale terminal state.
    """
    volume = "gateway"
    bindings = [
        {"source": "gate-policy", "prefix": "settings", "optional": False},
        {"source": "gate-pod", "prefix": "pod", "optional": False},
        {"source": "gate-theme", "prefix": "assets", "optional": True},
    ]
    paths = sorted(["settings/format.txt", "pod/label.txt", "assets/banner.txt"])

    def grant(identity, kind):
        return call("authorize", grant=identity, volume=volume, kind=kind, issuer=ISSUERS[kind])

    def stage(identity, base, revisions, key):
        return call("stage", volume=volume, candidate=identity, base=base, grant=key,
                    vector=dict(zip(("gate-policy", "gate-pod", "gate-theme"), revisions, strict=True)))

    call("define-source", source="gate-policy", kind="config-map")
    call("define-source", source="gate-pod", kind="downward-data")
    call("define-source", source="gate-theme", kind="synthetic-asset")
    call("define-volume", volume=volume, bindings=bindings)
    call("receive", source="gate-policy", revision=1, files={"format.txt": "alpha"})
    call("receive", source="gate-pod", revision=1, files={"label.txt": "blue"})
    call("receive", source="gate-theme", revision=1, files={"banner.txt": "circles"})
    grant("gate-stage-1", "omit-optional")
    stage("gate-c1", 0, [1, 1, 1], "gate-stage-1")
    grant("gate-pub-1", "publish")
    first = call("publish", volume=volume, candidate="gate-c1", base=0, grant="gate-pub-1")
    grant("gate-reader-a", "follow")
    grant("gate-reader-b", "follow")
    call("begin-reader", volume=volume, session="gate-a", grant="gate-reader-a")
    call("begin-reader", volume=volume, session="gate-b", grant="gate-reader-b")

    declared = call("declare-trial", trial="gate-round-1", volume=volume, target=1,
                    sessions=["gate-a", "gate-b"], paths=paths, policy="bytes", gate=True)
    call("read-bundle", observation="gate-a-1", session="gate-a", paths=paths)
    call("read-bundle", observation="gate-b-1", session="gate-b", paths=paths)
    call("attach-receipt", trial="gate-round-1", observation="gate-a-1")
    early_close = call("close-trial", trial="gate-round-1")
    call("attach-receipt", trial="gate-round-1", observation="gate-b-1")
    enabled = call("close-trial", trial="gate-round-1")

    # epoch 2 changes the checked format alpha->beta and withdraws the optional asset.
    call("receive", source="gate-policy", revision=2, files={"format.txt": "beta"})
    call("withdraw", source="gate-theme", revision=2)
    grant("gate-stage-2", "omit-optional")
    stage("gate-c2", 1, [2, 1, 2], "gate-stage-2")
    grant("gate-pub-2", "publish")
    second = call("publish", volume=volume, candidate="gate-c2", base=1, grant="gate-pub-2")

    # epoch 3 candidate and grant are valid, but the gate needs an epoch-2 round.
    call("receive", source="gate-pod", revision=2, files={"label.txt": "green"})
    grant("gate-stage-3", "omit-optional")
    stage("gate-c3", 2, [2, 2, 2], "gate-stage-3")
    grant("gate-pub-3", "publish")
    blocked = call("publish", volume=volume, candidate="gate-c3", base=2, grant="gate-pub-3")
    solo_declined = call("declare-trial", trial="gate-solo", volume=volume, target=2,
                         sessions=["gate-a"], paths=paths, policy="bytes", gate=True)
    call("declare-trial", trial="gate-solo", volume=volume, target=2,
         sessions=["gate-a"], paths=paths, policy="bytes", gate=False)
    call("read-bundle", observation="gate-a-2", session="gate-a", paths=paths)
    call("attach-receipt", trial="gate-solo", observation="gate-a-2")
    call("close-trial", trial="gate-solo")
    still_blocked = call("publish", volume=volume, candidate="gate-c3", base=2, grant="gate-pub-3")

    # the full enrolled cohort re-reads beta and the explicit absence, then release 3.
    call("declare-trial", trial="gate-round-2", volume=volume, target=2,
         sessions=["gate-a", "gate-b"], paths=paths, policy="bytes", gate=True)
    call("read-bundle", observation="gate-a-3", session="gate-a", paths=paths)
    call("read-bundle", observation="gate-b-2", session="gate-b", paths=paths)
    call("attach-receipt", trial="gate-round-2", observation="gate-a-3")
    call("attach-receipt", trial="gate-round-2", observation="gate-b-2")
    confirmed = call("close-trial", trial="gate-round-2")
    third = call("publish", volume=volume, candidate="gate-c3", base=2, grant="gate-pub-3")

    # rollback restores epoch 1 content as epoch 4 while a fresh gate round is collecting.
    call("declare-trial", trial="gate-round-3", volume=volume, target=3,
         sessions=["gate-a", "gate-b"], paths=paths, policy="bytes", gate=True)
    call("read-bundle", observation="gate-a-4", session="gate-a", paths=paths)
    call("read-bundle", observation="gate-b-4", session="gate-b", paths=paths)
    call("attach-receipt", trial="gate-round-3", observation="gate-a-4")
    call("attach-receipt", trial="gate-round-3", observation="gate-b-4")
    grant("gate-rollback", "rollback")
    rolled = call("rollback", volume=volume, base=3, target=1, grant="gate-rollback")
    stale = call("close-trial", trial="gate-round-3")
    retired = call("retire", volume=volume, epoch=2)
    return {"gateway_first": first, "gateway_declared": declared, "gateway_early_close": early_close,
            "gateway_enabled": enabled, "gateway_second": second, "gateway_blocked": blocked,
            "gateway_solo_declined": solo_declined, "gateway_still_blocked": still_blocked,
            "gateway_confirmed": confirmed, "gateway_third": third, "gateway_rolled": rolled,
            "gateway_stale": stale, "gateway_retired": retired}


def demo(db):
    sequence = 0

    def command(action, **payload):
        nonlocal sequence
        sequence += 1
        return run(db, ACTIONS, action, f"demo-{sequence:03d}", payload)

    outcome = run_demo(command)
    gate = gate_demo(command)
    outcome.update({f"gate_{key}": result for key, result in gate.items()})
    expected = {"missing": "required_source_unavailable", "stale": "candidate_source_changed",
                "blocked": "epoch_in_use", "missing_receipt": "visibility_evidence_missing",
                "gate_gateway_early_close": "visibility_evidence_missing",
                "gate_gateway_blocked": "visibility_gate_pending",
                "gate_gateway_solo_declined": "gate_requires_two_readers",
                "gate_gateway_still_blocked": "visibility_gate_pending"}
    for key, result in outcome.items():
        if key in expected and result.get("code") == expected[key]:
            continue
        if key not in expected and result["status"] == "accepted":
            continue
        raise ValueError(f"demo cannot proceed at {key}: {result}")
    return outcome
