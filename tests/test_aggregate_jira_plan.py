"""Semantic identities derive from approved graph; never from caller write fields."""

import copy
import unittest
from unittest.mock import Mock

import test_jira_export as legacy

from collegium_pipeline.domain import PolicyError
from collegium_pipeline.jira_export import Export, issue_inputs, link_inputs
from scripts.aggregate import jira_plan
from scripts.aggregate.ledger import Denied, digest


class JiraPlanTests(unittest.TestCase):
    setUp = legacy.JiraExportTests.setUp
    save = legacy.JiraExportTests.save
    call = legacy.JiraExportTests.call

    def export(self):
        value = Export(self.engine, "root", self.policy, self.connection)
        value.save()
        return value

    def context(self):
        return Mock(client=Mock(journal=self.engine.journal))

    def test_create_identities_preserve_legacy_fields_and_preview(self):
        export = self.export()
        plan = copy.deepcopy(export.plan)
        first = jira_plan.operation(export, "jira:create:epic")
        self.assertEqual(
            first["payload"]["arguments"]["inputs"],
            issue_inputs(self.policy, plan["issues"][0], None),
        )
        with self.assertRaisesRegex(Denied, "verified_mapping"):
            jira_plan.operation(export, "jira:create:A")
        export.run()
        child = jira_plan.operation(export, "jira:create:A")
        self.assertEqual(
            child["payload"]["arguments"]["inputs"],
            issue_inputs(self.policy, plan["issues"][1], "SNTEST1-1"),
        )
        self.assertEqual(first, jira_plan.operation(export, "jira:create:epic"))
        self.assertEqual(plan, export.plan)
        jira_plan.check(self.context(), export, child)
        self.assertEqual(self.writes, 4)

    def test_dependency_identity_uses_verified_export_mapping(self):
        export = self.export()
        spec = export.plan["links"][0]
        key = "jira:link:" + digest(spec)
        with self.assertRaisesRegex(Denied, "verified_mapping"):
            jira_plan.operation(export, key)
        export.run()
        link = jira_plan.operation(export, key)
        self.assertEqual(link["operation"], "jira_export_link")
        self.assertEqual(
            link["payload"]["arguments"]["inputs"], link_inputs(spec, "SNTEST1-2", "SNTEST1-3")
        )
        self.doc["jira_export"]["issues"]["B"]["key"] = "SNTEST1-2"
        with self.assertRaisesRegex(Denied, "identity_collision"):
            jira_plan.operation(export, key)

    def test_changed_write_graph_policy_or_journal_refused(self):
        export = self.export()
        original = jira_plan.operation(export, "jira:create:epic")
        changed = copy.deepcopy(original)
        changed["payload"]["arguments"]["inputs"]["projectKey"] = "OTHER"
        with self.assertRaisesRegex(Denied, "actual_write_differ"):
            jira_plan.check(self.context(), export, changed)
        with self.assertRaisesRegex(Denied, "actual_write_differ"):
            jira_plan.check(Mock(client=Mock(journal=Mock())), export, original)
        self.doc["paused"] = False
        with self.assertRaises(PolicyError):
            jira_plan.check(self.context(), export, original)
        self.doc["paused"] = True
        export.policy["service_label"] = "changed"
        with self.assertRaisesRegex(Denied, "original_mapping_differ"):
            jira_plan.check(self.context(), export, original)
