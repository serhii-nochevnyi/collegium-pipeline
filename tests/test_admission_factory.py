import unittest

from collegium_pipeline.domain import PolicyError, Task, digest
from collegium_pipeline.store import Journal


class AdmissionFactoryTests(unittest.TestCase):
    def setUp(self):
        self.journal = Journal(":memory:")
        self.addCleanup(self.journal.close)
        self.task = Task("text", "epic-one", "owner/repo", "One epic", "Build its graph")

    def test_repeat_intake_uses_the_same_root_and_frozen_digest(self):
        seen = []

        def settings(root):
            self.assertTrue(self.journal.connection.in_transaction)
            seen.append(root)
            return digest({"integration_branch": "collegium-integration/" + root})

        root = self.journal.admit(self.task, settings, purpose="epic")
        self.assertEqual(root, self.journal.admit(self.task, settings, purpose="epic"))
        self.assertEqual(seen, [root, root])
        self.assertEqual(
            self.journal.get(root)["config_digest"],
            digest({"integration_branch": "collegium-integration/" + root}),
        )
        self.assertEqual(len(self.journal.events(root)), 1)
        with self.assertRaises(PolicyError):
            self.journal.admit(self.task, lambda _: digest("changed"), purpose="epic")

    def test_factory_failure_rolls_back_the_admission_transaction(self):
        def fail(root):
            raise PolicyError("Template unavailable")

        with self.assertRaises(PolicyError):
            self.journal.admit(self.task, fail, purpose="epic")
        self.assertEqual(
            self.journal.connection.execute("SELECT count(*) FROM runs").fetchone()[0], 0
        )
        self.assertEqual(
            self.journal.connection.execute("SELECT count(*) FROM events").fetchone()[0], 0
        )

    def test_graph_admission_rollback_removes_derived_root(self):
        with self.assertRaises(PolicyError):
            with self.journal.transaction():
                self.journal.admit(self.task, lambda root: digest(root), purpose="epic")
                raise PolicyError("Child admission refused")
        self.assertEqual(
            self.journal.connection.execute("SELECT count(*) FROM runs").fetchone()[0], 0
        )


if __name__ == "__main__":
    unittest.main()
