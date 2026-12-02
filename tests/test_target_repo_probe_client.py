"""Repository probe uses original signed adoption and real cold checkpoint recovery."""

import copy
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import test_target_repo_witness

from collegium_pipeline import epic_integration_contract as contract
from collegium_pipeline import (
    target_probe_client,
    target_repo_authority,
    target_repo_client,
    target_repo_probe_client,
    target_revision,
    target_state,
)
from collegium_pipeline.domain import PolicyError
from collegium_pipeline.epic_profile import publication_policy
from collegium_pipeline.recovery import Checkpoints, WriteAhead, restore_checkpoint
from collegium_pipeline.store import Journal
from collegium_pipeline.transport import RemoteError


class RepositoryProbeClientTests(unittest.TestCase):
    def setUp(self):
        self.w = test_target_repo_witness.RepositoryWitnessTests()
        self.w.setUp()
        self.addCleanup(self.w.doCleanups)
        f = self.w.f
        self.engine, self.root, self.key = f.engine, f.root, f.rpc.key
        self.engine.control_key, self.engine.native_identity = self.key, f.identity
        self.store = Checkpoints(self.engine.config, f.rpc, self.key)
        self.writer = WriteAhead(
            self.engine.config,
            f.journal,
            f.f.f.directory,
            self.store,
            f.identity,
            profiles=f.f.registry,
        )
        f.journal.before_effect = self.writer.save
        action = target_repo_client.Actions.prepare(
            self.engine,
            self.root,
            f.identity,
            self.w.event,
            self.key,
            clock=lambda: 100,
        )
        result = {}

        def request(method, path, payload):
            if method == "GET":
                return {"observed": bool(result), **result}, {}
            core = payload["request"]["proof"]["body"]["core"]
            result.update(
                sha=target_revision.commit_identity(core, action.policy, self.key, tree="5" * 40),
                ref=action.policy["integration_branch"],
                receipt=target_revision.receipt(core, action.policy, self.key, tree="5" * 40),
                already_observed=True,
                observed_target=core["target_head"],
                target_current=True,
            )
            return result, {}

        action.transport = Mock()
        action.transport.request.side_effect = request
        self.release = action.perform()
        github = Mock()
        github.ref.side_effect = lambda name: (
            self.release["sha"]
            if name == action.policy["integration_branch"]
            else self.release["observed_target"]
        )
        self.engine.github_factory = lambda root: github
        target_state.adopt(self.engine, self.root, self.release)
        self.policy = target_repo_authority.checked(
            action.payload("write"), self.w.ceiling, self.key
        )[2]
        doc = self.engine.load(self.root)
        doc.update(state="closing_integration_probe", paused=False)
        policy = publication_policy(
            self.engine.config, self.root, doc, journal=f.journal, control_key=self.key
        )
        doc["final_pr"] = {
            "head": self.release["sha"],
            "target_head": self.release["observed_target"],
            "pr": {"number": 99, "node_id": "PR_final"},
            "ci": {"state": "green", "head": self.release["sha"]},
            "policy_digest": contract.identity(policy),
        }
        self.engine.save(self.root, doc)
        self.writes, self.closed, self.lose_reply = [], {}, False
        fixture = self

        class Transport:
            def __init__(self, config, *args):
                self.config = {
                    k: v
                    for k, v in config.items()
                    if k not in {"epic_origin", "epic_delivery", "pr_draft"}
                }

            def scope(self):
                return {"kind": "github_app"}

            def request(self, method, path, payload):
                auth, _, _ = target_repo_authority.checked(payload, fixture.w.ceiling, fixture.key)
                target_repo_authority.owner_checked(
                    payload, fixture.w.ceiling, fixture.key, fixture.w.f.http
                )
                if method == "GET":
                    if auth["purpose"] != "observe":
                        raise AssertionError("Readback is not write authority")
                    return {"observed": bool(fixture.closed), **fixture.closed}, {}
                fixture.assertEqual(
                    (method, auth["operation"]), ("TARGET_REPO_PROBE_CLOSE", "probe-close")
                )
                fixture.writes.append(copy.deepcopy(payload))
                fixture.closed.update(
                    sha=fixture.release["sha"],
                    ref=fixture.engine.config["base_branch"],
                    state="closed",
                    pr=fixture.policy["probe"],
                )
                if fixture.lose_reply:
                    raise RemoteError("Accepted close ACK lost", unknown_outcome=True)
                return copy.deepcopy(fixture.closed), {}

        self.transport_patch = patch.object(target_repo_probe_client, "Transport", Transport)
        self.transport_patch.start()
        self.addCleanup(self.transport_patch.stop)

    def prepare(self):
        return target_repo_probe_client.Actions.prepare(
            self.engine,
            self.root,
            self.policy,
            self.w.f.identity,
            self.key,
            native_event=self.w.event,
            clock=lambda: 200,
        )

    def test_exact_close_and_repeat_use_one_typed_original_request(self):
        action = self.prepare()
        first = action.perform()
        self.assertEqual(self.prepare().perform(), first)
        self.assertEqual(len(self.writes), 1)
        self.assertEqual(first["pr"], self.policy["probe"])
        factory = target_probe_client.action_for(
            self.engine.config, self.w.f.journal, self.w.f.http, self.root, self.key
        )
        self.assertIsInstance(factory, target_repo_probe_client.Actions)
        self.w.f.f.registry.validate_checkpoint(
            self.w.f.journal, self.store.get()[1], control_key=self.key
        )
        with self.assertRaisesRegex(PolicyError, "versioned action"):
            target_probe_client.Actions(
                self.engine.config, self.w.f.journal, self.w.f.http, self.root, self.key
            )

    def test_lost_ack_signed_restore_observes_close_without_second_patch(self):
        self.lose_reply = True
        with self.assertRaises(RemoteError):
            self.prepare().perform()
        checkpoint = self.store.get()
        self.assertTrue(self.prepare().observation_only)
        f = self.w.f
        f.http.run["status"] = "failed"
        f.http.run["attempts"][0]["status"] = "failed"
        with tempfile.TemporaryDirectory() as temporary:
            state = Path(temporary)
            restored_result = restore_checkpoint(
                self.engine.config,
                state,
                self.store,
                f.http,
                Mock(),
                checkpoint_data=checkpoint,
                profiles=f.f.registry,
            )
            repeated = restore_checkpoint(
                self.engine.config,
                state,
                self.store,
                f.http,
                Mock(),
                checkpoint_data=checkpoint,
                profiles=f.f.registry,
            )
            self.assertEqual(restored_result["external_mutations"], 0)
            self.assertTrue(repeated["already_imported"])
            journal = Journal(state / "journal.sqlite3")
            try:
                self.assertEqual(
                    target_probe_client.action_for(
                        self.engine.config, journal, f.http, self.root, self.key
                    ).perform()["state"],
                    "closed",
                )
            finally:
                journal.close()
        self.assertEqual(len(self.writes), 1)

    def test_unstarted_close_renews_authority_without_changing_original_observer(self):
        action = self.prepare()
        original_observer = copy.deepcopy(action.payload("observe"))
        self.w.f.journal.before_effect = None
        with self.assertRaisesRegex(PolicyError, "write-ahead"):
            action.perform()
        self.assertEqual(self.writes, [])
        retried = self.prepare()
        self.assertFalse(retried.observation_only)
        self.assertEqual(retried.prepared, action.prepared)
        self.assertEqual(retried.payload("observe"), original_observer)
        self.assertEqual(retried.write_authority["body"]["issued_at"], 201)
        self.w.f.journal.before_effect = self.writer.save
        self.assertEqual(retried.perform()["state"], "closed")
        self.assertEqual(len(self.writes), 1)
