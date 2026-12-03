"""Owner-pinned source bootstrap with real WriteAhead; no native activation."""

import copy
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4

from test_aggregate_accounting import policy
from test_aggregate_bindings import NATIVE, binding
from test_checkpoint_delta import Rpc

from collegium_pipeline.artifacts import Artifacts
from collegium_pipeline.config import config_digest
from collegium_pipeline.delivery import Delivery
from collegium_pipeline.delivery_workers import NativeJobs, require_aggregate_route
from collegium_pipeline.domain import PolicyError, Task
from collegium_pipeline.epics import Epics
from collegium_pipeline.recovery import Checkpoints, WriteAhead
from collegium_pipeline.store import CheckpointError, Journal
from scripts.aggregate import bindings, controller, origin, pool_route
from scripts.aggregate.ledger import Denied, digest


class AggregateControllerTests(unittest.TestCase):
    def test_writeahead_blocks_raw_effect_before_context_even_outside_worker_pool(self):
        _, _, journal, root, http, _, _ = self.fixture()
        with self.assertRaisesRegex(CheckpointError, "verified native controller"):
            journal.checkpoint({"kind": "prompt", "run_id": root, "intent": str(uuid4())})
        self.assertEqual(journal.events(root)[-1]["kind"], "effect_not_started")
        http.request.assert_not_called()

    def test_legacy_launch_without_effect_attempt_is_not_implicitly_adopted(self):
        _, config, journal, root, http, env, _ = self.fixture()
        journal.record(root, "launched", {"session_id": "legacy_unknown"})
        context = controller.configure(config, journal, env, http, NATIVE)
        with self.assertRaisesRegex(Denied, "legacy_root_requires_migration"):
            context.prepare_root(root)

    def test_unrouted_legacy_delivery_worker_and_epic_are_denied_before_effects(self):
        folder, config, journal, root, http, _, _ = self.fixture()
        pool = NativeJobs(config, journal, http, Artifacts(folder / "artifacts"))
        delivery = Delivery(config, journal, SimpleNamespace(), http, folder / "artifacts")
        epic = Epics(config, journal, lambda _: SimpleNamespace(), http, folder / "artifacts")
        with self.assertRaisesRegex(PolicyError, "verified native pool route"):
            delivery.step(root)
        with self.assertRaisesRegex(PolicyError, "verified native pool route"):
            pool.execute_packet(
                root, "0:planning:0", "planning", None, None, None, None, None, None
            )
        with self.assertRaisesRegex(PolicyError, "verified native pool route"):
            epic.step(root)
        http.request.assert_not_called()

    def test_verified_context_and_exact_pool_are_required_together(self):
        folder, config, journal, _, http, env, _ = self.fixture()
        context = controller.configure(config, journal, env, http, NATIVE)
        pool = NativeJobs(config, journal, http, Artifacts(folder / "artifacts"))
        with self.assertRaisesRegex(PolicyError, "verified native pool route"):
            require_aggregate_route(config, journal, pool)
        context.initialize(pool)
        require_aggregate_route(config, journal, pool)

    def test_unsupported_jira_actions_are_refused_before_any_native_call(self):
        from collegium_pipeline import epic_cloud, ticket_cloud

        folder, config, _, root, http, env, _ = self.fixture()
        with self.assertRaisesRegex(PolicyError, "ticket action is not integrated"):
            ticket_cloud.dispatch(
                {
                    "action": "ticket",
                    "operation": "projection-rearm",
                    "run_id": root,
                    "plan_digest": "a" * 64,
                },
                folder,
                config,
                env,
                http,
                {},
            )
        with self.assertRaisesRegex(PolicyError, "epic action is not integrated"):
            epic_cloud.dispatch(
                {"action": "epic", "operation": "reconcile-jira"}, folder, config, env, http, {}
            )
        http.request.assert_not_called()

    def test_legacy_paid_root_is_refused_before_binding_is_persisted(self):
        _, config, journal, root, http, env, _ = self.fixture()
        journal.record(root, "effect_attempt", {"operation": {"kind": "broker"}})
        context = controller.configure(config, journal, env, http, NATIVE)
        with self.assertRaisesRegex(Denied, "legacy_root_requires_migration"):
            context.prepare_root(root)
        self.assertIsNone(
            journal.connection.execute(
                "SELECT 1 FROM sqlite_master WHERE name='aggregate_client_binding'"
            ).fetchone()
        )

    def fixture(self):
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        project = "prj_" + "e" * 32
        rpc = Rpc(folder / "remote", owner=NATIVE["automation_id"], project=project)
        p = policy()
        p["ceilings"]["project:" + project] = copy.deepcopy(p["ceilings"]["project:A"])
        p["ceilings"]["repository:123"] = copy.deepcopy(p["ceilings"]["repository:R"])
        p["ceilings"]["epic:*"] = copy.deepcopy(p["ceilings"]["epic:E"])
        budget = {
            "tokens": {"work": 60, "validation": 20, "review": 20},
            "maximum": {"work": 20, "validation": 20, "review": 20},
        }
        config = {
            **rpc.config,
            "repository": "org/repo",
            "repository_id": 123,
            "server": origin.DEV,
            "max_total_tokens": 100,
            "epic": {"integration_token_reserve": 100},
            "aggregate_admission": {
                "schema_version": "aggregate-source/v1",
                "authority_project": binding(p)["authority"]["project_id"],
                "policy": p,
                "budgets": {"delivery": copy.deepcopy(budget), "epic": copy.deepcopy(budget)},
            },
        }
        journal = Journal(folder / "journal.sqlite3")
        self.addCleanup(journal.close)
        root = journal.admit(
            Task("text", "service-native-entry", "org/repo", "Service", "Prepare"),
            config_digest(config),
        )
        journal.before_effect = WriteAhead(
            config, journal, folder / "artifacts", Checkpoints(config, rpc, rpc.key), NATIVE
        ).save
        row = {
            "id": NATIVE["automation_id"],
            "project_id": project,
            "status": "paused",
            "target": {"kind": "script"},
            "triggers": [],
            "limits": {},
            "running_run_id": NATIVE["run_id"],
        }
        code = {"current": {"version": 1, "files": {"controller.py": "service native source"}}}
        native = {
            "id": NATIVE["run_id"],
            "automation_id": NATIVE["automation_id"],
            "status": "running",
            "code_ref": "v1",
            "attempts": [{"id": NATIVE["attempt_id"], "n": 1, "status": "running"}],
        }

        def request(method, path, *args, **kwargs):
            self.assertEqual(method, "GET")
            if path.endswith("/code"):
                return code, {}
            if "/runs/" in path:
                return native, {}
            return row, {}

        http = Mock(origin=origin.DEV, headers={"X-Api-Key": "service-only"})
        http.request.side_effect = request
        environ = {
            bindings.VARIABLE: json.dumps(binding(p)),
            controller.SOURCE_VARIABLE: json.dumps(
                {
                    "schema_version": "aggregate-source-pin/v1",
                    "project_id": project,
                    "automation_id": NATIVE["automation_id"],
                    "approved_digest": origin.binding_digest(row, code),
                    "policy_digest": digest(p),
                }
            ),
        }
        return folder, config, journal, root, http, environ, row

    def test_pure_initializer_then_lazy_registration_uses_real_checkpoint_without_model_calls(self):
        folder, config, journal, root, http, env, _ = self.fixture()
        context = controller.configure(config, journal, env, http, NATIVE)
        pool = NativeJobs(config, journal, http, Artifacts(folder / "artifacts"))
        before = journal.connection.total_changes
        context.initialize(pool)
        self.assertIsInstance(pool.platform, pool_route.PoolPlatform)
        self.assertEqual(journal.connection.total_changes, before)
        context.prepare_root(root)
        context.prepare_root(root)
        document = json.loads(
            journal.connection.execute(
                "SELECT document FROM aggregate_admission_roots WHERE root=?",
                (root,),
            ).fetchone()[0]
        )
        self.assertEqual(
            document["reservation"]["domains"],
            ["global", "project:" + config["project_id"], "repository:123"],
        )
        self.assertEqual(
            sum(e["kind"] == "aggregate_admission_root_registered" for e in journal.events(root)), 1
        )
        self.assertTrue(journal.durable_checkpoint["checkpoint"])
        self.assertTrue(all(call.args[0] == "GET" for call in http.request.call_args_list))

    def test_missing_source_pin_or_changed_source_code_never_installs_a_route(self):
        _, config, journal, _, http, env, row = self.fixture()
        before = journal.before_effect
        with self.assertRaisesRegex(Denied, "source_pin_missing"):
            controller.configure(
                config, journal, {bindings.VARIABLE: env[bindings.VARIABLE]}, http, NATIVE
            )
        row["status"] = "active"
        with self.assertRaisesRegex(Denied, "source_code_or_scope_changed"):
            controller.configure(config, journal, env, http, NATIVE)
        self.assertIs(journal.before_effect, before)

    def test_raw_worker_or_repository_effects_are_denied_in_configured_native_source(self):
        _, config, journal, root, http, env, _ = self.fixture()
        controller.configure(config, journal, env, http, NATIVE)
        with self.assertRaisesRegex(CheckpointError, "requires_routed_worker"):
            journal.checkpoint({"kind": "session_create", "run_id": root, "intent": str(uuid4())})
        with self.assertRaisesRegex(CheckpointError, "requires_scoped_broker"):
            journal.checkpoint({"kind": "broker", "run_id": root})

    def test_child_epic_domain_is_stable_before_and_after_first_compute_claim(self):
        _, config, journal, root, http, env, _ = self.fixture()
        parent = journal.admit(
            Task("text", "service-epic", "org/repo", "Epic", "Prepare"),
            config_digest(config),
            purpose="epic",
        )
        journal.connection.executescript(
            "CREATE TABLE epics(run_id TEXT); CREATE TABLE epic_nodes(epic_id TEXT,run_id TEXT);"
        )
        journal.connection.execute("INSERT INTO epics VALUES(?)", (parent,))
        journal.connection.execute("INSERT INTO epic_nodes VALUES(?,?)", (parent, root))
        journal.connection.commit()
        context = controller.configure(config, journal, env, http, NATIVE)
        context.prepare_root(root)
        self.assertEqual(origin.canonical_epic(journal.connection, root), parent)
        journal.connection.execute("CREATE TABLE ticket_claims(run_id TEXT,document TEXT)")
        journal.connection.execute(
            "INSERT INTO ticket_claims VALUES(?,?)", (root, json.dumps({"epic": parent}))
        )
        journal.connection.commit()
        context.prepare_root(root)
        document = json.loads(
            journal.connection.execute(
                "SELECT document FROM aggregate_admission_roots WHERE root=?", (root,)
            ).fetchone()[0]
        )
        self.assertIn("epic:" + parent, document["reservation"]["domains"])

    def test_profile_budget_ceiling_and_absent_legacy_mode(self):
        _, config, journal, _, http, env, _ = self.fixture()
        self.assertIsNone(controller.configure({}, journal, {}, None, {}))
        config["max_total_tokens"] = 99
        with self.assertRaisesRegex(Denied, "budget_exceeds_profile"):
            controller.configure(config, journal, env, http, NATIVE)
