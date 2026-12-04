"""Checkpointed, manual export of an approved paused graph. No blind write retries."""

from .domain import PolicyError, digest
from .jira_epics import result_object


class ExportError(PolicyError):
    """Only fixed export validation messages, safe for native diagnostics."""


def preview(engine, root, policy):
    doc = engine.load(root)
    from .shutdown import requested

    if requested(engine.journal, root):
        raise ExportError("Cancelled/drained graph cannot export")
    link = doc.get("investigation_handoff", {})
    if (
        not doc.get("paused")
        or not link.get("approval_id")
        or link["approval_id"] not in policy["approval_ids"]
        or link.get("graph_digest") != digest(doc["graph"])
    ):
        raise ExportError("Export requires an allowed approved graph and paused delivery")
    nodes = [{"key": "epic", "task": doc["graph"]["epic"]}] + doc["graph"]["tickets"]
    scope = {"approval_id": link["approval_id"], "policy_digest": digest(policy)}
    issues = []
    for node in nodes:
        issues.append(
            {
                "node": node["key"],
                "marker": "collegium-export-" + digest({**scope, "node": node["key"]}),
                "type_id": policy["epic_type"] if node["key"] == "epic" else policy["task_type"],
                "summary": "[Collegium DEV service] " + node["task"]["title"][:220],
                "description": (
                    f"Collegium DEV service export; approval {link['approval_id']}; "
                    f"graph {link['graph_digest']}; node {node['key']}.\n\n"
                    + node["task"].get("requirements", "")
                ),
            }
        )
    return {
        **scope,
        "run_id": root,
        "graph_digest": link["graph_digest"],
        "project": policy["project_key"],
        "issues": issues,
        "links": [
            {"from": dep, "to": node["key"], "type": policy["link_type"]}
            for node in doc["graph"]["tickets"]
            for dep in node["depends_on"]
        ],
    }


def issue_inputs(policy, spec, parent):
    """The exact legacy write shape, shared with aggregate semantic admission."""
    inputs = {
        "projectKey": policy["project_key"],
        "issueType": "Epic" if spec["node"] == "epic" else "Task",
        "summary": spec["summary"],
        "description": spec["description"],
        "labels": [policy["service_label"], spec["marker"]],
    }
    if parent:
        inputs["parent"] = parent
    else:
        inputs["additional_fields"] = policy["epic_fields"]
    return inputs


def link_inputs(spec, source, target):
    return {"linkType": spec["type"], "inwardIssue": source, "outwardIssue": target}


def response_object(tool, value):
    value = result_object(value)
    # Atlassian primary tools return raw entities in structuredContent issues.nodes;
    # text content and empty searches retain the REST-shaped envelope.
    collection = value.get("issues")
    if isinstance(collection, dict) and isinstance(collection.get("nodes"), list):
        nodes = collection["nodes"]
        if tool == "searchJiraIssuesUsingJql":
            page = collection.get("pageInfo", {})
            if type(page.get("hasNextPage")) is not bool:
                raise ExportError("Jira structured search has no pagination proof")
            return {
                "issues": nodes,
                "isLast": not page["hasNextPage"],
                "nextPageToken": page.get("endCursor"),
            }
        if len(nodes) != 1 or not isinstance(nodes[0], dict):
            raise ExportError("Jira response has no unique issue")
        return nodes[0]
    return value


class Export:
    def __init__(self, engine, root, policy, connection, *, guard=None):
        self.engine, self.root, self.policy, self.connection = engine, root, policy, connection
        self.guard = guard
        self.plan = preview(engine, root, policy)
        self.doc = engine.load(root)
        self.record = self.doc.setdefault(
            "jira_export", {"plan_digest": digest(self.plan), "issues": {}, "links": {}}
        )
        if self.record["plan_digest"] != digest(self.plan):
            raise ExportError("Jira export policy/graph changed; preserve the original mapping")

    def save(self):
        self.engine.save(self.root, self.doc)
        self.engine.journal.checkpoint({"kind": "tick", "run_id": self.root})

    def call(self, tool, **inputs):
        if self.guard is not None and tool not in {"getJiraIssue", "searchJiraIssuesUsingJql"}:
            raise ExportError("Metered Jira export reads cannot bypass the guarded writer")
        return response_object(
            tool, self.connection.call(tool, cloudId=self.policy["cloud_id"], **inputs)
        )

    def issue(self, key):
        return self.call(
            "getJiraIssue",
            issueIdOrKey=key,
            fields=["summary", "project", "issuetype", "labels", "parent", "issuelinks"],
            view="full",
            responseContentFormat="html",
        )

    def verify(self, issue, spec, parent):
        f = issue.get("fields", {})
        if (
            not issue.get("id")
            or not issue.get("key")
            or str(f.get("project", {}).get("id")) != self.policy["project_id"]
            or str(f.get("issuetype", {}).get("id")) != spec["type_id"]
            or spec["marker"] not in f.get("labels", [])
            or (parent and f.get("parent", {}).get("key") != parent)
        ):
            raise ExportError("Jira issue does not match its immutable export identity/parent")
        return {"id": str(issue["id"]), "key": issue["key"]}

    def search(self, spec):
        matches, token, seen = [], None, set()
        while True:
            args = {"nextPageToken": token} if token else {}
            page = self.call(
                "searchJiraIssuesUsingJql",
                jql=f'project = "{self.policy["project_key"]}" AND labels = "{spec["marker"]}"',
                fields=["id", "key"],
                maxResults=100,
                view="full",
                **args,
            )
            if not isinstance(page.get("issues"), list):
                raise ExportError("Jira export search is incomplete")
            matches.extend(page["issues"])
            if len(matches) > 1:
                raise ExportError("Multiple Jira issues have the same export marker")
            token = page.get("nextPageToken")
            if page.get("isLast") is True:
                return matches
            if not token or token in seen:
                raise ExportError("Jira export search pagination is incomplete")
            seen.add(token)

    def create(self, spec, parent):
        if self.guard is not None:
            return self.guard.create(self, spec, parent)
        state = self.record["issues"].get(spec["node"], {})
        if state.get("key"):
            found = self.verify(self.issue(state["key"]), spec, parent)
            if found != {k: state[k] for k in ("id", "key")}:
                raise ExportError("Jira immutable ID changed")
        else:
            matches = self.search(spec)
            if matches:
                found = self.verify(self.issue(matches[0]["key"]), spec, parent)
            elif state and state.get("state") != "not_started":
                self.record["state"] = "reconciling"
                self.save()
                return None
            else:
                # Durable intent precedes the write, including requests with lost replies.
                self.record["issues"][spec["node"]] = {
                    "state": "creating",
                    "marker": spec["marker"],
                }
                self.save()
                inputs = issue_inputs(self.policy, spec, parent)
                created = self.call("executeWrite", name="createJiraIssue", inputs=inputs)
                # Keep a returned identity before a verification read can fail/indexing can lag.
                if not created.get("id") or not created.get("key"):
                    raise ExportError("Jira create reply uncertain; reconcile marker without retry")
                self.record["issues"][spec["node"]].update(
                    id=str(created["id"]), key=created["key"], state="created"
                )
                self.save()
                found = self.verify(self.issue(created["key"]), spec, parent)
        self.record["issues"][spec["node"]] = {
            **found,
            "marker": spec["marker"],
            "state": "verified",
        }
        self.save()
        return found["key"]

    def linked(self, source, target):
        links = self.issue(source).get("fields", {}).get("issuelinks", [])
        if not isinstance(links, list):
            raise ExportError("Jira link readback is incomplete")
        matches = [
            link
            for link in links
            if str(link.get("type", {}).get("id")) == self.policy["link_type_id"]
            and link.get("outwardIssue", {}).get("key") == target
        ]
        if len(matches) > 1:
            raise ExportError("Duplicate dependency links exist")
        return bool(matches)

    def run(self):
        epic = None
        self.record["state"] = "exporting"
        for spec in self.plan["issues"]:
            key = self.create(spec, epic)
            if key is None:
                return self.record
            if spec["node"] == "epic":
                epic = key
        for spec in self.plan["links"]:
            if self.guard is not None:
                self.guard.link(self, spec)
                continue
            marker = digest(spec)
            source = self.record["issues"][spec["from"]]["key"]
            target = self.record["issues"][spec["to"]]["key"]
            if not self.linked(source, target):
                if marker in self.record["links"]:
                    self.record["state"] = "reconciling"
                    self.save()
                    return self.record
                self.record["links"][marker] = {**spec, "state": "creating"}
                self.save()
                self.call(
                    "executeWrite",
                    name="createJiraIssueLink",
                    inputs=link_inputs(spec, source, target),
                )
                if not self.linked(source, target):
                    self.record["state"] = "reconciling"
                    self.save()
                    return self.record
            self.record["links"][marker] = {**spec, "state": "verified"}
            self.save()
        if self.guard is not None:
            self.guard.finish(self)
        self.record["state"] = "verified"
        self.save()
        return self.record


def reconcile_denial(engine, event, policy, checkpoint, http, identity):
    import json

    from .decision_handoff import person_run

    person_run(http, identity, event)
    plan = preview(engine, event["run_id"], policy)
    if event["plan_digest"] != digest(plan):
        raise ExportError("Denial reconciliation requires the original export plan")
    doc = engine.load(event["run_id"])
    record = doc.get("jira_export", {})
    proof = record.get("refused_creates", {}).get(event["denied_run"])
    if proof:
        return proof
    origin = checkpoint["identity"]
    if (
        origin["automation_id"] != identity["automation_id"]
        or origin["run_id"] != event["denied_run"]
        or checkpoint["operation"] != {"kind": "tick", "run_id": event["run_id"]}
        or record.get("plan_digest") != digest(plan)
    ):
        raise ExportError("Denied write is not the latest checkpoint origin")
    original = {k: v for k, v in event.items() if k != "denied_run"}
    original["operation"] = "export-jira"
    native = person_run(http, origin, original, status="failed")
    tail = native.get("output_tail", "")
    prefix = "lap_mcp.HttpError: HTTP 403: "
    lines = [line[len(prefix) :] for line in tail.splitlines() if line.startswith(prefix)]
    if len(lines) != 1:
        raise ExportError("No definitive native scope refusal; keep pending intent")
    error = json.loads(lines[0]).get("error", {})
    if error.get("code") != -32000 or error.get("message") != (
        'Insufficient scope for "createJiraIssue". '
        "Re-authorize the Atlassian MCP server to grant: write:jira:agent-interface."
    ):
        raise ExportError("Native failure does not prove the create was refused")
    pending = [
        (node, value)
        for node, value in record.get("issues", {}).items()
        if value.get("state") == "creating" and not value.get("id") and not value.get("key")
    ]
    if len(pending) != 1:
        raise ExportError("Scope refusal has no single pending create")
    node, state = pending[0]
    spec = next((s for s in plan["issues"] if s["node"] == node), None)
    if not spec or state.get("marker") != spec["marker"]:
        raise ExportError("Pending create marker differs")
    proof = {
        "node": node,
        "origin": origin,
        "plan_digest": digest(plan),
        "native_output_digest": digest(tail),
        "reason": "native_oauth_scope_refused",
    }
    record.setdefault("refused_creates", {})[event["denied_run"]] = proof
    state["state"] = "not_started"
    engine.save(event["run_id"], doc)
    engine.journal.checkpoint({"kind": "tick", "run_id": event["run_id"]})
    return proof


def _dispatch(engine, event, policy, journal, http, identity):
    import json

    from .decision_handoff import person_run

    if event.get("profile") != "working" or not policy:
        raise ExportError("Jira export requires its installed working policy")
    root = event["run_id"]
    aggregate = getattr(journal, "aggregate_native_controller", None)
    config = getattr(engine, "config", None)
    if isinstance(config, dict) and "aggregate_admission" in config and aggregate is None:
        raise ExportError("Metered Jira export requires its configured native controller")
    if aggregate is not None and event["operation"] == "reconcile-jira":
        raise ExportError("Metered Jira denial cannot rearm an original write")
    held = False
    plan = preview(engine, root, policy)
    if event["operation"] == "reconcile-jira":
        _, checkpoint = journal.before_effect.__self__.checkpoints.get()
        value = {
            "refused_create": reconcile_denial(engine, event, policy, checkpoint, http, identity)
        }
    elif event["operation"] == "export-preview":
        value = {"plan": plan, "plan_digest": digest(plan)}
    else:
        from lap_mcp import connection

        person_run(http, identity, event)
        if event["plan_digest"] != digest(plan):
            raise ExportError("Jira export plan differs from reviewed preview")
        export = Export(engine, root, policy, connection("atlassian-rovo"))
        if aggregate is None:
            value = {"export": export.run()}
        else:
            from scripts.aggregate.jira_export import run

            from .domain import AdmissionHeld

            try:
                value = {"export": run(export, aggregate)}
            except AdmissionHeld as exc:
                reason = str(exc)
                if export.record.get("state") != "not_started":
                    export.record["state"] = (
                        "reconciling"
                        if "reconciliation" in reason or "readback" in reason
                        else "waiting_jira_admission"
                    )
                export.save()
                value = {"export": export.record, "admission": {"state": "held", "reason": reason}}
                held = True
    journal.checkpoint({"kind": "tick", "run_id": root})
    print(
        "COLLEGIUM_EPIC_RESULT="
        + json.dumps({"run_id": root, **value, "agent_started": False, "paused": True})
    )
    return 2 if held else 0


def dispatch(engine, event, policy, journal, http, identity):
    import json

    try:
        return _dispatch(engine, event, policy, journal, http, identity)
    except ExportError as exc:
        print("COLLEGIUM_JIRA_EXPORT_ERROR=" + json.dumps({"reason": str(exc)}))
        raise
