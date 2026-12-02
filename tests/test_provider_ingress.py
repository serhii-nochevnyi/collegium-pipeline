"""Version-pinned native metadata is required even for otherwise valid event JSON."""

import copy
import unittest
from unittest.mock import Mock

import test_provider_events

from collegium_pipeline.domain import PolicyError
from collegium_pipeline.provider_ingress import authenticate


class ProviderIngressTests(unittest.TestCase):
    def setUp(self):
        fixture = test_provider_events.ProviderEventsTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        self.policy, self.ledger = fixture.policy, fixture.ledger
        self.identity = {
            "automation_id": self.policy["owner"],
            "run_id": "run_" + "3" * 32,
            "attempt_id": "att_" + "4" * 32,
        }
        trigger = "trg_1796235947958001087_8159eb9bb593"
        self.data = {
            "event": "workflow_run",
            "action": "completed",
            "trigger_id": trigger,
            "repository": {"id": 123, "full_name": "owner/repo"},
            "sender": {"login": "actor", "type": "User"},
            "payload": {
                "workflow_run": {"id": 1234, "head_sha": "a" * 40, "conclusion": "success"}
            },
        }
        self.owner = {
            "id": self.policy["owner"],
            "project_id": self.policy["project_id"],
            "running_run_id": self.identity["run_id"],
            "status": "paused",
            "triggers": [{"id": trigger, "kind": "github"}],
            "target": {
                "kind": "script",
                "command": "python3 provider-events/entry.py",
                "secrets": ["project/PIPELINE_CONTROL_KEY"],
                "repositories": [
                    {
                        "type": "github_repository",
                        "url": "https://github.com/owner/repo",
                        "connection": "ghc_platform_app",
                        "access": "read",
                    }
                ],
            },
        }
        self.run = {
            "id": self.identity["run_id"],
            "automation_id": self.policy["owner"],
            "status": "running",
            "attempts": [{"id": self.identity["attempt_id"], "status": "running"}],
            "started_by": {"kind": "person", "id": "usr_" + "5" * 32},
            "item": {
                "id": "item-123",
                "source": "github",
                "event": {
                    "specversion": "1.0",
                    "source": "/api/automations/" + self.policy["owner"],
                    "type": "lap.automation.github",
                    "datacontenttype": "application/json",
                    "id": "delivery-1",
                    "time": "2026-12-02T19:00:00Z",
                    "data": self.data,
                },
            },
        }
        self.run["item"].update(
            automation_id=self.policy["owner"], event_id="delivery-1", trigger_id=trigger
        )
        self.http = Mock()
        self.http.origin = self.policy["server"]
        self.http.request.side_effect = lambda method, path: (
            copy.deepcopy(self.run if "/runs/" in path else self.owner),
            {},
        )

    def test_native_full_and_omitted_payloads_become_scoped_read_only_hints(self):
        proof = authenticate(self.policy, self.identity, self.data, self.http, "test-key")
        self.assertEqual(proof["body"]["provenance"], "native-github")
        self.assertEqual(proof["body"]["references"], {"workflow_run": 1234, "head_sha": "a" * 40})
        self.assertNotIn("conclusion", str(proof))
        self.ledger.receive(proof)
        self.data.pop("payload")
        self.data.update(
            payload_omitted=True,
            references={
                "head_sha": "a" * 40,
                "pull_request": None,
                "issue": None,
                "ref": None,
                "after": None,
                "release": None,
            },
        )
        self.run["item"]["event"]["id"] = "delivery-2"
        self.run["item"]["event_id"] = "delivery-2"
        omitted = authenticate(self.policy, self.identity, self.data, self.http, "test-key")
        self.assertEqual(omitted["body"]["references"], {"head_sha": "a" * 40})
        self.assertEqual(self.ledger.receive(omitted)["state"], "pending")
        self.assertTrue(all(call.args[0] == "GET" for call in self.http.request.call_args_list))

    def test_manual_json_cannot_impersonate_stored_github_source(self):
        self.run["item"]["source"] = "manual"
        with self.assertRaises(PolicyError):
            authenticate(self.policy, self.identity, self.data, self.http, "test-key")
        changed = copy.deepcopy(self.data)
        changed["repository"]["id"] = 999
        self.run["item"]["source"] = "github"
        with self.assertRaises(PolicyError):
            authenticate(self.policy, self.identity, changed, self.http, "test-key")

    def test_same_delivery_matching_two_triggers_keeps_one_original_receipt(self):
        first = authenticate(self.policy, self.identity, self.data, self.http, "test-key")
        self.ledger.receive(first)
        other = "trg_1796235947958001088_other"
        self.owner["triggers"].append({"id": other, "kind": "github"})
        self.data["trigger_id"] = other
        self.run["item"].update(id="item-456", trigger_id=other)
        second = authenticate(self.policy, self.identity, self.data, self.http, "test-key")
        self.assertNotEqual(first["body"]["native_origin"], second["body"]["native_origin"])
        self.assertTrue(self.ledger.receive(second)["duplicate"])
        self.assertEqual(self.ledger.status()["retained"], 1)
        self.data["payload"]["workflow_run"]["conclusion"] = "failure"
        changed = authenticate(self.policy, self.identity, self.data, self.http, "test-key")
        with self.assertRaises(PolicyError):
            self.ledger.receive(changed)

    def test_explicit_person_started_service_input_keeps_distinct_provenance(self):
        service = {
            "schema_version": "provider-event-service/v1",
            "delivery_id": "delivery-1",
            "data": self.data,
        }
        self.run["item"].update(source="manual")
        self.run["item"]["event"].update(type="lap.automation.manual", data=service)
        proof = authenticate(
            self.policy, self.identity, service, self.http, "test-key", service=True
        )
        self.assertEqual(proof["body"]["provenance"], "manual-service")
        self.ledger.receive(proof)
        self.assertEqual(self.ledger.status()["states"], {"pending": 1})
