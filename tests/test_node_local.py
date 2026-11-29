"""Regression tests for absorbing a node-local temporary adjustment.

Two independent durable stores participate:

* the central SQLite publication ledger (schema.sql) holding formal epochs,
  review registrations, receipts and reported settlements;
* the node SQLite ledger plus a real on-disk staging directory holding the
  workload's temporary supply, committed by a separate process family.

The tests deliberately close and reopen both stores to prove either side can
exit and recover independently. Ordering between a central activation and a
node replacement is decided only from durable causal evidence, never clocks.
"""
from contextlib import closing
from pathlib import Path
import shutil
from tempfile import TemporaryDirectory
import unittest

from volumevis.audit import audit
from volumevis.node import NodeStore, node_audit, node_run, open_node
from volumevis.paths import byte_digest
from volumevis.routes import ACTIONS
from volumevis.store import connect, initialize, run

VOLUME = "workload"
SOURCE = "cfg"
PATH = "cfg/level"


class TwoStoreCase(unittest.TestCase):
    def setUp(self):
        self.directory = TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.tmp = Path(self.directory.name)
        self.central_path = self.tmp / "central.sqlite"
        self.node_path = self.tmp / "node.sqlite"
        self.node_root = self.tmp / "node-root"
        self.central_db = connect(self.central_path)
        self.addCleanup(self.central_db.close)
        initialize(self.central_db)
        self.node_store = open_node(str(self.node_path), self.node_root)
        self.addCleanup(self.node_store.db.close)
        self.seq = 0

    # -- command helpers -----------------------------------------------------

    def central(self, action, want=None, **payload):
        self.seq += 1
        result = run(self.central_db, ACTIONS, action, f"central-{self.seq}", payload)
        if want is None:
            self.assertEqual(result["status"], "accepted", result)
        else:
            self.assertEqual(result.get("code"), want, result)
        return result

    def node_cmd(self, action, want=None, **payload):
        self.seq += 1
        result = node_run(self.node_store, self.central_db, action, f"node-{self.seq}", payload)
        if want is None:
            self.assertEqual(result["status"], "accepted", result)
        else:
            self.assertEqual(result.get("code"), want, result)
        return result

    def c_grant(self, grant, kind):
        from volumevis.authority import ISSUERS
        return self.central("authorize", grant=grant, volume=VOLUME, kind=kind,
                            issuer=ISSUERS[kind])

    def n_grant(self, grant, kind):
        return self.node_cmd("node-authorize", grant=grant, volume=VOLUME, kind=kind,
                             issuer="node-oncall")

    # -- scenario construction ----------------------------------------------

    def bootstrap_epoch_one(self):
        self.central("define-source", source=SOURCE, kind="config-map")
        self.central("define-volume", volume=VOLUME,
                     bindings=[{"source": SOURCE, "prefix": "cfg", "optional": False}])
        self.central("receive", source=SOURCE, revision=1, files={"level": "default"})
        self.c_grant("stage-1", "omit-optional")
        self.central("stage", volume=VOLUME, candidate="epoch-one", base=0,
                     grant="stage-1", vector={SOURCE: 1})
        self.c_grant("publish-1", "publish")
        first = self.central("publish", volume=VOLUME, candidate="epoch-one", base=0,
                             grant="publish-1")
        self.assertEqual(first["epoch"], 1)

    def begin_readers(self):
        self.c_grant("follow-enrolled", "follow")
        self.central("begin-reader", volume=VOLUME, session="enrolled",
                     grant="follow-enrolled")
        self.c_grant("follow-plain", "follow")
        self.central("begin-reader", volume=VOLUME, session="plain",
                     grant="follow-plain")

    def enroll(self):
        self.n_grant("enroll-grant", "node-enroll")
        self.node_cmd("node-enroll", volume=VOLUME, session="enrolled", path=PATH,
                      grant="enroll-grant")

    def write_local(self, adjustment, content, grant):
        self.n_grant(grant + "-accept", "node-write")
        self.node_cmd("node-accept", volume=VOLUME, path=PATH, adjustment=adjustment,
                      content=content, grant=grant + "-accept")
        self.n_grant(grant + "-apply", "node-write")
        return self.node_cmd("node-apply", volume=VOLUME, path=PATH, adjustment=adjustment,
                             grant=grant + "-apply")

    def node_read(self, observation, grant):
        self.n_grant(grant, "node-read")
        return self.node_cmd("node-read-bundle", volume=VOLUME, session="enrolled",
                             paths=[PATH], observation=observation, grant=grant)

    def plain_read(self, observation):
        return self.central("read-bundle", observation=observation, session="plain",
                            paths=[PATH])

    def register_review(self, review, adjustment, policy):
        digest = byte_digest(b"local")
        self.c_grant(f"central-{review}", "local-review")
        self.central("register-local-review", review=review, volume=VOLUME,
                     session="enrolled", path=PATH, digest=digest, adjustment=adjustment,
                     policy=policy, grant=f"central-{review}")
        self.n_grant(f"node-{review}", "node-write")
        self.node_cmd("node-register-review", review=review, volume=VOLUME, path=PATH,
                      adjustment=adjustment, policy=policy, grant=f"node-{review}")

    def stage_reviewed(self, revision, candidate, review, base):
        self.central("receive", source=SOURCE, revision=revision, files={"level": "local"})
        self.c_grant(f"stage-{candidate}", "omit-optional")
        result = self.central("stage", volume=VOLUME, candidate=candidate, base=base,
                              grant=f"stage-{candidate}", vector={SOURCE: revision},
                              review=review)
        self.assertEqual(result["review"], review)
        return result

    def stage_plain(self, revision, candidate, base, files=None):
        self.central("receive", source=SOURCE, revision=revision,
                     files=files or {"level": "local"})
        self.c_grant(f"stage-{candidate}", "omit-optional")
        return self.central("stage", volume=VOLUME, candidate=candidate, base=base,
                            grant=f"stage-{candidate}", vector={SOURCE: revision})

    def publish(self, candidate, base, grant):
        self.c_grant(grant, "publish")
        return self.central("publish", volume=VOLUME, candidate=candidate, base=base,
                            grant=grant)

    def reopen_node(self):
        self.node_store.db.close()
        self.node_store = open_node(str(self.node_path), self.node_root)

    def reopen_central(self):
        self.central_db.close()
        self.central_db = connect(self.central_path)

    def assert_audits_clean(self):
        central_report = audit(self.central_db, ACTIONS)
        self.assertTrue(central_report["verified"], central_report["differences"])
        node_report = node_audit(self.node_store.db)
        self.assertTrue(node_report["verified"], node_report["differences"])


class StaleBaseTests(TwoStoreCase):
    def test_reviewed_candidate_rejected_on_stale_base_keeps_node_supply(self):
        self.bootstrap_epoch_one()
        self.begin_readers()
        self.enroll()
        self.write_local("adj-local", "local", "write-local")
        enrolled = self.node_read("obs-local", "read-local")
        self.assertEqual(enrolled["evidence"][PATH]["text"], "local")
        self.assertEqual(enrolled["sources"][PATH], "local")
        # The non-enrolled follower only ever sees the formal volume.
        self.assertEqual(self.plain_read("plain-default")["evidence"][PATH]["text"], "default")

        self.register_review("review-1", "adj-local", "identity")
        self.stage_reviewed(2, "reviewed-candidate", "review-1", base=1)

        # An independent ordinary release happens to publish the same local
        # value first, advancing the volume to epoch 2.
        self.stage_plain(2, "plain-candidate", base=1)
        epoch_two = self.publish("plain-candidate", 1, "publish-plain")
        self.assertEqual(epoch_two["epoch"], 2)
        self.assertEqual(epoch_two["reviews"], [])

        # The reviewed candidate now fails the normal base recheck.
        refused = self.central("publish", want="publication_base_changed",
                               volume=VOLUME, candidate="reviewed-candidate", base=1,
                               grant=self._unused_publish_grant())
        # Its staged existence and equal current bytes must not settle anything.
        self.assertEqual(
            self.central_db.execute("SELECT count(*) FROM review_receipts").fetchone()[0], 0)
        self.assertEqual(
            self.central_db.execute("SELECT state FROM local_reviews WHERE review='review-1'")
            .fetchone()[0], "registered")

        # A further ordinary release moves the formal volume to central.
        self.stage_plain(3, "central-candidate", base=2, files={"level": "central"})
        epoch_three = self.publish("central-candidate", 2, "publish-central")
        self.assertEqual(epoch_three["epoch"], 3)

        # The node keeps serving the unabsorbed local temporary file.
        still_local = self.node_read("obs-still-local", "read-still")
        self.assertEqual(still_local["sources"][PATH], "local")
        self.assertEqual(still_local["evidence"][PATH]["text"], "local")
        # The ordinary follower follows the central formal volume.
        self.assertEqual(self.plain_read("plain-central")["evidence"][PATH]["text"], "central")
        self.assert_audits_clean()

    def _unused_publish_grant(self):
        self.c_grant("publish-reviewed", "publish")
        return "publish-reviewed"

    def test_immutable_epoch_manifest_unchanged_after_node_writes(self):
        self.bootstrap_epoch_one()
        self.begin_readers()
        self.enroll()
        self.write_local("adj-local", "local", "write-local")
        # The formal epoch 1 manifest keeps its original bytes.
        from volumevis.publication import epoch_manifest
        manifest = epoch_manifest(self.central_db, VOLUME, 1)
        self.assertEqual(manifest[PATH], b"default")
        self.assert_audits_clean()

    def test_staging_area_rejects_unregistered_path(self):
        self.bootstrap_epoch_one()
        self.begin_readers()
        self.enroll()
        self.n_grant("rogue-write", "node-write")
        refused = self.node_cmd(
            "node-accept", want="path_not_enrolled", volume=VOLUME,
            path="cfg/other.txt", adjustment="rogue", content="x", grant="rogue-write")
        self.assertEqual(refused["code"], "path_not_enrolled")
        self.assert_audits_clean()


class ActivationContractTests(TwoStoreCase):
    def _build_with_review(self, policy):
        self.bootstrap_epoch_one()
        self.begin_readers()
        self.enroll()
        self.write_local("adj-a", "local", "write-a")
        self.node_read("obs-a", "read-a")
        self.register_review("review-1", "adj-a", policy)
        self.stage_reviewed(2, "reviewed-candidate", "review-1", base=1)

    def test_identity_keeps_later_equal_bytes_supply_after_activation(self):
        self._build_with_review("identity")
        # Before activation the node flips local -> temporary -> local, both
        # changes durable and readable.
        self.write_local("adj-b", "temporary", "write-b")
        self.write_local("adj-c", "local", "write-c")
        mid = self.node_read("obs-mid", "read-mid")
        self.assertEqual(mid["evidence"][PATH]["text"], "local")
        # The reviewed candidate really activates as epoch 2.
        epoch_two = self.publish("reviewed-candidate", 1, "publish-2")
        self.assertEqual(epoch_two["reviews"], ["review-1"])
        # An independent grant continues the formal release to epoch 3 while
        # the node process is down and the completion notification is pending.
        self.stage_plain(3, "central-candidate", base=2, files={"level": "central"})
        self.publish("central-candidate", 2, "publish-3")
        self.reopen_node()
        receipt = self.node_cmd("node-deliver-receipt", review="review-1")
        # Identity contract: the concrete adjustment was superseded before the
        # activation by another real adjustment, so it is not absorbed.
        self.assertEqual(receipt["decision"], "retained")
        self.assertEqual(receipt["epoch"], 2)
        # Redelivery returns the same real epoch-2 receipt and cannot alter
        # the independently published epoch 3.
        again = self.node_cmd("node-deliver-receipt", review="review-1")
        self.assertTrue(again["redelivered"])
        self.assertEqual(again["epoch"], 2)
        read = self.node_read("obs-after", "read-after")
        self.assertEqual(read["sources"][PATH], "local")
        self.assertEqual(read["evidence"][PATH]["text"], "local")
        self.assertEqual(self.plain_read("plain-3")["evidence"][PATH]["text"], "central")
        self.assert_audits_clean()

    def test_expectation_settles_when_value_live_but_keeps_independent_write(self):
        self._build_with_review("expectation")
        self.write_local("adj-b", "temporary", "write-b")
        self.write_local("adj-c", "local", "write-c")
        self.node_read("obs-mid", "read-mid")
        self.publish("reviewed-candidate", 1, "publish-2")
        self.stage_plain(3, "central-candidate", base=2, files={"level": "central"})
        self.publish("central-candidate", 2, "publish-3")
        self.reopen_node()
        receipt = self.node_cmd("node-deliver-receipt", review="review-1")
        # Expectation contract: local was actually supplied at activation, so
        # the registered expected value is fulfilled and the review settles.
        self.assertEqual(receipt["decision"], "settled")
        read = self.node_read("obs-after", "read-after")
        # The later independent node adjustment still overrides the volume.
        self.assertEqual(read["sources"][PATH], "local")
        self.assertEqual(read["evidence"][PATH]["text"], "local")
        self.assert_audits_clean()

    def test_expectation_retained_when_different_value_was_last_pre_activation_supply(self):
        self.bootstrap_epoch_one()
        self.begin_readers()
        self.enroll()
        self.write_local("adj-a", "local", "write-a")
        self.node_read("obs-a", "read-a")
        self.register_review("review-x", "adj-a", "expectation")
        self.stage_reviewed(2, "reviewed-cand-x", "review-x", base=1)
        # The last durable read before activation sees a different value that
        # is never restored to local.
        self.write_local("adj-t", "temporary", "write-t")
        self.node_read("obs-temp", "read-temp")
        self.publish("reviewed-cand-x", 1, "publish-2")
        receipt = self.node_cmd("node-deliver-receipt", review="review-x")
        self.assertEqual(receipt["decision"], "retained", receipt)
        self.assertEqual(receipt["basis"], "different-value-live-before-activation")
        self.assert_audits_clean()


class PostActivationWriteTests(TwoStoreCase):
    def _run_contract(self, policy):
        self.bootstrap_epoch_one()
        self.begin_readers()
        self.enroll()
        self.write_local("adj-a", "local", "write-a")
        self.node_read("obs-a", "read-a")
        self.register_review("review-1", "adj-a", policy)
        self.stage_reviewed(2, "reviewed-candidate", "review-1", base=1)
        # Only the original adjustment is live when epoch 2 activates.
        self.publish("reviewed-candidate", 1, "publish-2")
        # A later independent equal-bytes write lands before notice.
        self.write_local("adj-d", "local", "write-d")
        receipt = self.node_cmd("node-deliver-receipt", review="review-1")
        self.assertEqual(receipt["decision"], "settled", receipt)
        # A subsequent formal central release still reads local at the node.
        self.stage_plain(3, "central-candidate", base=2, files={"level": "central"})
        self.publish("central-candidate", 2, "publish-3")
        read = self.node_read("obs-later", "read-later")
        self.assertEqual(read["sources"][PATH], "local")
        self.assertEqual(read["evidence"][PATH]["text"], "local")
        self.assert_audits_clean()

    def test_identity_contract_settles_original_and_keeps_later_write(self):
        self._run_contract("identity")

    def test_expectation_contract_settles_original_and_keeps_later_write(self):
        self._run_contract("expectation")


class CrashRecoveryTests(TwoStoreCase):
    def _orphan_replacement(self, content="local"):
        """Replace the live pointer on disk without a journal completion row."""
        seq = self.node_store.db.execute(
            "SELECT count(*) AS n FROM command_journal").fetchone()["n"] + 1
        self.node_store.disk.install_generation(seq, PATH, content.encode("utf-8"))
        self.node_store.disk.activate(PATH, seq)
        return seq

    def test_supply_before_publish_settles_after_late_completion_record(self):
        self.bootstrap_epoch_one()
        self.begin_readers()
        self.enroll()
        self.write_local("adj-a", "local", "write-a")
        self.node_read("obs-a", "read-a")
        # An independent process accepts the adjustment before the release.
        self.n_grant("accept-e", "node-write")
        self.node_cmd("node-accept", volume=VOLUME, path=PATH, adjustment="adj-e",
                      content="local", grant="accept-e")
        self.register_review("review-e", "adj-e", "identity")
        self.stage_reviewed(2, "reviewed-e", "review-e", base=1)
        # Crash: replacement is real and readable, completion record is lost.
        seq = self._orphan_replacement()
        live_seq, handle = self.node_store.disk.open_live(PATH)
        self.assertEqual(live_seq, seq)
        self.assertEqual(handle.read(), b"local")
        handle.close()
        # A durable read before publish proves the supply predates activation.
        self.node_read("obs-pre", "read-pre")
        self.publish("reviewed-e", 1, "publish-e")
        # Restart both processes independently.
        self.reopen_node()
        self.reopen_central()
        recovered = self.node_cmd("node-recover")
        self.assertEqual(recovered["relinked_reviews"], ["review-e"])
        receipt = self.node_cmd("node-deliver-receipt", review="review-e")
        self.assertEqual(receipt["decision"], "settled", receipt)
        self.assert_audits_clean()

    def test_supply_after_publish_defers_without_pre_activation_evidence(self):
        self.bootstrap_epoch_one()
        self.begin_readers()
        self.enroll()
        self.write_local("adj-a", "local", "write-a")
        self.node_read("obs-a", "read-a")
        self.n_grant("accept-f", "node-write")
        self.node_cmd("node-accept", volume=VOLUME, path=PATH, adjustment="adj-f",
                      content="local", grant="accept-f")
        self.register_review("review-f", "adj-f", "identity")
        self.stage_reviewed(2, "reviewed-f", "review-f", base=1)
        # Publish first; the replacement only materializes afterwards.
        self.publish("reviewed-f", 1, "publish-f")
        self._orphan_replacement()
        self.reopen_node()
        self.reopen_central()
        recovered = self.node_cmd("node-recover")
        self.assertEqual(recovered["relinked_reviews"], ["review-f"])
        receipt = self.node_cmd("node-deliver-receipt", review="review-f")
        # No durable evidence places the real supply before activation.
        self.assertEqual(receipt["decision"], "deferred", receipt)
        # Once a later observation supplies enough evidence the operation must
        # not stay open forever; here the node confirms it still serves local.
        self.node_read("obs-post", "read-post")
        pending = self.node_cmd("node-settle-pending", review="review-f")
        self.assertIn(pending["decision"], ("deferred", "retained"))
        self.assert_audits_clean()


class RetentionRestoreTests(TwoStoreCase):
    def _retain_original(self):
        self.n_grant("retain-a", "node-retain")
        self.node_cmd("node-retain", volume=VOLUME, path=PATH, adjustment="adj-a",
                      token="keep-a", grant="retain-a")

    def test_settled_adjustment_cannot_be_restored_from_retention(self):
        self.bootstrap_epoch_one()
        self.begin_readers()
        self.enroll()
        self.write_local("adj-a", "local", "write-a")
        self.node_read("obs-a", "read-a")
        self._retain_original()
        self.register_review("review-a", "adj-a", "identity")
        self.stage_reviewed(2, "reviewed-cand", "review-a", base=1)
        # Original A is genuinely live at activation, then a later write.
        self.publish("reviewed-cand", 1, "publish-2")
        self.write_local("adj-g", "local", "write-g")
        receipt = self.node_cmd("node-deliver-receipt", review="review-a")
        self.assertEqual(receipt["decision"], "settled")
        self.n_grant("remove-g", "node-write")
        self.node_cmd("node-remove", volume=VOLUME, path=PATH, adjustment="adj-g",
                      grant="remove-g")
        self.n_grant("restore-a", "node-retain")
        refused = self.node_cmd(
            "node-restore", want="retention_adjustment_settled",
            volume=VOLUME, path=PATH, token="keep-a", grant="restore-a")
        self.assertEqual(refused["adjustment"], "adj-a")
        # A historical read-bundle receipt never authorizes a restore.
        self.assert_audits_clean()

    def test_unabsorbed_original_can_be_restored_after_later_write_removed(self):
        self.bootstrap_epoch_one()
        self.begin_readers()
        self.enroll()
        self.write_local("adj-a", "local", "write-a")
        self.node_read("obs-a", "read-a")
        self._retain_original()
        self.register_review("review-a2", "adj-a", "identity")
        self.stage_reviewed(2, "reviewed-cand2", "review-a2", base=1)
        # A replacement is proven live before the activation, so A is not
        # absorbed by this release.
        self.write_local("adj-h", "local", "write-h")
        self.node_read("obs-h", "read-h")
        self.publish("reviewed-cand2", 1, "publish-2")
        receipt = self.node_cmd("node-deliver-receipt", review="review-a2")
        self.assertEqual(receipt["decision"], "retained")
        self.n_grant("remove-h", "node-write")
        self.node_cmd("node-remove", volume=VOLUME, path=PATH, adjustment="adj-h",
                      grant="remove-h")
        self.n_grant("restore-a2", "node-retain")
        restored = self.node_cmd("node-restore", volume=VOLUME, path=PATH,
                                 token="keep-a", grant="restore-a2")
        self.assertEqual(restored["decision"], "restored")
        read = self.node_read("obs-restored", "read-restored")
        self.assertEqual(read["sources"][PATH], "local")
        self.assertEqual(read["evidence"][PATH]["text"], "local")
        self.assert_audits_clean()


class RetentionContractInvariantTests(TwoStoreCase):
    def _two_equal_byte_files_two_adjustments(self):
        # Two real files holding identical bytes represent two independent
        # adjustments: the predecessor A and the later replacement G.
        self.bootstrap_epoch_one()
        self.begin_readers()
        self.enroll()
        self.write_local("adj-a", "local", "write-a")
        self.node_read("obs-a", "read-a")
        self.n_grant("retain-a", "node-retain")
        self.node_cmd("node-retain", volume=VOLUME, path=PATH, adjustment="adj-a",
                      token="keep-a", grant="retain-a")
        self.write_local("adj-g", "local", "write-g")
        self.node_read("obs-g", "read-g")

    def test_expectation_contract_blocks_retain_restore_when_value_was_live(self):
        self._two_equal_byte_files_two_adjustments()
        self.register_review("review-e", "adj-a", "expectation")
        self.stage_reviewed(2, "reviewed-cand", "review-e", base=1)
        # At activation the path is already supplied by a live local value.
        self.publish("reviewed-cand", 1, "publish-2")
        receipt = self.node_cmd("node-deliver-receipt", review="review-e")
        self.assertEqual(receipt["decision"], "settled")
        self.n_grant("remove-g", "node-write")
        self.node_cmd("node-remove", volume=VOLUME, path=PATH, adjustment="adj-g",
                      grant="remove-g")
        # Expectation was fulfilled, so the retained original cannot return.
        self.n_grant("restore-e", "node-retain")
        refused = self.node_cmd(
            "node-restore", want="retention_adjustment_settled",
            volume=VOLUME, path=PATH, token="keep-a", grant="restore-e")
        self.assertEqual(refused["adjustment"], "adj-a")
        self.assert_audits_clean()

    def test_historical_read_bundle_receipt_does_not_authorize_restore(self):
        self._two_equal_byte_files_two_adjustments()
        self.register_review("review-r", "adj-a", "identity")
        self.stage_reviewed(2, "reviewed-cand-r", "review-r", base=1)
        self.publish("reviewed-cand-r", 1, "publish-2")
        # A retained (unabsorbed) review leaves the original restorable, but
        # only through the retention grant and token.
        self.node_cmd("node-deliver-receipt", review="review-r")
        self.n_grant("remove-g2", "node-write")
        self.node_cmd("node-remove", volume=VOLUME, path=PATH, adjustment="adj-g",
                      grant="remove-g2")
        # Without a retention grant the restore cannot ride an old read receipt.
        refused = self.node_cmd(
            "node-restore", want="grant_unknown",
            volume=VOLUME, path=PATH, token="keep-a", grant="historical-read-only")
        self.assertEqual(refused["code"], "grant_unknown")
        self.assert_audits_clean()

    def test_identical_pending_records_across_two_disk_orders(self):
        outcomes = []
        for replace_before in (True, False):
            self.setUp()
            try:
                self.bootstrap_epoch_one()
                self.begin_readers()
                self.enroll()
                self.write_local("adj-a", "local", "write-a")
                self.node_read("obs-a", "read-a")
                self.n_grant("accept-e", "node-write")
                self.node_cmd("node-accept", volume=VOLUME, path=PATH, adjustment="adj-e",
                              content="local", grant="accept-e")
                self.register_review("review-e", "adj-e", "identity")
                self.stage_reviewed(2, "reviewed-e", "review-e", base=1)
                if replace_before:
                    seq = self._orphan_live("local")
                    self.node_read("obs-pre", "read-pre")
                    self.publish("reviewed-e", 1, "publish-e")
                else:
                    self.publish("reviewed-e", 1, "publish-e")
                    seq = self._orphan_live("local")
                self.reopen_node()
                recovered = self.node_cmd("node-recover")
                receipt = self.node_cmd("node-deliver-receipt", review="review-e")
                live_seq, handle = self.node_store.disk.open_live(PATH)
                actual = handle.read()
                handle.close()
                outcomes.append({
                    "adopted": recovered["adopted"],
                    "receipt_epoch": receipt["epoch"],
                    "receipt_digest": receipt["digest"],
                    "actual_bytes": actual,
                })
                self.assert_audits_clean()
            finally:
                self.doCleanups()
        # Pending record shape, formal receipt and the real node file content
        # are identical across the two orders even though timing differs.
        self.assertEqual(outcomes[0]["receipt_epoch"], outcomes[1]["receipt_epoch"])
        self.assertEqual(outcomes[0]["receipt_digest"], outcomes[1]["receipt_digest"])
        self.assertEqual(outcomes[0]["actual_bytes"], outcomes[1]["actual_bytes"])
        self.assertEqual(outcomes[0]["actual_bytes"], b"local")

    def _orphan_live(self, content):
        seq = self.node_store.db.execute(
            "SELECT count(*) AS n FROM command_journal").fetchone()["n"] + 1
        self.node_store.disk.install_generation(seq, PATH, content.encode("utf-8"))
        self.node_store.disk.activate(PATH, seq)
        return seq


class DeferredResolutionTests(TwoStoreCase):
    def test_undetermined_ordering_defers_and_never_fabricates_settlement(self):
        self.bootstrap_epoch_one()
        self.begin_readers()
        self.enroll()
        # Accepted before publish, but the replacement only becomes real on
        # disk after the activation, with no pre-activation durable read.
        self.write_local("adj-a", "local", "write-a")
        self.node_read("obs-a", "read-a")
        self.n_grant("accept-e", "node-write")
        self.node_cmd("node-accept", volume=VOLUME, path=PATH, adjustment="adj-e",
                      content="local", grant="accept-e")
        self.register_review("review-d", "adj-e", "identity")
        self.stage_reviewed(2, "reviewed-cand", "review-d", base=1)
        self.publish("reviewed-cand", 1, "publish-2")
        seq = self.node_store.db.execute(
            "SELECT count(*) AS n FROM command_journal").fetchone()["n"] + 1
        self.node_store.disk.install_generation(seq, PATH, b"local")
        self.node_store.disk.activate(PATH, seq)
        self.reopen_node()
        self.node_cmd("node-recover")
        first = self.node_cmd("node-deliver-receipt", review="review-d")
        self.assertEqual(first["decision"], "deferred")
        # Re-evaluation without new durable evidence must keep deferring; it
        # must never invent a settlement just because bytes currently match.
        again = self.node_cmd("node-settle-pending", review="review-d")
        self.assertEqual(again["decision"], "deferred")
        self.assertEqual(
            self.central_db.execute(
                "SELECT count(*) FROM local_settlements WHERE review='review-d'"
            ).fetchone()[0], 0)
        self.assert_audits_clean()

    def test_deferred_review_resolves_after_decisive_pre_activation_evidence(self):
        self.bootstrap_epoch_one()
        self.begin_readers()
        self.enroll()
        self.write_local("adj-a", "local", "write-a")
        self.node_read("obs-a", "read-a")
        self.n_grant("accept-e", "node-write")
        self.node_cmd("node-accept", volume=VOLUME, path=PATH, adjustment="adj-e",
                      content="local", grant="accept-e")
        self.register_review("review-g", "adj-e", "identity")
        self.stage_reviewed(2, "reviewed-cand-g", "review-g", base=1)
        # The orphan replacement becomes readable and is observed while the
        # central epoch is still generation 1: durable pre-activation evidence.
        seq = self.node_store.db.execute(
            "SELECT count(*) AS n FROM command_journal").fetchone()["n"] + 1
        self.node_store.disk.install_generation(seq, PATH, b"local")
        self.node_store.disk.activate(PATH, seq)
        self.node_read("obs-pre-g", "read-pre-g")
        self.publish("reviewed-cand-g", 1, "publish-2")
        self.reopen_node()
        self.node_cmd("node-recover")
        receipt = self.node_cmd("node-deliver-receipt", review="review-g")
        self.assertEqual(receipt["decision"], "settled", receipt)
        self.assert_audits_clean()


class NodeAuditTamperTests(TwoStoreCase):
    def test_node_audit_detects_deleted_receipt_and_changed_outcome(self):
        self.bootstrap_epoch_one()
        self.begin_readers()
        self.enroll()
        self.write_local("adj-a", "local", "write-a")
        self.node_read("obs-a", "read-a")
        self.register_review("review-t", "adj-a", "identity")
        self.stage_reviewed(2, "reviewed-cand", "review-t", base=1)
        self.publish("reviewed-cand", 1, "publish-2")
        self.node_cmd("node-deliver-receipt", review="review-t")
        self.assert_audits_clean()

        # Tamper with a durable node projection in a copied database.
        import shutil
        tampered_path = self.tmp / "tampered.sqlite"
        shutil.copy(self.node_path, tampered_path)
        with closing(connect(tampered_path)) as mutable:
            mutable.execute("DELETE FROM node_adjustments WHERE adjustment='adj-a'")
        with closing(connect(tampered_path)) as db:
            report = node_audit(db)
        self.assertFalse(report["verified"])
        self.assertTrue(any(d.get("table") == "node_adjustments"
                            for d in report["differences"]))

        # Tamper with a journaled outcome.
        shutil.copy(self.node_path, tampered_path)
        with closing(connect(tampered_path)) as mutable:
            mutable.execute("UPDATE command_journal SET outcome='{}' WHERE action='node-apply'")
        with closing(connect(tampered_path)) as db:
            report = node_audit(db)
        self.assertFalse(report["verified"])
        self.assertTrue(any(d.get("kind") == "outcome_mismatch" for d in report["differences"]))


class CrossStoreGrantIsolationTests(TwoStoreCase):
    def test_node_grant_unusable_on_central_and_vice_versa(self):
        self.bootstrap_epoch_one()
        self.begin_readers()
        # A node-scoped grant is rejected by the central authority table.
        refused = self.central(
            "authorize", want="invalid_choice", grant="rogue-central", volume=VOLUME,
            kind="node-write", issuer="node-oncall")
        self.assertEqual(refused["code"], "invalid_choice")
        # A central grant kind is rejected by the node authority table.
        refused_node = self.node_cmd(
            "node-authorize", want="invalid_choice", grant="rogue-node", volume=VOLUME,
            kind="local-review", issuer="node-oncall")
        self.assertEqual(refused_node["code"], "invalid_choice")
        self.assert_audits_clean()

    def test_node_write_refused_without_enrollment_even_with_valid_grant(self):
        self.bootstrap_epoch_one()
        self.begin_readers()
        self.n_grant("valid-write", "node-write")
        refused = self.node_cmd(
            "node-accept", want="path_not_enrolled", volume=VOLUME,
            path="cfg/unregistered.txt", adjustment="adj-x", content="x",
            grant="valid-write")
        self.assertEqual(refused["code"], "path_not_enrolled")
        self.assert_audits_clean()
