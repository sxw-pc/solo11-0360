from volumevis.demo import VOLUME

from .test_vertical import VolumeCase


class CohortTests(VolumeCase):
    def trial(self, trial, sessions, paths, policy="epoch", target=2):
        return self.command("declare-trial", trial=trial, volume=VOLUME, sessions=sessions,
                            paths=paths, policy=policy, target=target)

    def read(self, session, observation, paths):
        return self.command("read-bundle", session=session, observation=observation, paths=paths)

    def test_cohort_requires_exact_roster_and_reports_real_reader_divergence(self):
        self.bootstrap()
        for session, mode in (("held", "pinned"), ("rolling", "follow"), ("outside", "follow")):
            self.reader(session, mode)
        paths = ["settings/format.txt", "assets/banner.txt"]
        self.read("rolling", "early", paths)
        self.advance()
        self.trial("operators", ["held", "rolling"], paths)
        self.read("outside", "not-enrolled", paths)
        self.read("rolling", "incomplete-path", paths[:1])
        self.read("rolling", "complete", paths)
        self.read("held", "still-old", paths)
        for observation, expected in (("not-enrolled", "observation_outside_cohort"),
                                      ("early", "observation_precedes_target"),
                                      ("incomplete-path", "receipt_path_set_mismatch")):
            self.command("attach-receipt", expected, trial="operators", observation=observation)
        accepted = self.command("attach-receipt", trial="operators", observation="complete")
        self.assertTrue(accepted["qualified"])
        missing = self.command("close-trial", "visibility_evidence_missing", trial="operators")
        self.assertEqual(missing["readers"], ["held"])
        old = self.command("attach-receipt", trial="operators", observation="still-old")
        self.assertFalse(old["qualified"])
        self.assertEqual(old["differences"][-1], {"expected_epoch": 2, "actual_epoch": 1})
        result = self.command("close-trial", trial="operators")
        self.assertEqual(result["decision"], "divergent")
        self.assertEqual(result["divergent"], ["held"])
        self.command("close-trial", "trial_closed", trial="operators")
        self.verified()

    def test_same_bytes_new_provenance_and_cohort_retirement_barrier(self):
        self.bootstrap()
        self.reader("old-reader", "pinned")
        self.receive("policy", 2, {"format.txt": "old"})
        self.grant("next-stage", "omit-optional")
        staged = self.stage("next", 1, (2, 1, 1), "next-stage")
        changes = self.command("preview-changes", report="review", volume=VOLUME, epoch=1, candidate="next")
        self.assertEqual(changes["changes"], {"settings/format.txt": "provenance-only"})
        change = self.project("change_entries")[0]
        self.assertEqual(change["previous_digest"], change["next_digest"])
        self.assertEqual((change["previous_revision"], change["next_revision"]), (1, 2))
        self.assertEqual(staged["digest"], next(x["digest"] for x in self.project("candidates") if x["candidate"] == "first"))
        self.grant("next-publish", "publish")
        self.publish("next", 1, "next-publish")
        self.trial("equal-bytes", ["old-reader"], ["settings/format.txt"], "bytes")
        self.trial("historical", ["old-reader"], ["settings/format.txt"], target=1)
        self.read("old-reader", "still-valid", ["settings/format.txt"])
        self.read("old-reader", "historical-read", ["settings/format.txt"])
        self.command("end-reader", session="old-reader")
        result = self.command("retire", "visibility_trial_in_use", volume=VOLUME, epoch=1)
        self.assertEqual(result["trials"], ["historical"])
        self.command("attach-receipt", trial="equal-bytes", observation="still-valid")
        self.command("attach-receipt", trial="historical", observation="historical-read")
        for trial in ("equal-bytes", "historical"):
            self.assertEqual(self.command("close-trial", trial=trial)["decision"], "confirmed")
        self.command("retire", volume=VOLUME, epoch=1)
        self.verified()
