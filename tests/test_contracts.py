from volumevis.demo import VOLUME

from .test_vertical import VolumeCase


class ContractTests(VolumeCase):
    def test_source_receipt_is_monotonic_and_immutable(self):
        self.establish()
        self.receive("policy", 3, {"format.txt": "updated"})
        self.receive("policy", 2, {"format.txt": "late"}, "late_source_revision")
        prior = self.receive("policy", 1, {"format.txt": "old"})
        self.assertTrue(prior["duplicate"])
        self.assertEqual(prior["highwater"], 3)
        self.receive("policy", 3, {"format.txt": "conflict"}, "revision_conflict")
        self.command("withdraw", "revision_conflict", source="policy", revision=3)
        self.command("withdraw", source="policy", revision=4)
        self.receive("policy", 3, {"format.txt": "updated"})
        self.assertEqual(next(row for row in self.project("sources") if row["source"] == "policy")["highwater"], 4)
        self.grant("unavailable", "carry-optional")
        self.stage("none", revisions=(4, 1, 1), grant="unavailable", want="required_source_unavailable")
        self.receive("policy", 5, {"format.txt": "restored"})
        self.stage("restored", revisions=(5, 1, 1), grant="unavailable")
        self.verified()

    def test_portable_namespace_rejects_escape_and_aliases(self):
        self.establish()
        for path in ("/etc", "../x", "a/../x", "a/a:b", "p\\q", "NUL.txt", "aux.txt", "x.", "a//b", "A/a"):
            with self.subTest(path=path):
                self.receive("policy", 2, {path: "synthetic"}, "invalid_asset_path")
        self.receive("policy", 2, {"x": "parent", "x/y": "child"}, "path_collision")
        self.receive("policy", 2, {"dir/safe.txt": "合法"})
        self.verified()

    def test_staged_cut_checks_complete_vector_and_cas(self):
        self.bootstrap()
        self.grant("try-stage", "omit-optional")
        fields = dict(volume=VOLUME, base=1, candidate="another", grant="try-stage")
        self.command("stage", "incomplete_source_vector", vector={"policy": 1}, **fields)
        self.command("stage", "source_cut_stale", vector={"policy": 0, "pod-data": 1, "theme": 1}, **fields)
        self.stage("another", 1, grant="try-stage")
        self.advance()
        self.grant("try-publish", "publish")
        self.publish("another", 1, "try-publish", "publication_base_changed")
        self.publish("another", 2, "try-publish", "candidate_base_changed")
        self.assertEqual(next(row for row in self.project("grants") if row["grant_id"] == "try-publish")["used_by"], None)
        self.verified()

    def test_grants_are_role_volume_and_operation_scoped(self):
        self.establish()
        self.command("authorize", "wrong_authority", volume=VOLUME, grant="one", kind="pinned", issuer="reader-owner")
        self.grant("one", "pinned")
        self.stage("wrong", grant="one", want="grant_scope_mismatch")
        self.command("begin-reader", "no_active_epoch", volume=VOLUME, session="too-early", grant="one")
        self.command("define-volume", volume="other", bindings=[{"source": "policy", "prefix": "", "optional": False}])
        self.command("stage", "grant_scope_mismatch", volume="other", base=0, candidate="other", grant="one",
                     vector={"policy": 1})
        self.verified()

    def test_pinned_idle_session_alone_protects_an_epoch(self):
        self.bootstrap()
        self.reader("idle", "pinned")
        self.advance()
        blocked = self.command("retire", "epoch_in_use", volume=VOLUME, epoch=1)
        self.assertEqual(blocked["sessions"], ["idle"])
        self.assertEqual(blocked["handles"], [])
        self.command("end-reader", session="idle")
        self.command("retire", volume=VOLUME, epoch=1)
        self.command("read-bundle", "reader_closed", session="idle", paths=["settings/format.txt"], observation="after")
        self.verified()
