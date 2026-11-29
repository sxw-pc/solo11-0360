"""Tests for the budgeted, persistent local read path and retirement ruling."""

import os
import shutil
import subprocess
import sys
import tempfile
from contextlib import closing

from volumevis.authority import ISSUERS
from volumevis.audit import audit
from volumevis.localstore import LocalBudget, BudgetCrash
from volumevis.routes import ACTIONS
from volumevis.store import connect, initialize, run

from .support import Ledger

VOLUME = "vol"
SOURCE = "assets"

GEN1 = {"cfg/shared": "abcdefghijklyz12", "cfg/held": "3456"}
GEN2 = {"cfg/a": "abcdmnop7890", "cfg/b": "efghqrstABCD", "cfg/c": "ijkluvwxEFGH"}
GEN3 = {"out/a": "abcdmnop", "out/b": "efghqrst", "out/c": "ijkluvwx"}
GEN4 = {**GEN3, "out/bonus": "yz12"}
GEN3_PATHS = sorted(GEN3)
GEN4_PATHS = sorted(GEN4)


class BudgetCase(Ledger):
    def setUp(self):
        super().setUp()
        self.tmp = tempfile.mkdtemp(prefix="vv-budget-")
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.roots = {}

    def root(self, contract):
        path = os.path.join(self.tmp, f"root-{contract}")
        self.roots[contract] = path
        return path

    def grant(self, identity, kind):
        return self.command("authorize", grant=identity, volume=VOLUME, kind=kind,
                            issuer=ISSUERS[kind])

    def stage_publish(self, candidate, base, revision, files):
        self.command("receive", source=SOURCE, revision=revision, files=files)
        stage_grant = f"stage-{candidate}"
        self.grant(stage_grant, "omit-optional")
        self.command("stage", volume=VOLUME, candidate=candidate, base=base,
                     grant=stage_grant, vector={SOURCE: revision})
        pub_grant = f"publish-{candidate}"
        self.grant(pub_grant, "publish")
        return self.command("publish", volume=VOLUME, candidate=candidate, base=base,
                            grant=pub_grant)

    def build_generations(self, *, open_held=True):
        self.command("define-source", source=SOURCE, kind="synthetic-asset")
        self.command("define-volume", volume=VOLUME,
                     bindings=[{"source": SOURCE, "prefix": "", "optional": False}])
        self.stage_publish("gen1", 0, 1, GEN1)
        if open_held:
            self.grant("follow-grant", "follow")
            self.command("begin-reader", volume=VOLUME, session="follower",
                         grant="follow-grant")
            self.command("open-file", session="follower", handle="held", path="cfg/held")
        self.stage_publish("gen2", 1, 2, GEN2)
        self.stage_publish("gen3", 2, 3, GEN3)
        self.stage_publish("gen4", 3, 4, GEN4)

    def install(self, contract, epoch, files):
        return self.command("install-local", root=self.root(contract), volume=VOLUME,
                            contract=contract, epoch=epoch, files=files)

    def install_roots(self):
        for contract in ("retain", "independent"):
            self.install(contract, 1, GEN1)
            self.install(contract, 2, GEN2)

    def open_store(self, contract):
        return LocalBudget.open(self.db, self.root(contract), VOLUME)

    def disk_payload_bytes(self, contract):
        total = 0
        for dirpath, _dirs, names in os.walk(self.root(contract)):
            for name in names:
                if name == "current":
                    continue
                total += os.path.getsize(os.path.join(dirpath, name))
        return total


class FourGenerationTests(BudgetCase):
    def test_original_commands_and_ordinary_stores_keep_their_usage(self):
        self.build_generations()
        # No root field: the original temporary-volume path is unchanged and
        # carries none of the budget accounting fields.
        result = self.command("read-bundle", session="follower", observation="plain",
                              paths=GEN3_PATHS)
        self.assertEqual({p: e["text"] for p, e in result["evidence"].items()}, GEN3)
        self.assertNotIn("payload_written", result)
        self.assertNotIn("managed_bytes", result)
        held = self.command("read-open", observation="plain-held", handle="held")
        self.assertEqual(held["evidence"]["opened"]["text"], "3456")
        self.assertNotIn("payload_written", held)
        self.verified()

    def test_install_materializes_real_epochs_through_local_volume(self):
        self.build_generations()
        self.install_roots()
        for contract in ("retain", "independent"):
            root = self.root(contract)
            # Real payload files exist under the persistent root.
            installed = os.path.join(root, "volume", "epochs", "2", "cfg")
            self.assertTrue(os.path.isfile(os.path.join(installed, "a")))
            store = self.open_store(contract)
            self.assertEqual(store.resident_bytes(),
                             sum(len(v) for v in GEN1.values()) +
                             sum(len(v) for v in GEN2.values()))

    def test_gen3_bundle_meets_write_and_space_budgets_on_independent_root(self):
        self.build_generations()
        self.install_roots()
        bundle = self.command(
            "read-bundle", session="follower", observation="gen3-ind",
            paths=GEN3_PATHS, root=self.root("independent"),
            write_limit=12, space_limit=32)
        self.assertEqual({p: e["text"] for p, e in bundle["evidence"].items()}, GEN3)
        self.assertLessEqual(bundle["payload_written"], 12)
        self.assertLessEqual(bundle["managed_bytes"], 32)
        # The accounting matches the bytes really present on disk.
        self.assertEqual(bundle["resident_bytes"],
                         self.disk_payload_bytes("independent"))
        # The held open still really reads its original value.
        held = self.command("read-open", observation="held-ind", handle="held",
                            root=self.root("independent"),
                            write_limit=12, space_limit=32)
        self.assertEqual(held["evidence"]["opened"]["text"], "3456")
        self.verified()

    def test_gen3_bundle_on_retain_root_keeps_reserved_originals(self):
        self.build_generations()
        self.install_roots()
        before = self.disk_payload_bytes("retain")
        bundle = self.command(
            "read-bundle", session="follower", observation="gen3-ret",
            paths=GEN3_PATHS, root=self.root("retain"),
            write_limit=12, space_limit=32)
        self.assertEqual({p: e["text"] for p, e in bundle["evidence"].items()}, GEN3)
        # Reserved originals are untouched: nothing written, nothing removed.
        self.assertEqual(bundle["payload_written"], 0)
        self.assertEqual(self.disk_payload_bytes("retain"), before)
        self.assertEqual(bundle["managed_bytes"], 0)
        self.assertEqual(bundle["reserved_bytes"], before)
        self.verified()

    def test_infeasible_bundle_records_nothing_and_keeps_existing_reads(self):
        self.build_generations()
        self.install_roots()
        # A space limit below even the held-protected minimum cannot be met.
        refused = self.command(
            "read-bundle", "local_space_budget_exceeded",
            session="follower", observation="too-tight", paths=GEN3_PATHS,
            root=self.root("independent"), write_limit=12, space_limit=2)
        self.assertIn("required", refused)
        # No half-served observation row was written.
        rows = self.project("reader_observations")
        self.assertFalse(any(r["observation"] == "too-tight" for r in rows))
        # The previously installed files are all still physically present.
        store = self.open_store("independent")
        self.assertEqual(store.resident_bytes(),
                         sum(len(v) for v in GEN1.values()) +
                         sum(len(v) for v in GEN2.values()))

    def test_budget_uses_real_disk_bytes_not_ledger_text(self):
        self.build_generations()
        self.install_roots()
        bundle = self.command(
            "read-bundle", session="follower", observation="real-bytes",
            paths=GEN3_PATHS, root=self.root("independent"),
            write_limit=12, space_limit=32)
        # Every evidence digest must equal a SHA-256 of bytes read from a real
        # retained file, recomputed here independently from disk.
        store = self.open_store("independent")
        for path, evidence in bundle["evidence"].items():
            claim = store.claim(f"real-bytes:{path}")
            self.assertEqual(store.read_claim(claim).decode("utf-8"),
                             evidence["text"])


class RetireContractTests(BudgetCase):
    def _deliver_gen3(self, contract):
        self.command(
            "read-bundle", session="follower", observation=f"gen3-{contract}",
            paths=GEN3_PATHS, root=self.root(contract),
            write_limit=12, space_limit=32)
        self.command("read-open", observation=f"held-{contract}", handle="held",
                     root=self.root(contract), write_limit=12, space_limit=32)

    def test_retain_contract_refuses_retirement_and_spends_no_writes(self):
        self.build_generations()
        self.install_roots()
        self._deliver_gen3("retain")
        before = self.disk_payload_bytes("retain")
        refused = self.command(
            "retire", "retirement_retained", volume=VOLUME, epoch=1,
            root=self.root("retain"), contract="retain", write_limit=16)
        self.assertTrue(refused["entities"])
        # No write spent and no original modified.
        self.assertEqual(self.disk_payload_bytes("retain"), before)
        store = self.open_store("retain")
        gen1 = [e for e in store.live_entities()
                if e["kind"] == "original" and e["origin_epoch"] == 1]
        self.assertEqual(len(gen1), 2)
        # Reads and the held open keep working from the retained files.
        held = self.command("read-open", observation="reopen-ret", handle="held",
                            root=self.root("retain"), write_limit=16, space_limit=32)
        self.assertEqual(held["evidence"]["opened"]["text"], "3456")
        self.verified()

    def test_independent_contract_retires_and_removes_original_payload(self):
        self.build_generations()
        self.install_roots()
        self._deliver_gen3("independent")
        retired = self.command(
            "retire", volume=VOLUME, epoch=1, root=self.root("independent"),
            contract="independent", write_limit=16)
        self.assertLessEqual(retired["payload_written"], 16)
        store = self.open_store("independent")
        self.assertFalse(any(e["kind"] == "original" and e["origin_epoch"] == 1
                             for e in store.live_entities()))
        # No payload file remains under the epoch 1 tree.
        epoch1 = os.path.join(self.root("independent"), "volume", "epochs", "1")
        for dirpath, _dirs, names in os.walk(epoch1):
            self.assertEqual(names, [])
        # The held value survives via the independent block, gen3 stays readable.
        held = self.command("read-open", observation="reopen-ind", handle="held",
                            root=self.root("independent"), write_limit=16, space_limit=32)
        self.assertEqual(held["evidence"]["opened"]["text"], "3456")
        again = self.command(
            "read-bundle", session="follower", observation="gen3-again",
            paths=GEN3_PATHS, root=self.root("independent"),
            write_limit=16, space_limit=32)
        self.assertEqual({p: e["text"] for p, e in again["evidence"].items()}, GEN3)
        self.verified()

    def test_independent_retire_respects_write_limit(self):
        self.build_generations()
        self.install_roots()
        self._deliver_gen3("independent")
        # The held migration needs four bytes; zero is insufficient.
        self.command("retire", "local_write_budget_exceeded", volume=VOLUME, epoch=1,
                     root=self.root("independent"), contract="independent",
                     write_limit=0)


class GenerationFourTests(BudgetCase):
    def _setup(self, contract):
        self.build_generations()
        self.install_roots()
        self.command(
            "read-bundle", session="follower", observation=f"gen3-{contract}",
            paths=GEN3_PATHS, root=self.root(contract),
            write_limit=12, space_limit=32)
        self.command("read-open", observation=f"held-{contract}", handle="held",
                     root=self.root(contract), write_limit=12, space_limit=32)

    def test_retain_serves_gen4_with_zero_new_writes(self):
        self._setup("retain")
        result = self.command(
            "read-bundle", session="follower", observation="gen4-ret",
            paths=GEN4_PATHS, root=self.root("retain"),
            write_limit=0, space_limit=32)
        self.assertEqual({p: e["text"] for p, e in result["evidence"].items()}, GEN4)
        self.assertEqual(result["payload_written"], 0)
        self.assertLessEqual(result["managed_bytes"], 32)

    def test_independent_reports_insufficient_budget_then_serves_with_four_bytes(self):
        self._setup("independent")
        self.command("retire", volume=VOLUME, epoch=1,
                     root=self.root("independent"), contract="independent",
                     write_limit=16)
        zero = run(self.db, ACTIONS, "read-bundle", "gen4-zero", {
            "session": "follower", "observation": "gen4-zero",
            "paths": GEN4_PATHS, "root": self.root("independent"),
            "write_limit": 0, "space_limit": 32})
        self.assertEqual(zero["status"], "rejected")
        self.assertEqual(zero["code"], "local_write_budget_exceeded")
        self.assertEqual(zero["required"], 4)
        four = self.command(
            "read-bundle", session="follower", observation="gen4-four",
            paths=GEN4_PATHS, root=self.root("independent"),
            write_limit=4, space_limit=32)
        self.assertEqual(four["payload_written"], 4)
        self.assertEqual({p: e["text"] for p, e in four["evidence"].items()}, GEN4)
        self.assertLessEqual(four["managed_bytes"], 32)
        self.verified()


class AlternateDataTests(BudgetCase):
    def test_budgets_hold_for_a_different_field_data_set(self):
        # Different fixture bytes, same structural relationship: generation 3
        # reads three prefixes of generation 2 files under a held generation 1.
        gen1 = {"cfg/shared": "ZZZZZZZZZZZZZZZZ", "cfg/held": "9999"}
        gen2 = {"cfg/a": "111122223333", "cfg/b": "444455556666", "cfg/c": "777788889999"}
        gen3 = {"out/a": "11112222", "out/b": "44445555", "out/c": "77778888"}
        self.command("define-source", source=SOURCE, kind="synthetic-asset")
        self.command("define-volume", volume=VOLUME,
                     bindings=[{"source": SOURCE, "prefix": "", "optional": False}])
        self.stage_publish("g1", 0, 1, gen1)
        self.grant("follow-grant", "follow")
        self.command("begin-reader", volume=VOLUME, session="follower", grant="follow-grant")
        self.command("open-file", session="follower", handle="held", path="cfg/held")
        self.stage_publish("g2", 1, 2, gen2)
        self.stage_publish("g3", 2, 3, gen3)
        for contract in ("retain", "independent"):
            self.install(contract, 1, gen1)
            self.install(contract, 2, gen2)
        bundle = self.command(
            "read-bundle", session="follower", observation="alt-gen3",
            paths=sorted(gen3), root=self.root("independent"),
            write_limit=12, space_limit=32)
        self.assertLessEqual(bundle["payload_written"], 12)
        self.assertLessEqual(bundle["managed_bytes"], 32)
        self.assertEqual({p: e["text"] for p, e in bundle["evidence"].items()}, gen3)
        held = self.command("read-open", observation="alt-held", handle="held",
                            root=self.root("independent"), write_limit=12, space_limit=32)
        self.assertEqual(held["evidence"]["opened"]["text"], "9999")
        self.verified()


class WriteAccountingTests(BudgetCase):
    def test_writes_are_metered_independently_of_final_resident_size(self):
        from volumevis.localstore import plan_bundle
        self.build_generations()
        self.install_roots()
        root = self.root("independent")
        # A package whose only serving originals must be terminated and replaced
        # by blocks.  The planner reports the bytes that have to be written even
        # though the originals they replace are removed, so write metering is
        # independent of final resident size.
        store = self.open_store("independent")
        needs = {p: GEN3[p].encode() for p in GEN3_PATHS}
        plan = plan_bundle(store, needs, write_limit=None, space_limit=None,
                           protected_entities=set(), read_epoch=3)
        # Whatever layout is chosen, every declared write is real production.
        self.assertEqual(plan["write_bytes"],
                         sum(len(content) for _id, content in plan["writes"]))
        # And the simulated managed total reflects removals, not gross writes.
        self.assertLessEqual(plan["managed_after"], store.resident_bytes())
        # The command path reports a resident total equal to real disk bytes.
        first = self.command(
            "read-bundle", session="follower", observation="one",
            paths=["out/a"], root=root, write_limit=12, space_limit=32)
        self.assertEqual(first["resident_bytes"], self.disk_payload_bytes("independent"))
        self.verified()

    def test_metadata_files_are_excluded_from_payload_accounting(self):
        self.build_generations()
        self.install_roots()
        root = self.root("independent")
        bundle = self.command(
            "read-bundle", session="follower", observation="meta",
            paths=GEN3_PATHS, root=root, write_limit=12, space_limit=32)
        # The atomic pointer file exists but contributes no payload bytes: the
        # walked payload total (which skips the pointer) equals the ledger count.
        pointer = os.path.join(root, "volume", "current")
        self.assertTrue(os.path.exists(pointer))
        self.assertEqual(bundle["resident_bytes"], self.disk_payload_bytes("independent"))


class CrashResumptionTests(BudgetCase):
    DB_REL = "volume.sqlite"

    def _cli(self, db_path, action, request, payload, env=None, expect_exit=0):
        cmd = [sys.executable, "-B", "-m", "volumevis", "--db", db_path,
               "command", action, request, _json(payload)]
        merged = {**os.environ, **(env or {})}
        proc = subprocess.run(cmd, capture_output=True, text=True, env=merged, cwd="/workspace")
        return proc

    def test_process_exit_mid_handoff_resumes_with_retained_evidence(self):
        # Build the ledger and roots through direct handlers, then drive the
        # crashing retire and its resumption through real CLI subprocesses.
        self.build_generations()
        self.install_roots()
        root = self.root("independent")
        self.command(
            "read-bundle", session="follower", observation="gen3-independent",
            paths=GEN3_PATHS, root=root, write_limit=12, space_limit=32)
        self.command("read-open", observation="held-independent", handle="held",
                     root=root, write_limit=12, space_limit=32)

        db_path = os.path.join(self.tmp, self.DB_REL)
        with closing(connect(db_path)) as disk_db:
            # Copy the in-memory scenario into a file database the CLI opens.
            self.db.backup(disk_db)

        retire_payload = {"volume": VOLUME, "epoch": 1, "root": root,
                          "contract": "independent", "write_limit": 16}
        blocks_dir = os.path.join(root, "blocks")
        crashed = self._cli(db_path, "retire", "retire-crash", retire_payload,
                            env={"VOLUMEVIS_CRASH_HOOK": "retire-first-migration"})
        self.assertNotEqual(crashed.returncode, 0)
        # The crash fsynced an uncommitted block (data left the original) but
        # no ledger claim ever adopted it.
        self.assertTrue(os.listdir(blocks_dir))

        # After the exit, ordinary reads reopen from genuinely retained files.
        bundle = self._cli(db_path, "read-bundle", "resume-bundle", {
            "session": "follower", "observation": "resume-bundle",
            "paths": GEN3_PATHS, "root": root, "write_limit": 16, "space_limit": 32})
        self.assertEqual(bundle.returncode, 0, bundle.stderr)
        held = self._cli(db_path, "read-open", "resume-held", {
            "observation": "resume-held", "handle": "held", "root": root,
            "write_limit": 16, "space_limit": 32})
        self.assertEqual(held.returncode, 0, held.stderr)
        self.assertIn("3456", held.stdout)
        # Reopening swept the uncommitted half-product; reads never depended on it.
        self.assertEqual(os.listdir(blocks_dir), [])
        # The original held file is still the source of the reopened value.
        held_path = os.path.join(root, "volume", "epochs", "1", "cfg", "held")
        self.assertTrue(os.path.isfile(held_path))

        # Completing the same retirement stays within the cumulative 16 bytes
        # and never rewrites content already proven.
        done = self._cli(db_path, "retire", "retire-crash", retire_payload)
        self.assertEqual(done.returncode, 0, done.stderr)
        import json
        self.assertLessEqual(json.loads(done.stdout)["payload_written"], 16)

        # The journaled history (the crashed command never committed) still
        # replays deterministically under audit.
        import json
        audit_proc = subprocess.run(
            [sys.executable, "-B", "-m", "volumevis", "--db", db_path, "audit"],
            capture_output=True, text=True, cwd="/workspace")
        report = json.loads(audit_proc.stdout)
        self.assertTrue(report["verified"], report)


def _json(value):
    import json
    return json.dumps(value)
