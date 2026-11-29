"""Visibility-gate publication rules and the ordering of reads and releases."""

from volumevis.authority import ISSUERS
from volumevis.demo import VOLUME

from .support import Ledger


GATE_PATHS = sorted(["settings/format.txt", "pod/label.txt", "assets/banner.txt"])


class GateCase(Ledger):
    volume = VOLUME
    bindings = [
        {"source": "policy", "prefix": "settings", "optional": False},
        {"source": "pod-data", "prefix": "pod", "optional": False},
        {"source": "theme", "prefix": "assets", "optional": True},
    ]

    def establish(self):
        for binding, kind in zip(self.bindings, ("config-map", "downward-data", "synthetic-asset"), strict=True):
            self.command("define-source", source=binding["source"], kind=kind)
        self.command("define-volume", volume=self.volume, bindings=self.bindings)
        self.command("receive", source="policy", revision=1, files={"format.txt": "alpha"})
        self.command("receive", source="pod-data", revision=1, files={"label.txt": "blue"})
        self.command("receive", source="theme", revision=1, files={"banner.txt": "circles"})

    def grant(self, grant, kind):
        return self.command("authorize", volume=self.volume, grant=grant, kind=kind,
                            issuer=ISSUERS[kind])

    def stage(self, candidate, base, revisions, grant):
        return self.command("stage", volume=self.volume, candidate=candidate, base=base, grant=grant,
                            vector=dict(zip(("policy", "pod-data", "theme"), revisions, strict=True)))

    def publish(self, candidate, base, grant, want=None):
        return self.command("publish", want, volume=self.volume, candidate=candidate, base=base, grant=grant)

    def reader(self, session, mode="follow"):
        self.grant(session + "-grant", mode)
        return self.command("begin-reader", volume=self.volume, session=session,
                            grant=session + "-grant")

    def bundle(self, observation, session, paths=GATE_PATHS):
        return self.command("read-bundle", observation=observation, session=session, paths=paths)

    def gate_trial(self, trial, target, sessions=("reader-a", "reader-b"), paths=GATE_PATHS, want=None):
        return self.command("declare-trial", want, trial=trial, volume=self.volume, target=target,
                            sessions=list(sessions), paths=list(paths), policy="bytes", gate=True)

    def confirm(self, trial, target, observations):
        self.gate_trial(trial, target)
        for session, observation in observations:
            self.bundle(observation, session)
            self.command("attach-receipt", trial=trial, observation=observation)
        return self.command("close-trial", trial=trial)

    def enable_gate(self, target=1):
        result = self.confirm("gate-e1", target,
                              (("reader-a", "obs-a1"), ("reader-b", "obs-b1")))
        self.assertEqual(result["decision"], "confirmed")
        self.assertFalse(result["reused_enrollment"])
        return result


class GateEnablementTests(GateCase):
    def bootstrap_gate(self):
        self.establish()
        self.grant("st1", "omit-optional")
        self.stage("c1", 0, (1, 1, 1), "st1")
        self.grant("p1", "publish")
        self.publish("c1", 0, "p1")
        self.reader("reader-a")
        self.reader("reader-b")

    def test_first_confirmed_byte_round_enrolls_and_later_rounds_reuse_roster(self):
        self.bootstrap_gate()
        enabled = self.enable_gate()
        self.assertEqual(enabled["enrollment"]["readers"], ["reader-a", "reader-b"])
        self.assertEqual(enabled["enrollment"]["paths"], GATE_PATHS)
        gate = self.project("visibility_gates")
        self.assertEqual(gate, [{"volume": self.volume, "trial": "gate-e1", "target": 1}])
        # the next round must target the active epoch and reuse the exact roster
        self.command("receive", source="policy", revision=2, files={"format.txt": "beta"})
        self.command("withdraw", source="theme", revision=2)
        self.grant("st2", "omit-optional")
        self.stage("c2", 1, (2, 1, 2), "st2")
        self.grant("p2", "publish")
        self.publish("c2", 1, "p2")
        self.gate_trial("stale-target", 1, want="gate_target_not_active")
        self.reader("reader-c")
        self.gate_trial("changed-readers", 2, sessions=("reader-a", "reader-b", "reader-c"),
                        want="gate_readers_changed")
        self.gate_trial("changed-roster", 2, sessions=("reader-a", "reader-c"),
                        want="gate_readers_changed")
        self.gate_trial("dropped-path", 2, paths=GATE_PATHS[:2], want="gate_paths_changed")
        second = self.confirm("gate-e2", 2, (("reader-a", "obs-a2"), ("reader-b", "obs-b2")))
        self.assertTrue(second["reused_enrollment"])
        self.verified()

    def test_gate_trial_requires_following_cohort_of_two_and_bytes_policy(self):
        self.bootstrap_gate()
        self.grant("pin-grant", "pinned")
        self.command("begin-reader", volume=self.volume, session="pinner", grant="pin-grant")
        self.gate_trial("solo", 1, sessions=("reader-a",), want="gate_requires_two_readers")
        self.gate_trial("pinned", 1, sessions=("reader-a", "pinner"), want="gate_reader_must_follow")
        self.command("declare-trial", "gate_requires_bytes_policy", trial="epoch-gate", volume=self.volume,
                     target=1, sessions=["reader-a", "reader-b"], paths=GATE_PATHS,
                     policy="epoch", gate=True)
        # an ordinary trial with one reader remains legal and never enrolls a gate
        self.command("declare-trial", trial="ordinary", volume=self.volume, target=1,
                     sessions=["reader-a"], paths=GATE_PATHS, policy="bytes")
        self.bundle("ordinary-read", "reader-a")
        self.command("attach-receipt", trial="ordinary", observation="ordinary-read")
        ordinary = self.command("close-trial", trial="ordinary")
        self.assertEqual(ordinary["decision"], "confirmed")
        self.assertFalse(ordinary["gate"])
        self.assertEqual(self.project("visibility_gates"), [])
        self.verified()


class GatePublicationTests(GateCase):
    def bootstrap_gate(self):
        self.establish()
        self.grant("st1", "omit-optional")
        self.stage("c1", 0, (1, 1, 1), "st1")
        self.grant("p1", "publish")
        self.publish("c1", 0, "p1")
        self.reader("reader-a")
        self.reader("reader-b")
        self.enable_gate()
    def test_format_change_blocks_publish_until_the_active_generation_is_read(self):
        self.bootstrap_gate()
        # epoch 2: format alpha->beta, optional banner present->absent
        self.command("receive", source="policy", revision=2, files={"format.txt": "beta"})
        self.command("withdraw", source="theme", revision=2)
        self.grant("st2", "omit-optional")
        self.stage("c2", 1, (2, 1, 2), "st2")
        self.grant("p2", "publish")
        # the epoch-1 confirmation authorizes the epoch-2 routine release
        second = self.publish("c2", 1, "p2")
        self.assertEqual(second["epoch"], 2)

        # epoch 3 candidate + grant are valid, yet publication must wait for epoch 2
        self.command("receive", source="pod-data", revision=2, files={"label.txt": "green"})
        self.grant("st3", "omit-optional")
        self.stage("c3", 2, (2, 2, 2), "st3")
        self.grant("p3", "publish")
        blocked = self.publish("c3", 2, "p3", want="visibility_gate_pending")
        self.assertEqual(blocked["base"], 2)
        # refusal keeps epoch 2 serving and the grant available
        self.assertEqual(next(e for e in self.project("volume_epochs") if e["epoch"] == 2)["state"],
                         "active")
        self.assertIsNone(next(g for g in self.project("grants") if g["grant_id"] == "p3")["used_by"])

        # a one-reader ordinary trial cannot complete the gate
        self.command("declare-trial", trial="solo", volume=self.volume, target=2,
                     sessions=["reader-a"], paths=GATE_PATHS, policy="bytes")
        self.bundle("solo-read", "reader-a")
        self.command("attach-receipt", trial="solo", observation="solo-read")
        self.command("close-trial", trial="solo")
        self.publish("c3", 2, "p3", want="visibility_gate_pending")

        # both enrolled readers re-read beta and the explicit absence at epoch 2
        result = self.confirm("gate-e2", 2, (("reader-a", "obs-a2"), ("reader-b", "obs-b2")))
        self.assertEqual(result["decision"], "confirmed")
        evidence = next(o for o in self.project("reader_observations") if o["observation"] == "obs-b2")
        import json
        observed = json.loads(evidence["evidence"])
        self.assertEqual(observed["settings/format.txt"]["text"], "beta")
        self.assertIsNone(observed["assets/banner.txt"])
        # a fresh request reusing the original grant now releases epoch 3
        third = self.publish("c3", 2, "p3")
        self.assertEqual(third["epoch"], 3)
        self.verified()

    def test_rollback_overtakes_a_collecting_gate_round_into_stale_and_releases_retirement(self):
        self.bootstrap_gate()
        # epoch 2 with byte-identical provenance-only change, gate round left collecting
        self.command("receive", source="policy", revision=2, files={"format.txt": "alpha"})
        self.grant("st2", "omit-optional")
        self.stage("c2", 1, (2, 1, 1), "st2")
        self.grant("p2", "publish")
        self.publish("c2", 1, "p2")
        self.gate_trial("gate-e2", 2)
        self.bundle("a2", "reader-a")
        self.bundle("b2", "reader-b")
        self.command("attach-receipt", trial="gate-e2", observation="a2")
        self.command("attach-receipt", trial="gate-e2", observation="b2")
        # receipts registered, no conclusion: the rollback promotes epoch 1 content as epoch 3
        self.grant("rb", "rollback")
        rolled = self.command("rollback", volume=self.volume, base=2, target=1, grant="rb")
        self.assertEqual((rolled["epoch"], rolled["rollback_origin"]), (3, 1))
        stale = self.command("close-trial", trial="gate-e2")
        self.assertEqual(stale["decision"], "stale")
        self.assertNotIn("enrollment", stale)
        # the stale round no longer protects epoch 2, which can retire
        retired = self.command("retire", volume=self.volume, epoch=2)
        self.assertEqual(retired["decision"], "retired")
        # original observations remain queryable
        self.assertEqual({o["observation"] for o in self.project("reader_observations")}
                         & {"a2", "b2", "obs-a1", "obs-b1"},
                         {"a2", "b2", "obs-a1", "obs-b1"})
        # the epoch-1 confirmation cannot open the gate for the new active epoch 3
        self.command("receive", source="pod-data", revision=2, files={"label.txt": "green"})
        self.grant("st3", "omit-optional")
        self.stage("c4", 3, (2, 2, 1), "st3")
        self.grant("p4", "publish")
        self.publish("c4", 3, "p4", want="visibility_gate_pending")
        # a round missing an original reader or checked path cannot authorize epoch 4
        self.gate_trial("short", 3, sessions=("reader-a",), want="gate_requires_two_readers")
        self.gate_trial("narrow", 3, paths=GATE_PATHS[:2], want="gate_paths_changed")
        self.confirm("gate-e3", 3, (("reader-a", "a3"), ("reader-b", "b3")))
        fourth = self.publish("c4", 3, "p4")
        self.assertEqual(fourth["epoch"], 4)
        self.verified()

    def test_generation_attested_rule_waits_despite_continuously_equivalent_bytes(self):
        self.bootstrap_gate()
        # epoch 2 changes source revisions but keeps identical bytes and absence states
        self.command("receive", source="policy", revision=2, files={"format.txt": "alpha"})
        self.command("receive", source="pod-data", revision=2, files={"label.txt": "blue"})
        self.grant("st2", "omit-optional")
        self.stage("c2", 1, (2, 2, 1), "st2")
        self.grant("p2", "publish")
        self.publish("c2", 1, "p2")
        # no epoch-2 observations exist; submit the authorized epoch-3 candidate
        self.command("receive", source="pod-data", revision=3, files={"label.txt": "teal"})
        self.grant("st3", "omit-optional")
        self.stage("c3", 2, (2, 3, 1), "st3")
        self.grant("p3", "publish")
        # Rule B: epoch-1 evidence cannot certify epoch 2, so the release keeps waiting
        self.publish("c3", 2, "p3", want="visibility_gate_pending")
        self.confirm("gate-e2", 2, (("reader-a", "a2"), ("reader-b", "b2")))
        third = self.publish("c3", 2, "p3")
        self.assertEqual(third["epoch"], 3)
        self.verified()
