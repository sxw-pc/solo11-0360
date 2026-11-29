from contextlib import closing
import unittest

from volumevis.audit import audit, snapshot
from volumevis.demo import demo
from volumevis.routes import ACTIONS
from volumevis.store import connect, initialize, run


class Ledger(unittest.TestCase):
    def setUp(self):
        self.db = connect(":memory:")
        self.addCleanup(self.db.close)
        initialize(self.db)
        self.number = 0

    def command(self, action, want=None, **payload):
        self.number += 1
        result = run(self.db, ACTIONS, action, f"step-{self.number}", payload)
        if want is None:
            self.assertEqual(result["status"], "accepted", result)
        else:
            self.assertEqual(result.get("code"), want, result)
        return result

    def project(self, name):
        return snapshot(self.db, name)[name]

    def verified(self):
        report = audit(self.db, ACTIONS)
        self.assertTrue(report["verified"], report)
        return report["verified"]
