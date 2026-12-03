"""Approved paused graph is the sole source of semantic Jira write payloads."""

import json

from collegium_pipeline.jira_export import Export, issue_inputs, link_inputs, preview

from .ledger import Denied, digest, encoded


def operation(export, key):
    if type(export) is not Export or not isinstance(key, str):
        raise Denied("jira_plan_requires_export")
    plan = preview(export.engine, export.root, export.policy)
    doc = export.engine.load(export.root)
    record = doc.get("jira_export", {})
    if (
        plan != export.plan
        or record.get("plan_digest") != digest(plan)
        or export.record.get("plan_digest") != digest(plan)
    ):
        raise Denied("jira_plan_original_mapping_differ")
    issues = {spec["node"]: spec for spec in plan["issues"]}

    def mapped(node):
        spec = issues[node]
        state = record.get("issues", {}).get(node, {})
        if (
            state.get("state") != "verified"
            or state.get("marker") != spec["marker"]
            or not isinstance(state.get("id"), str)
            or not state["id"].isdigit()
            or not isinstance(state.get("key"), str)
            or not state["key"].startswith(export.policy["project_key"] + "-")
            or not state["key"].removeprefix(export.policy["project_key"] + "-").isdigit()
        ):
            raise Denied("jira_plan_requires_verified_mapping")
        return state["key"]

    if key.startswith("jira:create:") and key.removeprefix("jira:create:") in issues:
        node = key.removeprefix("jira:create:")
        inputs = issue_inputs(
            export.policy, issues[node], None if node == "epic" else mapped("epic")
        )
        kind, name = "jira_export_create", "createJiraIssue"
    else:
        links = [spec for spec in plan["links"] if key == "jira:link:" + digest(spec)]
        if len(links) != 1:
            raise Denied("jira_plan_unknown_write")
        spec = links[0]
        source, target = mapped(spec["from"]), mapped(spec["to"])
        if source == target:
            raise Denied("jira_plan_link_identity_collision")
        inputs = link_inputs(spec, source, target)
        kind, name = "jira_export_link", "createJiraIssueLink"
    return json.loads(
        encoded(
            {
                "kind": "broker",
                "run_id": export.root,
                "key": key,
                "operation": kind,
                "payload": {
                    "connection": "atlassian-rovo",
                    **(
                        {"mcp_binding_digest": digest(record["metered_mcp"])}
                        if "metered_mcp" in record
                        else {}
                    ),
                    "plan_digest": digest(plan),
                    "policy_digest": digest(export.policy),
                    "arguments": {
                        "cloudId": export.policy["cloud_id"],
                        "name": name,
                        "inputs": inputs,
                    },
                },
            }
        )
    )


def check(context, export, original):
    if (
        type(export) is not Export
        or export.engine.journal is not context.client.journal
        or export.root != original.get("run_id")
        or operation(export, original.get("key")) != original
    ):
        raise Denied("jira_plan_actual_write_differ")
