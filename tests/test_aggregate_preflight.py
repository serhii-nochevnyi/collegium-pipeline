"""GET-only real pin/registry validation and public admission-before-work ordering."""

import contextlib
import copy
import io
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from test_aggregate_accounting import policy
from test_aggregate_bindings import NATIVE, binding

from scripts.aggregate import bindings, controller, native_execution, origin
from scripts.aggregate.ledger import Denied, digest


class AggregatePreflightTests(unittest.TestCase):
    def fixture(self):
        p = policy()
        budget = {
            "tokens": {"work": 60, "validation": 20, "review": 20},
            "maximum": {"work": 20, "validation": 20, "review": 20},
        }
        config = {
            "server": origin.DEV,
            "project_id": "prj_" + "e" * 32,
            "repository": "org/repo",
            "repository_id": 123,
            "recovery_store": {
                "owner": NATIVE["automation_id"],
                "automation_id": "aut_" + "9" * 32,
                "approved_digest": "f" * 64,
            },
            "epic": {"integration_token_reserve": 100},
            "max_total_tokens": 100,
            "epic_delivery": {"child_merges": "signed_integration"},
            "aggregate_admission": {
                "schema_version": "aggregate-source/v1",
                "authority_project": binding(p)["authority"]["project_id"],
                "policy": p,
                "budgets": {"delivery": copy.deepcopy(budget), "epic": budget},
            },
        }
        anchor = binding(p)
        source_row = {
            "id": NATIVE["automation_id"],
            "project_id": config["project_id"],
            "status": "paused",
            "triggers": [],
            "limits": {},
            "target": {"kind": "script", "command": "python3 source.py"},
        }
        source_code = {"current": {"version": 1, "files": {"source.py": "# fixture source"}}}
        source_digest = origin.binding_digest(source_row, source_code)
        source = {
            "project_id": config["project_id"],
            "automation_id": NATIVE["automation_id"],
            "approved_digest": source_digest,
            "recovery_store": config["recovery_store"],
            "namespace": "delivery",
            "repositories": {"org/repo": 123},
            "write_abandonment_guard": {
                "schema_version": "aggregate-write-retirement/v1",
                "approved_digest": source_digest,
            },
        }
        authority = {
            "project_id": anchor["authority"]["project_id"],
            "policy": p,
            "sources": [source],
        }
        authority_row = {
            "id": anchor["authority"]["automation_id"],
            "project_id": authority["project_id"],
            "status": "paused",
            "triggers": [],
            "limits": {},
            "target": {
                "kind": "script",
                "command": native_execution.COMMAND,
                "secrets": ["project/PIPELINE_CONTROL_KEY"],
                "repositories": [],
                "mcp_servers": [],
                "variables": [],
            },
        }
        authority_code = {"current": {"version": 3, "files": {}}}
        pin = {
            "schema_version": "aggregate-source-pin/v1",
            "project_id": config["project_id"],
            "automation_id": NATIVE["automation_id"],
            "approved_digest": source_digest,
            "policy_digest": digest(p),
        }
        env = {controller.SOURCE_VARIABLE: json.dumps(pin)}
        calls = []
        rows = {
            source_row["id"]: (source_row, source_code),
            authority_row["id"]: (authority_row, authority_code),
        }

        def refresh():
            authority_code["current"]["files"][native_execution.SETTINGS] = json.dumps(authority)
            anchor["authority"]["approved_digest"] = origin.binding_digest(
                authority_row, authority_code
            )
            env[bindings.VARIABLE] = json.dumps(anchor)

        def request(method, path):
            self.assertEqual(method, "GET")
            calls.append((method, path))
            parts = path.split("/")
            row, code = rows[parts[3]]
            return copy.deepcopy(code if parts[-1] == "code" else row), {}

        refresh()
        http = SimpleNamespace(origin=origin.DEV, request=request)
        return SimpleNamespace(
            config=config,
            env=env,
            http=http,
            source=source,
            authority=authority,
            authority_row=authority_row,
            calls=calls,
            refresh=refresh,
        )

    def test_registered_source_and_guard_are_readonly_capabilities_not_grants(self):
        f = self.fixture()
        result = bindings.preflight(f.config, f.env, f.http)
        self.assertTrue(result["ready"])
        self.assertEqual(result["scope"], "aggregate_source_registration")
        self.assertFalse(result["key_visibility_verified"])
        self.assertTrue(result["write_retirement_required"])
        self.assertTrue(result["write_retirement_registered"])
        self.assertFalse(result["native_grant"])
        self.assertFalse(result["agent_started"])
        self.assertFalse(result["usd_limit_enforced"])
        self.assertEqual(result["source"]["automation_id"], NATIVE["automation_id"])
        self.assertEqual(len(f.calls), 5)

    def test_missing_source_or_retirement_guard_denies_before_any_paid_action(self):
        for missing in ("source", "guard"):
            with self.subTest(missing=missing):
                f = self.fixture()
                if missing == "source":
                    f.authority["sources"] = []
                    expected = "source_not_uniquely_registered"
                else:
                    f.source.pop("write_abandonment_guard")
                    expected = "aggregate_write_retirement_guard_missing"
                f.refresh()
                with self.assertRaisesRegex(Denied, expected):
                    bindings.preflight(f.config, f.env, f.http)
                self.assertTrue(all(method == "GET" for method, _ in f.calls))

    def test_reviewed_but_wrong_repository_or_executor_settings_do_not_pass(self):
        for changed in ("repository", "executor", "policy"):
            with self.subTest(changed=changed):
                f = self.fixture()
                if changed == "repository":
                    f.source["repositories"]["org/repo"] = 999
                    expected = "aggregate_registered_source_profile_differ"
                elif changed == "executor":
                    f.authority_row["target"]["repositories"] = [{"access": "contributor"}]
                    expected = "aggregate_authority_executor_scope_differ"
                else:
                    f.authority["policy"] = {
                        **f.authority["policy"],
                        "unknown_cost": "deny_new_work",
                    }
                    expected = "aggregate_authority_settings_differ"
                f.refresh()
                with self.assertRaisesRegex(Denied, expected):
                    bindings.preflight(f.config, f.env, f.http)

    def test_authority_policy_numeric_types_must_match_the_pinned_digest(self):
        f = self.fixture()
        f.authority["policy"] = copy.deepcopy(f.authority["policy"])
        ceiling = f.authority["policy"]["ceilings"]["global"]
        ceiling["tokens"] = float(ceiling["tokens"])
        self.assertEqual(f.authority["policy"], f.config["aggregate_admission"]["policy"])
        f.refresh()
        with self.assertRaisesRegex(Denied, "aggregate_authority_settings_differ"):
            bindings.preflight(f.config, f.env, f.http)

    def test_public_epic_preflight_reads_registration_without_admitting_or_writing(self):
        from collegium_pipeline.epic_cloud import dispatch

        for registered in (True, False):
            with self.subTest(registered=registered), tempfile.TemporaryDirectory() as directory:
                f = self.fixture()
                f.config.update(
                    allowed_paths=["docs/**"],
                    scheduling={"max_parallel": 2},
                    execution_enabled=False,
                    broker_enabled=False,
                )
                f.config["epic"]["jira"] = None
                if not registered:
                    f.authority["sources"] = []
                    f.refresh()
                state = Path(directory) / "state"
                hooks = {"cloud_identity": Mock(), "save_receipt": Mock()}
                with (
                    patch("collegium_pipeline.epic_profile.verify_scopes", return_value={}),
                    patch.object(controller, "configure") as initialize,
                    contextlib.redirect_stdout(io.StringIO()) as output,
                ):

                    def run(f=f, state=state, hooks=hooks):
                        return dispatch(
                            {"action": "epic", "operation": "preflight", "profile": "epic-native"},
                            state,
                            f.config,
                            f.env,
                            f.http,
                            hooks,
                        )

                    if registered:
                        self.assertEqual(run(), 0)
                        result = json.loads(output.getvalue().split("COLLEGIUM_EPIC_PREFLIGHT=")[1])
                        self.assertTrue(result["aggregate_admission"]["ready"])
                        self.assertFalse(result["aggregate_admission"]["native_grant"])
                        self.assertFalse(result["agent_started"])
                    else:
                        with self.assertRaisesRegex(Denied, "source_not_uniquely_registered"):
                            run()
                    initialize.assert_not_called()
                hooks["cloud_identity"].assert_not_called()
                hooks["save_receipt"].assert_not_called()
                self.assertFalse(state.exists())
                self.assertTrue(all(method == "GET" for method, _ in f.calls))

    def test_public_paid_entries_check_registration_before_controller_initialization(self):
        for operation in (
            "start",
            "start-jira",
            "tick",
            "resume",
            "review-findings",
            "refresh-final-target",
        ):
            with (
                self.subTest(operation=operation),
                patch.object(
                    bindings, "preflight", side_effect=Denied("fixture_registration_missing")
                ),
                patch.object(controller, "configure") as initialize,
            ):
                with self.assertRaisesRegex(Denied, "fixture_registration_missing"):
                    controller.prepare_cloud(
                        {}, None, {}, None, NATIVE, operation, "key", "artifacts"
                    )
                initialize.assert_not_called()

    def test_control_paths_keep_existing_reconciliation_instead_of_new_admission(self):
        for operation in ("cancel", "drain", "status"):
            with (
                self.subTest(operation=operation),
                patch.object(bindings, "preflight") as check,
                patch.object(controller, "configure", return_value=Mock()) as initialize,
            ):
                self.assertIs(
                    controller.prepare_cloud(
                        {}, None, {}, None, NATIVE, operation, "key", "artifacts"
                    ),
                    initialize.return_value,
                )
                check.assert_not_called()
                initialize.assert_called_once()
