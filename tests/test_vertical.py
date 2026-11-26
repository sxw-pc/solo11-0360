from volumevis.demo import BINDINGS, VOLUME, run_demo
from volumevis.authority import ISSUERS
from volumevis.filesystem import local_volume

from .support import Ledger, run, ACTIONS


class VolumeCase(Ledger):
    def establish(self):
        for binding, kind in zip(BINDINGS, ("config-map", "downward-data", "synthetic-asset"), strict=True):
            self.command("define-source", source=binding["source"], kind=kind)
        self.command("define-volume", volume=VOLUME, bindings=BINDINGS)
        self.receive("policy", 1, {"format.txt": "old"})
        self.receive("pod-data", 1, {"label.txt": "blue"})
        self.receive("theme", 1, {"banner.txt": "dots"})

    def receive(self, source, revision, files, want=None):
        return self.command("receive", want, source=source, revision=revision, files=files)

    def grant(self, grant, kind):
        return self.command("authorize", volume=VOLUME, grant=grant, kind=kind, issuer=ISSUERS[kind])

    def stage(self, candidate, base=0, revisions=(1, 1, 1), grant="stage-one", want=None):
        return self.command("stage", want, volume=VOLUME, candidate=candidate, base=base, grant=grant,
                            vector=dict(zip(("policy", "pod-data", "theme"), revisions, strict=True)))

    def publish(self, candidate, base=0, grant="publish-one", want=None):
        return self.command("publish", want, volume=VOLUME, candidate=candidate, base=base, grant=grant)

    def bootstrap(self):
        self.establish()
        self.grant("stage-one", "omit-optional")
        self.stage("first")
        self.grant("publish-one", "publish")
        self.publish("first")

    def advance(self):
        self.receive("policy", 2, {"format.txt": "new"})
        self.command("withdraw", source="theme", revision=2)
        self.grant("stage-two", "omit-optional")
        self.stage("next", 1, (2, 1, 2), "stage-two")
        self.grant("publish-two", "publish")
        self.publish("next", 1, "publish-two")

    def reader(self, session, mode):
        self.grant(session + "-grant", mode)
        return self.command("begin-reader", volume=VOLUME, session=session, grant=session + "-grant")


class VisibilityTests(VolumeCase):
    def test_stale_cut_recovery_changes_fresh_bundle_without_changing_held_handle(self):
        cursor = 0
        # The fixture itself verifies the resulting projections below. Allow the explicit
        # failure commands here so their ordinals are not part of the scenario contract.
        def call(action, **payload):
            nonlocal cursor
            cursor += 1
            return run(self.db, ACTIONS, action, f"walk-{cursor}", payload)

        result = run_demo(call)
        self.assertEqual(result["missing"]["code"], "required_source_unavailable")
        self.assertEqual(result["stale"]["code"], "candidate_source_changed")
        held = result["old_handle"]["evidence"]
        self.assertEqual((held["opened"]["text"], held["fresh"]["text"]), ("alpha", "beta"))
        self.assertEqual(result["pinned"]["read_epoch"], 1)
        self.assertEqual(result["followed"]["read_epoch"], 2)
        self.assertIsNone(result["followed"]["evidence"]["assets/banner.txt"])
        self.assertEqual(result["followed"]["evidence"]["pod/label.txt"]["text"], "blue")
        self.assertEqual(result["restored"]["evidence"]["assets/banner.txt"]["text"], "circles")
        self.assertEqual(result["restored"]["active_epoch"], 3)
        self.assertEqual(result["rollback"]["rollback_origin"], 1)
        self.assertEqual(result["blocked"]["handles"], ["open-settings"])
        self.assertEqual(result["blocked"]["sessions"], ["exporter"])
        self.assertEqual(result["retired"]["decision"], "retired")
        self.verified()

    def test_withdrawal_and_release_allow_reclamation_without_reusing_epoch(self):
        self.bootstrap()
        self.reader("only-follower", "follow")
        self.command("open-file", session="only-follower", handle="fd", path="assets/banner.txt")
        self.advance()
        read = self.command("read-open", observation="withdrawn-file", handle="fd")
        self.assertEqual(read["evidence"]["opened"]["text"], "dots")
        self.assertIsNone(read["evidence"]["fresh"])
        self.assertEqual(read["evidence"]["fresh_epoch"], 2)
        self.command("end-reader", "reader_has_open_handles", session="only-follower")
        blocked = self.command("retire", "epoch_in_use", volume=VOLUME, epoch=1)
        self.assertEqual(blocked["sessions"], [])
        self.assertEqual(blocked["handles"], ["fd"])
        self.command("release-file", handle="fd")
        self.command("retire", volume=VOLUME, epoch=1)
        self.command("read-open", "handle_released", observation="bad", handle="fd")
        self.grant("incident", "rollback")
        self.command("rollback", "rollback_target_unavailable", volume=VOLUME, target=1, base=2, grant="incident")
        self.assertEqual({x["epoch"]: x["state"] for x in self.project("volume_epochs")}, {1: "retired", 2: "active"})
        self.verified()

    def test_live_filesystem_descriptor_survives_pointer_swap(self):
        with local_volume() as disk:
            disk.install(1, {"a": b"first", "b": b"left", "remove": b"old"})
            disk.activate(1)
            first_epoch, first = disk.open_current("a")
            with first, disk.open_at(first_epoch, "remove") as removed:
                disk.install(2, {"a": b"second", "b": b"right"})
                self.assertEqual(disk.current(), 1)
                disk.activate(2)
                epoch, current = disk.open_current("a")
                with current:
                    self.assertEqual((first_epoch, first.read(), epoch, current.read()), (1, b"first", 2, b"second"))
                self.assertEqual(removed.read(), b"old")
                self.assertEqual(disk.bundle(["a", "b"])[1]["b"]["text"], "right")
                self.assertEqual(disk.bundle(["a", "b"], 1)[1]["b"]["text"], "left")
                with self.assertRaises(FileNotFoundError):
                    disk.open_current("remove")

    def test_install_file_tree_failure_leaves_active_pointer_unchanged(self):
        with local_volume() as disk:
            disk.install(1, {"a": b"first"})
            disk.activate(1)
            with self.assertRaises(OSError):
                disk.install(2, {"b": b"file", "b/c": b"incompatible"})
            self.assertEqual(disk.bundle(["a"])[1]["a"]["text"], "first")
            disk.install(2, {"b/c": b"recovered"})
            disk.activate(2)
            self.assertEqual(disk.bundle(["b/c"])[1]["b/c"]["text"], "recovered")

    def test_namespace_conflict_restage_does_not_consume_grant(self):
        self.command("define-source", source="left", kind="config-map")
        self.command("define-source", source="right", kind="downward-data")
        self.command("define-volume", volume=VOLUME, bindings=[
            {"source": "left", "prefix": "cfg", "optional": False},
            {"source": "right", "prefix": "cfg/file", "optional": False},
        ])
        self.receive("left", 1, {"file": "left"})
        self.receive("right", 1, {"nested": "right"})
        self.grant("collision", "omit-optional")
        fields = dict(volume=VOLUME, candidate="merged", base=0, grant="collision")
        fail = self.command("stage", "path_collision", **fields, vector={"left": 1, "right": 1})
        self.assertEqual(fail["conflicting_path"], "cfg/file")
        self.assertEqual(self.project("candidates"), [])
        self.receive("left", 2, {"other": "left"})
        fixed = self.command("stage", **fields, vector={"left": 2, "right": 1})
        self.assertEqual(fixed["paths"], ["cfg/file/nested", "cfg/other"])
        self.grant("promote", "publish")
        self.publish("merged", grant="promote")
        self.reader("reader", "follow")
        result = self.command("read-bundle", session="reader", observation="legal", paths=fixed["paths"])
        self.assertEqual({k: v["text"] for k, v in result["evidence"].items()},
                         {"cfg/file/nested": "right", "cfg/other": "left"})
        self.verified()

    def test_concurrent_pointer_replacement_and_bundle_reads_never_mix_epochs(self):
        from concurrent.futures import ThreadPoolExecutor
        from threading import Barrier

        with local_volume() as disk:
            for epoch in (1, 2):
                disk.install(epoch, {"a.txt": f"a{epoch}".encode(), "b.txt": f"b{epoch}".encode()})
            disk.activate(1)
            ready = Barrier(3)

            def reader():
                ready.wait(timeout=5)
                for _ in range(150):
                    epoch, files = disk.bundle(["a.txt", "b.txt"])
                    self.assertEqual(files["a.txt"]["text"], f"a{epoch}")
                    self.assertEqual(files["b.txt"]["text"], f"b{epoch}")

            def writer():
                ready.wait(timeout=5)
                for index in range(150):
                    disk.activate(1 + index % 2)

            with ThreadPoolExecutor(max_workers=3) as pool:
                results = [pool.submit(job) for job in (reader, reader, writer)]
                for result in results:
                    result.result(timeout=15)
            self.assertEqual(disk.current(), 2)
