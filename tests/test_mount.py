"""Real persistent mount roots: publication supply, incident rollback and recovery.

The supply boundary under test is the atomic pointer replacement inside the
registered mount root. Until that replacement succeeds the ledger keeps the
previous active epoch and no supply receipt exists; once it succeeds the
mounted files are the committed supply even if the original process dies
before handing back its receipt.
"""

from contextlib import closing
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest

from volumevis.authority import ISSUERS
from volumevis.filesystem import MOUNTS, MountFault
from volumevis.paths import fingerprint
from volumevis.store import connect, initialize, run

from .support import ACTIONS, Ledger, audit, snapshot

VOLUME = "projector"
BINDINGS = [{"source": "config", "prefix": "cfg", "optional": False}]
OLD = {"mode.txt": "old", "notice.txt": "keep"}
NEW = {"mode.txt": "new"}


class MountCase(Ledger):
    def setUp(self):
        super().setUp()
        self.directory = TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = str(Path(self.directory.name) / "mount")
        self._build_volume()

    def _build_volume(self):
        self.command("define-source", source="config", kind="config-map")
        self.command("define-volume", volume=VOLUME, bindings=BINDINGS)
        self.command("register-mount", volume=VOLUME, root=self.root)
        self.receive(1, OLD)
        self.grant("stage-1", "omit-optional")
        self.command("stage", volume=VOLUME, candidate="gen-one", base=0, grant="stage-1",
                     vector={"config": 1})
        self.grant("release-1", "publish")
        self.command("publish", volume=VOLUME, candidate="gen-one", base=0, grant="release-1")

    def tearDown(self):
        for owner in MOUNTS.owners.values():
            for descriptor in list(owner.leases.values()):
                if not descriptor.closed:
                    descriptor.close()
        MOUNTS.reset()
        super().tearDown()

    def receive(self, revision, files):
        return self.command("receive", source="config", revision=revision, files=files)

    def grant(self, grant, kind):
        existing = self.db.execute("SELECT 1 FROM grants WHERE grant_id=?", (grant,)).fetchone()
        if existing is None:
            self.command("authorize", volume=VOLUME, grant=grant, kind=kind,
                         issuer=ISSUERS[kind])
        return grant

    def stage_two(self, candidate="gen-two", grant="stage-2"):
        existing = self.db.execute("SELECT 1 FROM candidates WHERE candidate=?", (candidate,)).fetchone()
        if existing is None:
            self.receive(2, NEW)
            self.grant(grant, "omit-optional")
            self.command("stage", volume=VOLUME, candidate=candidate, base=1, grant=grant,
                         vector={"config": 2})

    def publish_two(self, request="pub-2", grant="release-2"):
        self.grant(grant, "publish")
        try:
            return run(self.db, ACTIONS, "publish", request,
                       {"volume": VOLUME, "candidate": "gen-two", "base": 1, "grant": grant})
        except MountFault as fault:
            # Inside one process the fault raises; the CLI renders this same result dict.
            return fault.result()

    def reader(self, session, mode):
        self.grant(session + "-grant", mode)
        return self.command("begin-reader", volume=VOLUME, session=session, grant=session + "-grant")

    def bundle(self, session, observation, paths=("cfg/mode.txt", "cfg/notice.txt")):
        return self.command("read-bundle", session=session, observation=observation, paths=list(paths))

    def mount(self):
        return MOUNTS.owner(self.root)

    def on_disk(self, epoch, path):
        return (Path(self.root) / "epochs" / str(epoch) / path).read_text(encoding="utf-8")

    def journal_requests(self):
        return {row["request"] for row in self.db.execute("SELECT request FROM command_journal")}

    def rollback(self, request, base, target=1, grant="incident"):
        return run(self.db, ACTIONS, "rollback", request,
                   {"volume": VOLUME, "base": base, "target": target, "grant": grant})

    def grant_state(self, grant):
        return self.db.execute("SELECT used_by FROM grants WHERE grant_id=?", (grant,)).fetchone()[0]


class MountedSupplyTests(MountCase):
    def test_first_generation_is_served_from_one_persistent_root_with_held_evidence(self):
        self.reader("watcher", "follow")
        self.command("open-file", session="watcher", handle="held", path="cfg/notice.txt")
        view = self.bundle("watcher", "view-1")
        self.assertEqual(view["read_epoch"], 1)
        # The caller sees the live pointer; only the durable root identity is journaled.
        self.assertEqual(view["mount"], {"root": self.root, "pointer_epoch": 1})
        self.assertEqual(view["evidence"]["cfg/mode.txt"]["text"], "old")
        self.assertEqual(view["evidence"]["cfg/notice.txt"]["text"], "keep")
        # The served files physically live under the registered root, nowhere else.
        self.assertEqual(self.on_disk(1, "cfg/notice.txt"), "keep")
        self.assertTrue(self.verified())

    def test_failed_pointer_replacement_leaves_generation_one_served_and_no_receipt(self):
        self.reader("follower", "follow")
        self.command("open-file", session="follower", handle="held", path="cfg/notice.txt")
        self.stage_two()
        MOUNTS.arm_pointer_fault(self.root)
        receipt = self.publish_two()

        # The replacement failure is an operational error, not a normal publication receipt.
        self.assertEqual(receipt["status"], "error")
        self.assertEqual(receipt["error"], "mount_pointer_fault")
        self.assertEqual(receipt["attempted_epoch"], 2)
        self.assertEqual(receipt["pointer_epoch"], 1)
        self.assertNotIn("pub-2", self.journal_requests())
        self.assertIsNone(self.grant_state("release-2"))
        self.assertEqual(
            {row["epoch"]: row["state"] for row in self.project("volume_epochs")}, {1: "active"})
        # Generation one remains a recorded supply; the failed gen-two attempt recorded nothing.
        self.assertEqual([row["epoch"] for row in self.project("mount_supplies")], [1])
        # The complete generation-two tree is already prepared on disk, but never mixed in.
        self.assertEqual(self.on_disk(2, "cfg/mode.txt"), "new")
        self.assertFalse((Path(self.root) / "epochs" / "2" / "cfg" / "notice.txt").exists())

        # Every read through the same mount still resolves one coherent generation one.
        view = self.bundle("follower", "still-one")
        self.assertEqual(view["read_epoch"], 1)
        self.assertEqual(view["mount"]["root"], self.root)
        self.assertEqual(self.mount().pointer_epoch(), 1)
        self.assertEqual(view["evidence"]["cfg/mode.txt"]["text"], "old")
        self.assertEqual(view["evidence"]["cfg/notice.txt"]["text"], "keep")
        held = self.command("read-open", observation="held-still-one", handle="held")
        self.assertEqual(held["evidence"]["opened"]["text"], "keep")
        self.assertEqual(held["evidence"]["fresh"]["text"], "keep")

        # The same original request is retried unchanged after the retryable I/O fault.
        MOUNTS.arm_pointer_fault(self.root)
        retry = self.publish_two()
        self.assertEqual(retry["status"], "error")
        success = self.publish_two()
        self.assertEqual(success["status"], "accepted")
        self.assertEqual((success["epoch"], success["mount"]["pointer_epoch"]), (2, 2))
        after = self.bundle("follower", "now-two")
        self.assertEqual(after["evidence"]["cfg/mode.txt"]["text"], "new")
        self.assertIsNone(after["evidence"]["cfg/notice.txt"])
        # The descriptor opened before the switch retains its original generation-one bytes.
        retained = self.command("read-open", observation="held-after-switch", handle="held")
        self.assertEqual(retained["evidence"]["opened"]["text"], "keep")
        self.assertIsNone(retained["evidence"]["fresh"])
        self.assertEqual(self.grant_state("release-2"), f"{VOLUME}/2")
        self.assertTrue(self.verified())

    def test_rollback_without_a_real_supply_is_refused_and_keeps_both_authorities(self):
        self.reader("follower", "follow")
        self.stage_two()
        MOUNTS.arm_pointer_fault(self.root)
        failed = self.publish_two()
        self.assertEqual(failed["error"], "mount_pointer_fault")

        # Incident authority requests the same original rollback from gen 2 back to gen 1.
        self.grant("incident", "rollback")
        refused = self.rollback("rollback-original", base=2)
        self.assertEqual(refused["status"], "rejected")
        self.assertEqual(refused["code"], "publication_base_changed")
        self.assertEqual((refused["active"], refused["base"]), (1, 2))
        # No supply switched, so the rollback basis never existed; both grants remain usable.
        self.assertIsNone(self.grant_state("incident"))
        self.assertIsNone(self.grant_state("release-2"))
        self.assertEqual(self.bundle("follower", "follower-during-incident")["read_epoch"], 1)

        # After the pointer really switches, replaying that exact rollback stays refused...
        self.publish_two()
        replay = self.rollback("rollback-original", base=2)
        self.assertEqual(replay["code"], "publication_base_changed")
        # ...and a fresh rollback request can genuinely restore the served generation one.
        restored = self.rollback("rollback-fresh", base=2)
        self.assertEqual(restored["status"], "accepted")
        self.assertEqual(restored["epoch"], 3)
        self.assertEqual(restored["rollback_origin"], 1)
        self.assertEqual(self.mount().pointer_epoch(), 3)
        view = self.bundle("follower", "back-to-old")
        self.assertEqual((view["read_epoch"], view["active_epoch"]), (3, 3))
        self.assertEqual(view["evidence"]["cfg/mode.txt"]["text"], "old")
        self.assertEqual(view["evidence"]["cfg/notice.txt"]["text"], "keep")
        self.assertEqual(
            {row["epoch"]: row["decision"] for row in self.project("mount_supplies")},
            {1: "publish", 2: "publish", 3: "rollback"})
        self.assertTrue(self.verified())

    def test_successful_rollback_fences_a_late_repair_from_the_old_process(self):
        self.reader("follower", "follow")
        self.stage_two()
        self.publish_two()
        self.assertEqual(self.bundle("follower", "on-two")["evidence"]["cfg/mode.txt"]["text"], "new")
        self.grant("incident", "rollback")
        restored = self.rollback("rollback-real", base=2)
        self.assertEqual((restored["epoch"], self.mount().pointer_epoch()), (3, 3))

        # The superseded process's late repair must never drag the pointer back to gen 2.
        with self.assertRaises(OSError) as caught:
            self.mount().activate(2, MOUNTS)
        self.assertEqual(caught.exception.code, "mount_supply_fenced")
        self.assertEqual(caught.exception.details["pointer_epoch"], 3)
        self.assertEqual(self.mount().pointer_epoch(), 3)
        self.assertEqual(self.bundle("follower", "still-restored")["evidence"]["cfg/mode.txt"]["text"],
                         "old")
        self.assertTrue(self.verified())

    def test_late_publish_retry_is_refused_when_the_source_advanced_without_supply(self):
        self.stage_two()
        MOUNTS.arm_pointer_fault(self.root)
        self.assertEqual(self.publish_two()["error"], "mount_pointer_fault")

        # The source moves on while no generation-two supply ever formed.
        self.receive(3, {"mode.txt": "third"})
        stale = self.publish_two()
        self.assertEqual(stale["status"], "rejected")
        self.assertEqual(stale["code"], "candidate_source_changed")
        self.assertEqual((stale["staged"], stale["current"]), (2, 3))
        # The prepared gen-two directory must not become evidence for the new revision.
        with self.assertRaises(OSError) as caught:
            self.mount().prepare(2, {"cfg/mode.txt": b"third"},
                                 fingerprint([("cfg/mode.txt", "third")]))
        self.assertEqual(caught.exception.code, "mount_preparation_stale")

        # The operator quarantines the stale tree, then a fresh candidate delivers revision 3.
        stale_digest = self.mount().digest_of(2)
        held = self.mount().quarantine_epoch(2, stale_digest)
        self.assertTrue(Path(held).is_dir())
        self.assertFalse((Path(self.root) / "epochs" / "2").exists())
        self.grant("stage-3", "omit-optional")
        self.command("stage", volume=VOLUME, candidate="gen-three", base=1, grant="stage-3",
                     vector={"config": 3})
        self.grant("release-3", "publish")
        third = self.command("publish", volume=VOLUME, candidate="gen-three", base=1,
                             grant="release-3")
        self.assertEqual(third["status"], "accepted")
        self.assertEqual(self.mount().pointer_epoch(), 2)
        self.reader("late-reader", "follow")
        view = self.bundle("late-reader", "third-view")
        self.assertEqual(view["evidence"]["cfg/mode.txt"]["text"], "third")
        self.assertTrue(self.verified())

    def test_replaced_pointer_survives_receipt_loss_and_redelivery_is_idempotent(self):
        self.reader("follower", "follow")
        self.stage_two()
        # The pointer replacement succeeds durably; the original process then dies.
        MOUNTS.arm_switch_crash(self.root)
        lost = self.publish_two()
        self.assertEqual(lost["status"], "error")
        self.assertEqual(lost["error"], "mount_receipt_lost")
        self.assertEqual(lost["switched_epoch"], 2)
        self.assertNotIn("pub-2", self.journal_requests())
        self.assertEqual(self.mount().pointer_epoch(), 2)
        # A new reader opening the same real root already finds complete gen-two files
        # through the live pointer, while the ledger still anchors journaled evidence to gen 1.
        self.reader("arrival", "follow")
        early = self.bundle("arrival", "arrival-before-receipt")
        self.assertEqual((early["read_epoch"], early["active_epoch"]), (1, 1))
        self.assertEqual(early["mount"]["root"], self.root)
        self.assertEqual(self.mount().pointer_epoch(), 2)
        self.assertEqual(early["evidence"]["cfg/mode.txt"]["text"], "old")
        self.assertEqual(early["evidence"]["cfg/notice.txt"]["text"], "keep")
        # The live pointer itself genuinely serves the complete generation two.
        pointer_epoch, live = self.mount().bundle(["cfg/mode.txt", "cfg/notice.txt"])
        self.assertEqual(pointer_epoch, 2)
        self.assertEqual(live["cfg/mode.txt"]["text"], "new")
        self.assertIsNone(live["cfg/notice.txt"])

        # Revision 3 arrives; redelivery of the original request must still complete gen 2.
        self.receive(3, {"mode.txt": "third"})
        recovered = self.publish_two()
        self.assertEqual(recovered["status"], "accepted")
        self.assertTrue(recovered["recovered"])
        self.assertEqual((recovered["epoch"], recovered["mount"]["pointer_epoch"]), (2, 2))
        redelivered = self.publish_two()
        self.assertEqual(redelivered["status"], "accepted")
        self.assertEqual(redelivered["epoch"], 2)
        states = {row["epoch"]: row["state"] for row in self.project("volume_epochs")}
        self.assertEqual(states, {1: "superseded", 2: "active"})

        # The next stage starts from the actually served generation two, not from zero.
        self.grant("stage-3", "omit-optional")
        staged = self.command("stage", volume=VOLUME, candidate="gen-three", base=2, grant="stage-3",
                              vector={"config": 3})
        self.assertEqual(staged["base"], 2)
        self.assertEqual(self.grant_state("release-2"), f"{VOLUME}/2")
        supply = self.project("mount_supplies")
        self.assertEqual([(row["epoch"], row["switched"], row["receipt"]) for row in supply],
                         [(1, 1, 1), (2, 1, 1)])
        self.assertTrue(self.verified())

    def test_no_supply_after_failed_replacement_treats_redelivery_as_an_expired_candidate(self):
        # Mirrors the no-supply branch of the receipt-loss contract.
        self.stage_two()
        MOUNTS.arm_pointer_fault(self.root)
        self.assertEqual(self.publish_two()["error"], "mount_pointer_fault")
        self.receive(3, {"mode.txt": "third"})
        stale = self.publish_two()
        self.assertEqual(stale["code"], "candidate_source_changed")
        self.assertEqual(self.mount().pointer_epoch(), 1)
        self.assertTrue(self.verified())


class SubprocessMountTests(unittest.TestCase):
    """The mount root must survive across real CLI processes, not just in-memory calls."""

    def setUp(self):
        self.work = TemporaryDirectory()
        self.addCleanup(self.work.cleanup)
        self.base = Path(self.work.name)
        self.db = str(self.base / "volume.sqlite")
        self.root = str(self.base / "real-mount")

    def cli(self, action, request, payload, fault=None):
        env = dict(os.environ)
        env.pop("VOLUMEVIS_FAULT_KIND", None)
        env.pop("VOLUMEVIS_FAULT_ROOT", None)
        if fault is not None:
            env["VOLUMEVIS_FAULT_KIND"] = fault
            env["VOLUMEVIS_FAULT_ROOT"] = self.root
        completed = subprocess.run(
            [sys.executable, "-B", "-m", "volumevis", "--db", self.db, "command", action, request,
             json.dumps(payload)],
            cwd=Path(__file__).resolve().parents[1], capture_output=True, text=True, env=env, check=False)
        if not completed.stdout.strip():
            raise AssertionError(f"empty stdout for {action} {request}: rc={completed.returncode} "
                                 f"stderr={completed.stderr}")
        result = json.loads(completed.stdout)
        return completed.returncode, result

    def test_cross_process_publish_failure_retry_rollback_and_crash_recovery(self):
        code, _ = self.cli("define-source", "r1", {"source": "config", "kind": "config-map"})
        self.assertEqual(code, 0)
        self.cli("define-volume", "r2", {"volume": VOLUME, "bindings": BINDINGS})
        self.cli("register-mount", "r3", {"volume": VOLUME, "root": self.root})
        self.cli("receive", "r4", {"source": "config", "revision": 1, "files": OLD})
        self.cli("authorize", "r5", {"volume": VOLUME, "grant": "g1", "kind": "omit-optional",
                                     "issuer": ISSUERS["omit-optional"]})
        self.cli("stage", "r6", {"volume": VOLUME, "candidate": "gen-one", "base": 0, "grant": "g1",
                                 "vector": {"config": 1}})
        self.cli("authorize", "r7", {"volume": VOLUME, "grant": "p1", "kind": "publish",
                                     "issuer": ISSUERS["publish"]})
        code, first = self.cli("publish", "r8",
                               {"volume": VOLUME, "candidate": "gen-one", "base": 0, "grant": "p1"})
        self.assertEqual(code, 0)
        self.assertEqual((Path(self.root) / "current").read_text().strip(), "1")

        self.cli("receive", "r9", {"source": "config", "revision": 2, "files": NEW})
        self.cli("authorize", "r10", {"volume": VOLUME, "grant": "g2", "kind": "omit-optional",
                                      "issuer": ISSUERS["omit-optional"]})
        self.cli("stage", "r11", {"volume": VOLUME, "candidate": "gen-two", "base": 1, "grant": "g2",
                                  "vector": {"config": 2}})
        self.cli("authorize", "r12", {"volume": VOLUME, "grant": "p2", "kind": "publish",
                                      "issuer": ISSUERS["publish"]})
        publish_payload = {"volume": VOLUME, "candidate": "gen-two", "base": 1, "grant": "p2"}
        code, failed = self.cli("publish", "r13", publish_payload, fault="pointer")
        self.assertEqual(code, 1)
        self.assertEqual(failed["error"], "mount_pointer_fault")
        self.assertEqual((Path(self.root) / "current").read_text().strip(), "1")
        self.assertTrue((Path(self.root) / "epochs" / "2" / "cfg" / "mode.txt").is_file())

        code, recovered = self.cli("publish", "r13", publish_payload)
        self.assertEqual(code, 0)
        self.assertEqual(recovered["epoch"], 2)
        self.assertEqual((Path(self.root) / "current").read_text().strip(), "2")

        self.cli("authorize", "r14", {"volume": VOLUME, "grant": "rb", "kind": "rollback",
                                      "issuer": ISSUERS["rollback"]})
        code, rolled = self.cli("rollback", "r15",
                                {"volume": VOLUME, "base": 2, "target": 1, "grant": "rb"})
        self.assertEqual(code, 0)
        self.assertEqual(rolled["epoch"], 3)
        self.assertEqual((Path(self.root) / "current").read_text().strip(), "3")
        self.assertEqual((Path(self.root) / "epochs" / "3" / "cfg" / "notice.txt").read_text(), "keep")

        # A second process loses its receipt only after the pointer replacement landed.
        self.cli("receive", "r16", {"source": "config", "revision": 3, "files": {"mode.txt": "third"}})
        self.cli("authorize", "r17", {"volume": VOLUME, "grant": "g3", "kind": "omit-optional",
                                      "issuer": ISSUERS["omit-optional"]})
        self.cli("stage", "r18", {"volume": VOLUME, "candidate": "gen-three", "base": 3, "grant": "g3",
                                  "vector": {"config": 3}})
        self.cli("authorize", "r19", {"volume": VOLUME, "grant": "p3", "kind": "publish",
                                      "issuer": ISSUERS["publish"]})
        payload3 = {"volume": VOLUME, "candidate": "gen-three", "base": 3, "grant": "p3"}
        code, crashed = self.cli("publish", "r20", payload3, fault="crash")
        self.assertEqual(code, 1)
        self.assertEqual(crashed["error"], "mount_receipt_lost")
        self.assertEqual((Path(self.root) / "current").read_text().strip(), "4")
        code, redelivered = self.cli("publish", "r20", payload3)
        self.assertEqual(code, 0)
        self.assertTrue(redelivered["recovered"])

        with closing(connect(self.db, readonly=True)) as db:
            report = audit(db, ACTIONS)
        self.assertTrue(report["verified"], report)
        snap = snapshot
        with closing(connect(self.db, readonly=True)) as db:
            mounts = snapshot(db, "volume_mounts")["volume_mounts"]
        self.assertEqual(mounts, [{"root": self.root, "volume": VOLUME}])

    def test_register_mount_rejects_duplicate_volume_and_shared_root(self):
        self.cli("define-source", "q1", {"source": "config", "kind": "config-map"})
        self.cli("define-volume", "q2", {"volume": VOLUME, "bindings": BINDINGS})
        code, ok = self.cli("register-mount", "q3", {"volume": VOLUME, "root": self.root})
        self.assertEqual(code, 0)
        code, duplicate = self.cli("register-mount", "q4", {"volume": VOLUME, "root": self.root})
        self.assertEqual((code, duplicate["code"]), (2, "mount_exists"))
        self.cli("define-volume", "q5", {"volume": "other", "bindings": BINDINGS})
        code, shared = self.cli("register-mount", "q6", {"volume": "other", "root": self.root})
        self.assertEqual((code, shared["code"]), (2, "mount_root_in_use"))
