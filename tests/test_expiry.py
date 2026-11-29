import json
import os
import sqlite3
import subprocess
import sys
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from volumevis.audit import audit, snapshot
from volumevis.custody import Custodian
from volumevis.expiry import digest_text
from volumevis.routes import ACTIONS
from volumevis.store import connect, initialize, run

MODE_TEXT = "mode-one-secret"
HINT_TEXT = "hint-one-secret"
UNIQUE_TEXT = "unique-expiry-sample-zxqv"
OTHER_MODE_TEXT = "foreign-cfg-mode-bytes"

VOLUME = "app-volume"
OTHER_VOLUME = "sibling-volume"
SOURCE = "config"
OTHER_SOURCE = "neighbor"


class Context:
    fault = None

    def __init__(self, custodian):
        self.custodian = custodian


class ExpireCase(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db_path = Path(self.tmp.name) / "ledger.sqlite"
        self.custody_path = Path(self.tmp.name) / "custody.sqlite"
        self.db = connect(self.db_path)
        self.addCleanup(self.db.close)
        initialize(self.db)
        self.custodian = Custodian(self.custody_path)
        self.addCleanup(self.custodian.close)
        self.number = 0

    def command(self, action, want=None, **payload):
        self.number += 1
        request = f"step-{self.number}"
        result = run(self.db, ACTIONS, action, request, payload, context=Context(self.custodian))
        if want is None:
            self.assertEqual(result["status"], "accepted", result)
        else:
            self.assertEqual(result.get("code"), want, result)
        return result, request

    def call(self, action, request, payload, want=None, fault=None):
        context = Context(self.custodian)
        context.fault = fault
        result = run(self.db, ACTIONS, action, request, payload, context=context)
        if want is not None:
            self.assertEqual(result.get("code"), want, result)
        return result

    def project(self, name):
        return snapshot(self.db, name)[name]

    def audit_report(self, authorized=True, custodian=None):
        return audit(self.db, ACTIONS,
                     custodian=self.custodian if custodian is None else custodian,
                     custody_authorized=authorized)

    def build_scenario(self, *, retire=True, keep_reader=False):
        self.command("define-source", source=SOURCE, kind="config-map")
        self.command("define-source", source=OTHER_SOURCE, kind="config-map")
        self.command("define-volume", volume=VOLUME, bindings=[
            {"source": SOURCE, "prefix": "cfg", "optional": False}])
        self.command("define-volume", volume=OTHER_VOLUME, bindings=[
            {"source": OTHER_SOURCE, "prefix": "", "optional": False}])
        receive_one, receive_request = self.command(
            "receive", source=SOURCE, revision=1,
            files={"mode": MODE_TEXT, "hint": HINT_TEXT, "sample": UNIQUE_TEXT})
        self.command("receive", source=OTHER_SOURCE, revision=1, files={"mode": OTHER_MODE_TEXT})
        self.command("authorize", grant="g-stage-one", volume=VOLUME, kind="omit-optional",
                     issuer="config-steward")
        self.command("stage", volume=VOLUME, candidate="gen-one", base=0, grant="g-stage-one",
                     vector={SOURCE: 1})
        self.command("authorize", grant="g-pub-one", volume=VOLUME, kind="publish",
                     issuer="release-controller")
        self.command("publish", volume=VOLUME, candidate="gen-one", base=0, grant="g-pub-one")
        self.command("authorize", grant="g-reader", volume=VOLUME, kind="pinned",
                     issuer="consistency-owner")
        _, reader_request = self.command("begin-reader", volume=VOLUME, session="reader-one",
                                         grant="g-reader")
        _, open_request = self.command("open-file", session="reader-one", handle="handle-one",
                                       path="cfg/mode")
        _, read_open_request = self.command("read-open", observation="handle-read",
                                            handle="handle-one")
        _, bundle_request = self.command(
            "read-bundle", session="reader-one", observation="bundle-one",
            paths=["cfg/mode", "cfg/hint", "cfg/sample"])
        # The source moves on; generation 2 is published and generation 1 becomes superseded.
        self.command("receive", source=SOURCE, revision=2,
                     files={"mode": "mode-two", "hint": "hint-two", "sample": "sample-two"})
        self.command("authorize", grant="g-stage-two", volume=VOLUME, kind="omit-optional",
                     issuer="config-steward")
        self.command("stage", volume=VOLUME, candidate="gen-two", base=1, grant="g-stage-two",
                     vector={SOURCE: 2})
        self.command("authorize", grant="g-pub-two", volume=VOLUME, kind="publish",
                     issuer="release-controller")
        self.command("publish", volume=VOLUME, candidate="gen-two", base=1, grant="g-pub-two")
        if keep_reader:
            return {"receive": receive_request, "bundle": bundle_request,
                    "rollback": None, "reader": reader_request,
                    "open_file": open_request, "read_open": read_open_request}
        self.command("release-file", handle="handle-one")
        self.command("end-reader", session="reader-one")
        if retire:
            self.command("retire", volume=VOLUME, epoch=1)
        # A late rollback arriving after retirement is refused. The refusal fact is
        # historical evidence that expiry must preserve.
        self.command("authorize", grant="g-rollback", volume=VOLUME, kind="rollback",
                     issuer="incident-controller")
        _, rollback_request = self.command("rollback", "rollback_target_unavailable",
                                           volume=VOLUME, base=2, target=1, grant="g-rollback")
        return {"receive": receive_request, "bundle": bundle_request,
                "rollback": rollback_request, "reader": reader_request,
                "open_file": open_request, "read_open": read_open_request}

    def build_sibling(self):
        # The independent sibling source legally serves the same bytes as cfg/hint at cfg/mode.
        self.command("authorize", grant="g-stage-sib", volume=OTHER_VOLUME, kind="omit-optional",
                     issuer="config-steward")
        self.command("stage", volume=OTHER_VOLUME, candidate="sib-one", base=0,
                     grant="g-stage-sib", vector={OTHER_SOURCE: 1})
        self.command("authorize", grant="g-pub-sib", volume=OTHER_VOLUME, kind="publish",
                     issuer="release-controller")
        self.command("publish", volume=OTHER_VOLUME, candidate="sib-one", base=0,
                     grant="g-pub-sib")
        self.command("authorize", grant="g-reader-sib", volume=OTHER_VOLUME, kind="follow",
                     issuer="reader-owner")
        _, request = self.command("begin-reader", volume=OTHER_VOLUME, session="sib-reader",
                                  grant="g-reader-sib")
        _, bundle = self.command("read-bundle", session="sib-reader",
                                 observation="sib-bundle", paths=["mode"])
        return bundle


class ExpireFlowTests(ExpireCase):
    def test_full_expiry_redacts_online_originals_but_keeps_history(self):
        ids = self.build_scenario()
        sibling_bundle = self.build_sibling()
        # Reader closed and epoch retired above; the head revision 2 is untouched.
        result = self.call("expire", "expire-request",
                           {"expiration": "exp-one", "source": SOURCE, "revision": 1})
        self.assertEqual(result["state"], "expired")
        self.assertEqual(result["purged"]["source_files"], 3)
        self.assertGreater(result["purged"]["requests"], 0)

        # Source rows, watermark, generations, grants and refusals remain.
        versions = {row["revision"]: row for row in self.project("source_versions")
                    if row["source"] == SOURCE}
        self.assertEqual(versions[1]["digest"], result["digest"])
        self.assertEqual({e["epoch"]: e["state"] for e in self.project("volume_epochs")
                          if e["volume"] == VOLUME}, {1: "retired", 2: "active"})
        rollback = self.db.execute(
            "SELECT outcome FROM command_journal WHERE request=?", (ids["rollback"],)).fetchone()
        self.assertEqual(json.loads(rollback["outcome"])["code"], "rollback_target_unavailable")
        grant = next(row for row in self.project("grants") if row["grant_id"] == "g-pub-one")
        self.assertIsNotNone(grant["used_by"])

        # No expired byte sequence remains in the ledger. Identical bytes retained by the
        # independent sibling source must survive, proving expiry is not text-global.
        raw = self.db_path.read_bytes()
        for text in (MODE_TEXT, HINT_TEXT, UNIQUE_TEXT):
            self.assertNotIn(text.encode("utf-8"), raw)
        self.assertIn(OTHER_MODE_TEXT.encode("utf-8"), raw)

        # The original read-bundle redelivery returns identifiable history, not the bytes.
        replay = self.call("read-bundle", ids["bundle"],
                           {"observation": "bundle-one", "session": "reader-one",
                            "paths": ["cfg/mode", "cfg/hint", "cfg/sample"]})
        self.assertEqual(replay["read_epoch"], 1)
        self.assertTrue(replay["evidence"]["cfg/hint"]["expired"])
        self.assertEqual(replay["evidence"]["cfg/hint"]["text"], f"expired:{digest_text(HINT_TEXT)}")
        self.assertNotIn(HINT_TEXT, json.dumps(replay))

        # Same request id with different input cannot occupy or re-execute as generation 2.
        conflict = run(self.db, ACTIONS, "read-bundle", ids["bundle"],
                       {"observation": "bundle-one", "session": "reader-one",
                        "paths": ["cfg/mode"]}, context=Context(self.custodian))
        self.assertEqual(conflict["code"], "request_conflict")
        direct = self.project("reader_observations")
        self.assertEqual(len([r for r in direct if r["observation"] == "bundle-one"]), 1)
        self.assertEqual(next(r for r in direct if r["observation"] == "bundle-one")["read_epoch"], 1)

        # The original receive redelivery replays its exact historical receipt; the request
        # payload's original bytes now exist only as digest markers and cannot be restored.
        receive_replay = self.call("receive", ids["receive"],
                                   {"source": SOURCE, "revision": 1,
                                    "files": {"mode": MODE_TEXT, "hint": HINT_TEXT,
                                              "sample": UNIQUE_TEXT}})
        self.assertEqual(receive_replay["status"], "accepted")
        self.assertEqual(receive_replay["revision"], 1)
        self.assertEqual(receive_replay["digest"],
                         next(v for v in self.project("source_versions")
                              if v["source"] == SOURCE and v["revision"] == 1)["digest"])
        stored = self.db.execute(
            "SELECT payload FROM command_journal WHERE request=?", (ids["receive"],)).fetchone()
        redacted_files = json.loads(stored["payload"])["files"]
        self.assertEqual(set(redacted_files), {"mode", "hint", "sample"})
        expected_markers = {name: f"expired:{digest_text(text)}" for name, text in (
            ("mode", MODE_TEXT), ("hint", HINT_TEXT), ("sample", UNIQUE_TEXT))}
        self.assertEqual(redacted_files, expected_markers)
        # A different payload under the same request id is still a conflict, not a re-execution.
        clash = run(self.db, ACTIONS, "receive", ids["receive"],
                    {"source": SOURCE, "revision": 1, "files": {"mode": "different"}},
                    context=Context(self.custodian))
        self.assertEqual(clash["code"], "request_conflict")

        # A brand-new request re-delivering revision 1 takes the immutable idempotent path:
        # it cannot restore purged bytes, and a conflicting payload is still rejected.
        redeliver = run(self.db, ACTIONS, "receive", "post-expiry-redeliver",
                        {"source": SOURCE, "revision": 1,
                         "files": {"mode": MODE_TEXT, "hint": HINT_TEXT, "sample": UNIQUE_TEXT}},
                        context=Context(self.custodian))
        self.assertTrue(redeliver["duplicate"])
        nulls = self.db.execute(
            "SELECT count(*) FROM source_files WHERE source=? AND revision=1 AND content IS NULL",
            (SOURCE,)).fetchone()[0]
        self.assertEqual(nulls, 3)
        payload_conflict = run(self.db, ACTIONS, "receive", "post-expiry-conflict",
                               {"source": SOURCE, "revision": 1, "files": {"mode": "changed"}},
                               context=Context(self.custodian))
        self.assertEqual(payload_conflict["code"], "revision_conflict")

        # The rejected late rollback still carries its refusal fact.
        refusal = self.call("rollback", ids["rollback"],
                            {"volume": VOLUME, "base": 2, "target": 1, "grant": "g-rollback"})
        self.assertEqual(refusal["code"], "rollback_target_unavailable")

        # Handle-based read receipts (open-file, read-open) also return expired markers.
        open_replay = self.call("open-file", ids["open_file"],
                                {"session": "reader-one", "handle": "handle-one", "path": "cfg/mode"})
        self.assertTrue(open_replay["file"]["expired"])
        self.assertEqual(open_replay["file"]["text"], f"expired:{digest_text(MODE_TEXT)}")
        read_open_replay = self.call("read-open", ids["read_open"],
                                     {"observation": "handle-read", "handle": "handle-one"})
        self.assertTrue(read_open_replay["evidence"]["opened"]["expired"])
        self.assertNotIn(MODE_TEXT, json.dumps(read_open_replay))
        # The observation projection itself no longer carries the bytes either.
        observation_row = next(r for r in self.project("reader_observations")
                               if r["observation"] == "handle-read")
        self.assertNotIn(MODE_TEXT, observation_row["evidence"])

        # The sibling volume still serves the real identical bytes.
        sibling_replay = self.call("read-bundle", sibling_bundle,
                                   {"session": "sib-reader", "observation": "sib-bundle",
                                    "paths": ["mode"]})
        self.assertEqual(sibling_replay["evidence"]["mode"]["text"], OTHER_MODE_TEXT)
        self.assertNotIn("expired", json.dumps(sibling_replay["evidence"]))
        # A brand-new read on the untouched sibling volume works without custody authority.
        fresh_sibling, _ = self.command("read-bundle", session="sib-reader",
                                        observation="sib-fresh", paths=["mode"])
        self.assertEqual(fresh_sibling["evidence"]["mode"]["text"], OTHER_MODE_TEXT)

        # Expiration state is queryable as a business projection.
        expiration = next(row for row in self.project("expirations") if row["expiration"] == "exp-one")
        self.assertEqual(expiration["state"], "expired")
        self.assertEqual(expiration["source"], SOURCE)
        self.assertEqual(len(self.project("expiry_inventory")), expiration["record_count"])

        # Exhaustive sweep: no system-managed online table cell still holds an original byte
        # sequence, while the independent sibling's identical bytes remain online.
        def all_cells():
            for table in snapshot(self.db, "all"):
                for record in self.project(table):
                    for value in record.values():
                        if isinstance(value, str):
                            yield value
        online_text = "\u0000".join(all_cells())
        for text in (MODE_TEXT, HINT_TEXT, UNIQUE_TEXT):
            self.assertNotIn(text, online_text)
        self.assertIn(OTHER_MODE_TEXT, online_text)
        # Markers are digest-only and never embed the original text.
        self.assertTrue(all("expired:" in cell for cell in online_text.split("\u0000")
                            if cell.startswith("expired:")))

    def test_audit_replays_originals_with_custody_and_refuses_without_it(self):
        self.build_scenario()
        self.build_sibling()
        self.call("expire", "expire-request",
                  {"expiration": "exp-one", "source": SOURCE, "revision": 1})

        authorized = self.audit_report(authorized=True)
        self.assertTrue(authorized["verified"], authorized)
        self.assertTrue(authorized["replay_complete"], authorized)
        self.assertEqual(authorized["findings"], [])

        # Custodian process unreachable: structural checks only, never a precise replay.
        offline = Custodian(self.custody_path, available=False)
        self.addCleanup(offline.close)
        structural = self.audit_report(authorized=True, custodian=offline)
        self.assertTrue(structural["verified"], structural)
        self.assertFalse(structural["replay_complete"])
        self.assertTrue(any(f["kind"] == "custody_replay_unavailable" for f in structural["findings"]))

        # No authorization: online reads and redelivery never borrow custody authority.
        unauthorized = self.audit_report(authorized=False)
        self.assertTrue(unauthorized["verified"])
        self.assertFalse(unauthorized["replay_complete"])

    def test_divergent_ledger_cannot_borrow_a_same_text_custody_copy(self):
        self.build_scenario()
        self.call("expire", "expire-request",
                  {"expiration": "exp-one", "source": SOURCE, "revision": 1})
        good_report = self.audit_report()
        self.assertTrue(good_report["verified"], good_report)

        # A second, independently initialized ledger with identical originals, receipts and
        # read evidence - but its projection wrongly marks a spent publish grant available.
        other_db_path = Path(self.tmp.name) / "other.sqlite"
        other_custody_path = Path(self.tmp.name) / "other-custody.sqlite"
        with closing(connect(other_db_path)) as other_db:
            initialize(other_db)
            other_custodian = Custodian(other_custody_path)
            other = ExpireCase()
            other.db = other_db
            other.custodian = other_custodian
            other.number = 0
            other.tmp = self.tmp
            other.build_scenario()
            other_db.execute("UPDATE grants SET used_by=NULL WHERE grant_id='g-pub-one'")
            # Its own legitimate expiry/custody exists, holding the same original bytes.
            other.call("expire", "expire-request",
                       {"expiration": "exp-one", "source": SOURCE, "revision": 1})
            report = audit(other_db, ACTIONS, custodian=other_custodian, custody_authorized=True)
            self.assertFalse(report["verified"])
            self.assertFalse(report["replay_complete"])
            self.assertTrue(any(d["kind"] == "projection_mismatch" and d["table"] == "grants"
                                for d in report["differences"]))
            # The good ledger's custody copy cannot validate the other node, even though the
            # packages contain byte-identical originals.
            entry = next(r for r in snapshot(other_db, "expirations")["expirations"])
            foreign_package = self.custodian.retrieve(entry["custody_token"])
            self.assertIsNone(foreign_package)
            own_node = next(r for r in snapshot(other_db, "ledger_identity")["ledger_identity"])["node_id"]
            good_node = next(r for r in snapshot(self.db, "ledger_identity")["ledger_identity"])["node_id"]
            self.assertNotEqual(own_node, good_node)
            other_custodian.close()

    def test_structural_audit_fails_on_grant_misrecorded_as_unused(self):
        self.build_scenario()
        self.call("expire", "expire-request",
                  {"expiration": "exp-one", "source": SOURCE, "revision": 1})
        clean = self.audit_report(authorized=False)
        self.assertTrue(clean["verified"], clean)
        self.assertFalse(clean["replay_complete"])
        self.db.execute("UPDATE grants SET used_by=NULL WHERE grant_id='g-pub-one'")
        structural = self.audit_report(authorized=False)
        self.assertFalse(structural["verified"])
        self.assertFalse(structural["replay_complete"])
        self.assertTrue(any(d["kind"] == "grant_invariant_violation" and d["grant"] == "g-pub-one"
                            for d in structural["differences"]))
        # The same corruption is also fatal under authorized original-byte replay.
        authorized = self.audit_report(authorized=True)
        self.assertFalse(authorized["verified"])
        self.assertFalse(authorized["replay_complete"])

    def test_eligibility_blocks_head_revision_staged_candidate_and_live_epoch(self):
        self.build_scenario(retire=False, keep_reader=True)
        self.call("expire", "head-request",
                  {"expiration": "exp-head", "source": SOURCE, "revision": 2},
                  want="expiry_revision_still_head")
        self.call("expire", "busy-request",
                  {"expiration": "exp-busy", "source": SOURCE, "revision": 1},
                  want="expiry_material_in_use")
        self.command("release-file", handle="handle-one")
        self.command("end-reader", session="reader-one")
        # The epoch is superseded but not yet retired: rollback rights still protect it.
        self.call("expire", "superseded-request",
                  {"expiration": "exp-sup", "source": SOURCE, "revision": 1},
                  want="expiry_material_in_use")
        self.command("retire", volume=VOLUME, epoch=1)
        result = self.call("expire", "ok-request",
                           {"expiration": "exp-ok", "source": SOURCE, "revision": 1})
        self.assertEqual(result["state"], "expired")
        # A second expiry of the same coordinates is a journaled refusal, not another purge.
        again = self.call("expire", "dup-request",
                          {"expiration": "exp-again", "source": SOURCE, "revision": 1})
        self.assertEqual(again["code"], "expiration_exists")
        self.assertEqual(len(self.project("expirations")), 1)


    def test_other_volume_active_epoch_keeps_shared_revision_protected(self):
        self.command("define-source", source=SOURCE, kind="config-map")
        for volume in ("vol-a", "vol-b"):
            self.command("define-volume", volume=volume, bindings=[
                {"source": SOURCE, "prefix": volume, "optional": False}])
        self.command("receive", source=SOURCE, revision=1, files={"f": MODE_TEXT})
        for volume in ("vol-a", "vol-b"):
            self.command("authorize", grant=f"stage-{volume}", volume=volume, kind="omit-optional",
                         issuer="config-steward")
            self.command("stage", volume=volume, candidate=f"c-{volume}", base=0,
                         grant=f"stage-{volume}", vector={SOURCE: 1})
            self.command("authorize", grant=f"pub-{volume}", volume=volume, kind="publish",
                         issuer="release-controller")
            self.command("publish", volume=volume, candidate=f"c-{volume}", base=0,
                         grant=f"pub-{volume}")
        self.command("receive", source=SOURCE, revision=2, files={"f": "next"})
        # Only vol-a advances and retires; vol-b still serves revision 1 from an active epoch.
        self.command("authorize", grant="stage-a-2", volume="vol-a", kind="omit-optional",
                     issuer="config-steward")
        self.command("stage", volume="vol-a", candidate="c-a-2", base=1,
                     grant="stage-a-2", vector={SOURCE: 2})
        self.command("authorize", grant="pub-a-2", volume="vol-a", kind="publish",
                     issuer="release-controller")
        self.command("publish", volume="vol-a", candidate="c-a-2", base=1, grant="pub-a-2")
        self.command("retire", volume="vol-a", epoch=1)
        blocked = self.call("expire", "shared-request",
                            {"expiration": "exp-shared", "source": SOURCE, "revision": 1},
                            want="expiry_material_in_use")
        self.assertEqual(blocked["epochs"], [{"volume": "vol-b", "epoch": 1, "state": "active"}])


class ExpireCrashTests(ExpireCase):
    def _finish_and_check_new_publication(self):
        result = self.call("expire", "expire-request",
                           {"expiration": "exp-one", "source": SOURCE, "revision": 1})
        self.assertEqual(result["state"], "expired")
        raw = self.db_path.read_bytes()
        for text in (MODE_TEXT, HINT_TEXT, UNIQUE_TEXT):
            self.assertNotIn(text.encode("utf-8"), raw)
        # A legal new ordinary publication still follows the original business rules.
        self.command("receive", source=SOURCE, revision=3,
                     files={"mode": "mode-three", "hint": "hint-three", "sample": "sample-three"})
        self.command("authorize", grant="g-stage-three", volume=VOLUME, kind="omit-optional",
                     issuer="config-steward")
        self.command("stage", volume=VOLUME, candidate="gen-three", base=2,
                     grant="g-stage-three", vector={SOURCE: 3})
        self.command("authorize", grant="g-pub-three", volume=VOLUME, kind="publish",
                     issuer="release-controller")
        published, _ = self.command("publish", volume=VOLUME, candidate="gen-three",
                                    base=2, grant="g-pub-three")
        self.assertEqual(published["epoch"], 3)
        report = self.audit_report()
        self.assertTrue(report["verified"], report)
        self.assertTrue(report["replay_complete"], report)

    def test_exit_after_registration_leaves_resumable_unexpired_state(self):
        self.build_scenario()
        with self.assertRaises(RuntimeError):
            self.call("expire", "expire-request",
                      {"expiration": "exp-one", "source": SOURCE, "revision": 1},
                      fault="after_register")
        row = next(r for r in self.project("expirations"))
        self.assertEqual(row["state"], "registered")
        self.assertIn(MODE_TEXT.encode("utf-8"), self.db_path.read_bytes())
        self._finish_and_check_new_publication()

    def test_exit_after_handoff_keeps_online_originals_until_purge_commits(self):
        self.build_scenario()
        with self.assertRaises(RuntimeError):
            self.call("expire", "expire-request",
                      {"expiration": "exp-one", "source": SOURCE, "revision": 1},
                      fault="after_handoff")
        row = next(r for r in self.project("expirations"))
        self.assertEqual(row["state"], "delivered")
        # Delivery has happened, but the online ledger still holds the originals.
        self.assertIn(MODE_TEXT.encode("utf-8"), self.db_path.read_bytes())
        self._finish_and_check_new_publication()

    def test_exit_after_purge_is_terminal_and_cannot_restore_online_bytes(self):
        self.build_scenario()
        with self.assertRaises(RuntimeError):
            self.call("expire", "expire-request",
                      {"expiration": "exp-one", "source": SOURCE, "revision": 1},
                      fault="after_purge")
        row = next(r for r in self.project("expirations"))
        self.assertEqual(row["state"], "expired")
        raw = self.db_path.read_bytes()
        for text in (MODE_TEXT, HINT_TEXT, UNIQUE_TEXT):
            self.assertNotIn(text.encode("utf-8"), raw)
        # Resuming returns the same completion receipt; nothing is re-executed or restored.
        receipt = self.call("expire", "expire-request",
                            {"expiration": "exp-one", "source": SOURCE, "revision": 1})
        self.assertEqual(receipt["decision"], "expired")
        self.assertNotIn(MODE_TEXT.encode("utf-8"), self.db_path.read_bytes())
        self._finish_and_check_new_publication()

    def test_custodian_offline_leaves_registration_recoverable(self):
        self.build_scenario()
        offline = Custodian(self.custody_path, available=False)
        context = Context(offline)
        with self.assertRaises(Exception):
            run(self.db, ACTIONS, "expire", "expire-request",
                {"expiration": "exp-one", "source": SOURCE, "revision": 1}, context=context)
        self.assertEqual(next(r for r in self.project("expirations"))["state"], "registered")
        self.assertIn(MODE_TEXT.encode("utf-8"), self.db_path.read_bytes())
        result = self.call("expire", "expire-request",
                           {"expiration": "exp-one", "source": SOURCE, "revision": 1})
        self.assertEqual(result["state"], "expired")


class ExpireCliTests(ExpireCase):
    def test_end_to_end_cli_with_separate_custody_process(self):
        ids = self.build_scenario()
        env = {**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[1])}
        root = Path(__file__).resolve().parents[1]

        def cli(*arguments):
            return subprocess.run(
                [sys.executable, "-B", "-m", "volumevis", "--db", str(self.db_path), *arguments],
                cwd=root, env=env, capture_output=True, text=True, check=False)

        run_attempt = cli("command", "--custody-db", str(self.custody_path), "expire",
                          "expire-request",
                          json.dumps({"expiration": "exp-one", "source": SOURCE, "revision": 1}))
        self.assertEqual(run_attempt.returncode, 0, run_attempt.stderr)
        outcome = json.loads(run_attempt.stdout)
        self.assertEqual(outcome["state"], "expired")
        # The custodian database is an independent persisted store.
        self.assertTrue(self.custody_path.exists())
        structural = cli("audit")
        report = json.loads(structural.stdout)
        self.assertTrue(report["verified"])
        self.assertFalse(report["replay_complete"])
        authorized = cli("audit", "--custody-db", str(self.custody_path), "--custody-authorized")
        full = json.loads(authorized.stdout)
        self.assertTrue(full["verified"], full)
        self.assertTrue(full["replay_complete"])


class SchemaMigrationTests(unittest.TestCase):
    V1_JOURNAL = """
        CREATE TABLE command_journal (
            seq INTEGER PRIMARY KEY,
            request TEXT NOT NULL UNIQUE,
            action TEXT NOT NULL,
            payload TEXT NOT NULL,
            outcome TEXT NOT NULL
        )
    """

    def test_version_one_database_migrates_with_history_intact(self):
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "legacy.sqlite"
            with closing(sqlite3.connect(path, isolation_level=None)) as db:
                db.execute(self.V1_JOURNAL)
                db.execute("INSERT INTO command_journal VALUES (1,'r1','receive','{}','{}')")
                db.execute("PRAGMA user_version=1")
            with closing(connect(path)) as db:
                initialize(db)
                self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], 2)
                columns = {row[1] for row in db.execute("PRAGMA table_info(command_journal)")}
                self.assertIn("redacted_by", columns)
                self.assertIsNotNone(db.execute("SELECT node_id FROM ledger_identity").fetchone())
                kept = db.execute("SELECT request FROM command_journal WHERE seq=1").fetchone()[0]
                self.assertEqual(kept, "r1")
                self.assertEqual(len(snapshot(db, "expirations")["expirations"]), 0)
