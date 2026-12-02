import copy
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import test_checkpoint_delta
import test_epic_profile

from collegium_pipeline.config import config_digest
from collegium_pipeline.credentials import DEV_SERVER
from collegium_pipeline.domain import PolicyError, Task
from collegium_pipeline.epic_templates import NAMESPACE, Registry, Template, journal_origins
from collegium_pipeline.epics import Epics
from collegium_pipeline.recovery import (
    Checkpoints,
    WriteAhead,
    adopt_pending_head,
    checkpoint_origin_profile,
    recovery_profiles,
    resolve_recovery_profile,
    restore_checkpoint,
)
from collegium_pipeline.store import Journal


class EpicTemplateTests(unittest.TestCase):
    def setUp(self):
        self.fixture = test_epic_profile.EpicProfileTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.f = self.fixture.f
        self.parent = {
            **self.fixture.parent,
            "server": DEV_SERVER,
            "broker_transport": "collegium_script",
            "project_id": "prj_" + "a" * 32,
            "recovery_store": {"owner": "aut_" + "b" * 32},
            "candidate_export": True,
            "validation_commands": [["true"], ["true"], ["true"]],
        }
        delivery = {
            **self.fixture.spec,
            "schema_version": "epic-delivery/v2",
            "child_merges": "signed_integration",
            "integration_broker": {"automation_id": "aut_" + "3" * 32, "approved_digest": "c" * 64},
            "required_check_apps": {"test": "github-actions"},
        }
        del delivery["integration_branch"]
        self.definition = {
            "schema_version": "epic-template/v1",
            "integration_namespace": NAMESPACE,
            "delivery": delivery,
            "execution": {
                "schema_version": "epic-execution/v1",
                "parent_profile": "working-artifacts",
            },
        }
        self.template = Template(self.parent, self.definition)
        self.registry = Registry(
            recovery_profiles(self.f.fixture.config, self.parent), templates=[self.template]
        )
        self.initial_runs = self.f.journal.connection.execute(
            "SELECT count(*) FROM runs"
        ).fetchone()[0]

    def engine(self, config):
        return Epics(config, self.f.journal, lambda _: self.f.Repo(), self.f.http, self.f.directory)

    def admit(self, suffix):
        graph = copy.deepcopy(self.fixture.graph)
        graph["epic"]["source_id"] += suffix
        for node in graph["tickets"]:
            node["task"]["source_id"] += suffix
        return self.template.admit(self.f.journal, graph, self.engine)

    def worker(self, profile, parent, task):
        packet = {
            "schema_version": "delivery-packet/v1",
            "run_id": parent,
            "job_key": "planning:0",
            "task": task,
            "revision": {
                "head": self.f.base,
                "base": self.f.base,
                "config_digest": config_digest(profile),
                "acceptance_digest": Task(**task).acceptance_digest,
            },
        }
        worker = Task(
            "text",
            parent + ":planning:0",
            profile["repository"],
            "Delivery worker",
            json.dumps(packet, sort_keys=True),
        )
        return self.f.journal.admit(worker, config_digest(profile), purpose="delivery_worker")

    def test_two_graphs_get_distinct_immutable_profiles_and_repeat_without_duplicates(self):
        first_engine, first = self.admit("-first")
        doc = first_engine.load(first["run_id"])
        doc.update(state="ready_for_acceptance", final_pr={"pr": {"number": 1}})
        first_engine.save(first["run_id"], doc)
        second_engine, second = self.admit("-second")
        for engine, result in ((first_engine, first), (second_engine, second)):
            self.assertEqual(engine.config["base_branch"], NAMESPACE + result["run_id"])
            self.assertEqual(self.registry.for_run(self.f.journal, result["run_id"]), engine.config)
            for node in result["nodes"].values():
                self.assertEqual(
                    self.registry.for_run(self.f.journal, node["run_id"]), engine.config
                )
        self.assertNotEqual(first_engine.config["base_branch"], second_engine.config["base_branch"])
        repeated_engine, repeated = self.admit("-first")
        self.assertEqual(repeated["run_id"], first["run_id"])
        self.assertEqual(repeated_engine.config, first_engine.config)
        self.assertEqual(
            self.f.journal.connection.execute("SELECT count(*) FROM runs").fetchone()[0],
            self.initial_runs + 8,
        )
        self.assertEqual(len(journal_origins(self.f.journal)), 2)
        self.assertEqual(self.f.shared.writes, [])
        self.assertEqual(self.f.http.created, 0)

    def test_root_child_worker_and_retained_template_versions_resolve_exactly(self):
        engine, result = self.admit("-members")
        child = next(iter(result["nodes"].values()))["run_id"]
        task = json.loads(self.f.journal.get(child)["task"])
        job = self.worker(engine.config, child, task)
        for run in (result["run_id"], child, job):
            self.assertEqual(self.registry.for_run(self.f.journal, run), engine.config)
        newer = Template(
            {**self.parent, "max_worker_jobs": self.parent.get("max_worker_jobs", 20) + 1},
            self.definition,
        )
        registry = Registry(templates=[newer, self.template])
        self.assertEqual(registry.for_run(self.f.journal, job), engine.config)
        with self.assertRaisesRegex(PolicyError, "uninstalled"):
            Registry(templates=[newer]).for_run(self.f.journal, job)

    def test_template_and_registry_do_not_borrow_mutable_input_authority(self):
        root = "11111111-1111-4111-8111-111111111111"
        frozen = self.template.profile(root)
        self.parent["allowed_paths"].append("secrets/")
        self.definition["delivery"]["final_branch"] = "other"
        self.assertEqual(self.template.profile(root), frozen)
        self.assertNotIn(config_digest(frozen), self.registry)
        origin = frozen["epic_origin"]
        self.assertEqual(self.registry.resolve(config_digest(frozen), origin=origin), frozen)
        with self.assertRaises(PolicyError):
            self.registry.resolve(
                config_digest(frozen),
                origin={**origin, "root_id": "22222222-2222-4222-8222-222222222222"},
            )
        with self.assertRaises(PolicyError):
            Registry({config_digest(frozen): frozen})

    def test_cross_root_member_is_refused_before_reconciliation(self):
        engine, result = self.admit("-membership")
        self.f.journal.admit(
            Task("text", "unrelated", self.parent["repository"], "Unrelated", "Not a graph member"),
            config_digest(engine.config),
        )
        with self.assertRaisesRegex(PolicyError, "detached"):
            self.registry.for_run(self.f.journal, result["run_id"])

    def test_failed_child_admission_rolls_back_root_and_origin(self):
        graph = copy.deepcopy(self.fixture.graph)
        conflicting = Task(**graph["tickets"][0]["task"])
        self.f.journal.admit(conflicting, config_digest(self.parent))
        with self.assertRaises(PolicyError):
            self.template.admit(self.f.journal, graph, self.engine)
        self.assertEqual(
            self.f.journal.connection.execute("SELECT count(*) FROM runs").fetchone()[0],
            self.initial_runs + 1,
        )
        self.assertEqual(journal_origins(self.f.journal), [])
        self.assertEqual(self.f.shared.writes, [])

    def test_registry_cannot_be_omitted_for_derived_profiles_or_mixed_journal(self):
        engine, result = self.admit("-requires-registry")
        for profiles in (None, {config_digest(engine.config): engine.config}):
            with self.assertRaisesRegex(PolicyError, "registry"):
                resolve_recovery_profile(engine.config, config_digest(engine.config), profiles)
        store = Mock()
        store.head.return_value = None
        write = WriteAhead(
            self.parent,
            self.f.journal,
            self.f.directory,
            store,
            {"automation_id": self.parent["recovery_store"]["owner"]},
        )
        static = self.f.journal.admit(
            Task(
                "text", "ordinary-op", self.parent["repository"], "Ordinary task", "Read its state"
            ),
            config_digest(self.parent),
        )
        with self.assertRaisesRegex(PolicyError, "registry"):
            write.save({"kind": "tick", "run_id": static})
        store.put.assert_not_called()

    def test_worker_revision_and_reverse_child_membership_are_required(self):
        engine, result = self.admit("-checked-members")
        child = next(iter(result["nodes"].values()))["run_id"]
        job = self.worker(engine.config, child, json.loads(self.f.journal.get(child)["task"]))
        row = self.f.journal.get(job)
        task = json.loads(row["task"])
        packet = json.loads(task["requirements"])
        packet["revision"]["config_digest"] = "0" * 64
        task["requirements"] = json.dumps(packet, sort_keys=True)
        self.f.journal.connection.execute(
            "UPDATE runs SET task=? WHERE id=?", (json.dumps(task, sort_keys=True), job)
        )
        with self.assertRaisesRegex(PolicyError, "worker packet"):
            self.registry.for_run(self.f.journal, child)
        self.f.journal.connection.execute("UPDATE runs SET task=? WHERE id=?", (row["task"], job))
        _, other = self.admit("-other-member-owner")
        self.f.journal.connection.execute(
            "INSERT INTO epic_nodes VALUES(?,?,?)", (other["run_id"], "borrowed", child)
        )
        with self.assertRaisesRegex(PolicyError, "another canonical epic"):
            self.registry.for_run(self.f.journal, child)

    def test_lost_checkpoint_ack_adopts_only_checked_origins_and_membership(self):
        rpc = test_checkpoint_delta.Rpc(
            self.f.directory.parent / "signed-store-ack",
            owner=self.parent["recovery_store"]["owner"],
            project=self.parent["project_id"],
        )
        self.parent["recovery_store"] = rpc.config["recovery_store"]
        self.template = Template(self.parent, self.definition)
        self.registry = Registry(
            recovery_profiles(self.f.fixture.config, self.parent), templates=[self.template]
        )
        engine, result = self.admit("-lost-ack")
        store = Checkpoints(engine.config, rpc, rpc.key)
        write = WriteAhead(
            engine.config,
            self.f.journal,
            self.f.directory,
            store,
            {
                "automation_id": self.parent["recovery_store"]["owner"],
                "run_id": "run_lost",
                "attempt_id": "att_lost",
            },
            profiles=self.registry,
        )
        self.f.journal.before_effect = write.save
        original_put = store.put

        def lose(value, parent):
            original_put(value, parent)
            raise PolicyError("Lost checkpoint acknowledgement")

        operation = {
            "kind": "broker",
            "operation": "branch",
            "run_id": result["run_id"],
            "key": "branch",
            "payload": {"ref": "refs/heads/collegium/" + result["run_id"], "sha": self.f.base},
        }
        with patch.object(store, "put", side_effect=lose), self.assertRaises(PolicyError):
            self.f.journal.checkpoint(operation)
        self.assertTrue((self.f.directory.parent / "checkpoint-pending.json").exists())
        self.assertFalse((self.f.directory.parent / "checkpoint-head.json").exists())
        downloaded = store.get()
        changed = copy.deepcopy(downloaded[1])
        changed["epic_origins"] = []
        with self.assertRaises(PolicyError):
            adopt_pending_head(
                engine.config,
                self.f.journal,
                self.f.directory,
                store,
                checkpoint_data=(downloaded[0], changed),
                profiles=self.registry,
            )
        self.assertFalse((self.f.directory.parent / "checkpoint-head.json").exists())
        self.assertTrue(
            adopt_pending_head(
                engine.config,
                self.f.journal,
                self.f.directory,
                store,
                checkpoint_data=downloaded,
                profiles=self.registry,
            )
        )
        self.assertFalse((self.f.directory.parent / "checkpoint-pending.json").exists())
        self.assertEqual(rpc.calls.count("apply"), 1)

    def test_sibling_worker_checkpoint_restores_its_profile_and_all_graph_members(self):
        rpc = test_checkpoint_delta.Rpc(
            self.f.directory.parent / "signed-store",
            owner=self.parent["recovery_store"]["owner"],
            project=self.parent["project_id"],
        )
        self.parent["recovery_store"] = rpc.config["recovery_store"]
        self.template = Template(self.parent, self.definition)
        self.registry = Registry(
            recovery_profiles(self.f.fixture.config, self.parent), templates=[self.template]
        )
        first_engine, first = self.admit("-checkpoint-a")
        engine, result = self.admit("-checkpoint-b")
        child = next(iter(result["nodes"].values()))["run_id"]
        job = self.worker(engine.config, child, json.loads(self.f.journal.get(child)["task"]))
        identity = {
            "automation_id": engine.config["recovery_store"]["owner"],
            "run_id": "run_lost",
            "attempt_id": "att_lost",
        }
        store = Checkpoints(first_engine.config, rpc, rpc.key)
        write = WriteAhead(
            first_engine.config,
            self.f.journal,
            self.f.directory,
            store,
            identity,
            profiles=self.registry,
        )
        checkpoint = write.save({"kind": "tick", "run_id": job})
        downloaded, value = store.get()
        self.assertEqual(downloaded, checkpoint)
        self.assertTrue(store.optimized)
        self.assertTrue(store.origin_metadata)
        self.assertEqual(value["schema_version"], "checkpoint/v2")
        self.assertIn("apply", rpc.calls)
        self.assertEqual(value["config_digest"], config_digest(engine.config))
        self.assertEqual(value["epic_origin"], engine.config["epic_origin"])
        self.assertEqual(len(value["epic_origins"]), 2)
        self.assertEqual(
            checkpoint_origin_profile(first_engine.config, (checkpoint, value), self.registry),
            engine.config,
        )
        data = {
            "action": "epic",
            "operation": "resume",
            "profile": "epic-template",
            "run_id": result["run_id"],
        }
        http = Mock()
        http.request.return_value = (
            {
                "id": identity["run_id"],
                "automation_id": identity["automation_id"],
                "status": "failed",
                "started_at": 1,
                "attempts": [{"id": identity["attempt_id"], "n": 1, "status": "failed"}],
                "item": {"event": {"data": data}},
            },
            {},
        )
        with tempfile.TemporaryDirectory() as folder:
            state = Path(folder)
            receipt = restore_checkpoint(
                first_engine.config,
                state,
                store,
                http,
                Mock(),
                checkpoint_data=(checkpoint, value),
                profiles=self.registry,
            )
            repeated = restore_checkpoint(
                first_engine.config,
                state,
                store,
                http,
                Mock(),
                checkpoint_data=(checkpoint, value),
                profiles=self.registry,
            )
            self.assertTrue(repeated["already_imported"])
            self.assertEqual(receipt["root"], job)
            self.assertEqual(receipt["workers"], [])
            self.assertEqual(receipt["external_mutations"], 0)
            restored = Journal(state / "journal.sqlite3")
            try:
                self.assertEqual(self.registry.for_run(restored, job), engine.config)
                self.assertEqual(
                    self.registry.for_run(restored, first["run_id"]), first_engine.config
                )
                self.assertEqual(
                    restored.connection.execute("SELECT count(*) FROM runs").fetchone()[0],
                    self.initial_runs + 9,
                )
            finally:
                restored.close()
        # A mismatched signed origin list cannot enter external reconciliation.
        changed = copy.deepcopy(value)
        changed["epic_origins"] = changed["epic_origins"][:1]
        with (
            tempfile.TemporaryDirectory() as folder,
            patch("collegium_pipeline.recovery.reconcile_workers") as workers,
        ):
            with self.assertRaises(PolicyError):
                restore_checkpoint(
                    first_engine.config,
                    Path(folder),
                    store,
                    http,
                    Mock(),
                    checkpoint_data=(checkpoint, changed),
                    profiles=self.registry,
                )
            workers.assert_not_called()
            self.assertFalse((Path(folder) / "journal.sqlite3").exists())


if __name__ == "__main__":
    unittest.main()
