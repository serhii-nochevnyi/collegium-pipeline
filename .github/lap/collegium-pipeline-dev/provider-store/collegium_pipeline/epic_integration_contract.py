"""Standalone signed integration contract shared by the controller and App broker."""

import hashlib
import hmac
import json
import re
from uuid import UUID


def encoded(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


def identity(value):
    return hashlib.sha256(encoded(value)).hexdigest()


def signed(body, key):
    return {"body": body, "mac": hmac.new(key.encode(), encoded(body), hashlib.sha256).hexdigest()}


def uuid(value):
    if not isinstance(value, str) or str(UUID(value)) != value:
        raise ValueError("Integration identity must be a canonical UUID")
    return value


def sha(value, size=40):
    if not isinstance(value, str) or not re.fullmatch(r"[a-f0-9]{" + str(size) + "}", value):
        raise ValueError("Integration evidence needs a full immutable digest")
    return value


def paths_checked(paths, allowed):
    if not isinstance(paths, list) or not paths or len(paths) > 100:
        raise ValueError("Integration paths must be bounded and explicit")
    for path in paths:
        if (
            not isinstance(path, str)
            or not path
            or "\\" in path
            or any(ord(c) < 32 for c in path)
            or any(p in {"", ".", "..", ".git"} for p in path.rstrip("/").split("/"))
            or not any(path == a or a.endswith("/") and path.startswith(a) for a in allowed)
        ):
            raise ValueError("Integration path leaves its configured scope")
    return paths


def policy_checked(policy, scope):
    native = policy.get("schema_version") == "epic-integration-policy/v2"
    fields = {
        "schema_version",
        "owner",
        "repository",
        "repository_id",
        "integration_branch",
        "final_branch",
        "allowed_paths",
        "required_checks",
    }
    if native:
        fields |= {"server", "project_id", "child_refresh", "ci_probe"}
    if set(policy) != fields or policy["schema_version"] not in {
        "epic-integration-policy/v1",
        "epic-integration-policy/v2",
    }:
        raise ValueError("Explicit integration-only policy required")
    if native and (
        policy["server"] != "https://agentic-platform.infrateam-dev.xyz"
        or not re.fullmatch(r"prj_[a-f0-9]{32}", policy["project_id"])
        or policy["child_refresh"] is not True
        or policy["ci_probe"] is not True
    ):
        raise ValueError("Native integration policy requires its exact DEV project")
    branch = "collegium-integration/" + uuid(
        policy["integration_branch"].removeprefix("collegium-integration/")
    )
    if (
        branch != policy["integration_branch"]
        or policy["final_branch"] == branch
        or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._/-]{0,199}", policy["final_branch"])
        or any(p in {"", ".", ".."} for p in policy["final_branch"].split("/"))
        or ".." in policy["final_branch"]
        or policy["final_branch"].endswith((".lock", ".", "/"))
        or not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", policy["repository"])
        or type(policy["repository_id"]) is not int
        or policy["repository_id"] <= 0
        or not re.fullmatch(r"aut_[a-f0-9]{32}", policy["owner"])
        or scope
        != {
            "repository": policy["repository"],
            "base_branch": branch,
            "allowed_paths": policy["allowed_paths"],
        }
        or not isinstance(policy["required_checks"], list)
        or not policy["required_checks"]
        or any(
            not isinstance(n, dict)
            or set(n) != {"name", "app_slug"}
            or not isinstance(n["name"], str)
            or not n["name"]
            or not isinstance(n["app_slug"], str)
            or not n["app_slug"]
            for n in policy["required_checks"]
        )
    ):
        raise ValueError("Integration policy scope or target differs")
    paths_checked(policy["allowed_paths"], policy["allowed_paths"])
    return policy


def normalized_graph(graph, allowed):
    return {
        **graph,
        "tickets": sorted(
            [
                {
                    **row,
                    "paths": sorted(set(row["paths"] or allowed)),
                    "depends_on": sorted(row["depends_on"]),
                    "resources": None
                    if row["resources"] is None
                    else sorted(set(row["resources"])),
                }
                for row in graph["tickets"]
            ],
            key=lambda row: row["key"],
        ),
    }


def graph_checked(graph, children, policy):
    if (
        not isinstance(graph, dict)
        or set(graph) != {"schema_version", "version", "strategy", "epic", "tickets"}
        or graph["schema_version"] != "epic/v1"
        or graph["version"] != 1
        or graph["strategy"] != "integration_branch"
        or not isinstance(graph["tickets"], list)
        or not 1 <= len(graph["tickets"]) <= 100
        or not isinstance(children, dict)
    ):
        raise ValueError("Integration requires its accepted bounded DAG")
    rows = {}
    for row in graph["tickets"]:
        if (
            not isinstance(row, dict)
            or set(row) != {"key", "task", "depends_on", "paths", "resources"}
            or not isinstance(row["key"], str)
            or not re.fullmatch(r"[A-Za-z0-9_.-]{1,100}", row["key"])
            or row["key"] in rows
            or not isinstance(row["depends_on"], list)
            or any(not isinstance(d, str) for d in row["depends_on"])
        ):
            raise ValueError("Integration graph node identity differs")
        rows[row["key"]] = row
        paths_checked(row["paths"], policy["allowed_paths"])
    if set(children) != set(rows) or len(set(children.values())) != len(children):
        raise ValueError("Integration children must bind every accepted node exactly once")
    for child in children.values():
        uuid(child)
    for task in [graph["epic"], *[r["task"] for r in rows.values()]]:
        if not isinstance(task, dict) or task.get("repository") != policy["repository"]:
            raise ValueError("Integration graph crosses repositories")
    seen = set()
    while True:
        ready = {k for k, r in rows.items() if k not in seen and set(r["depends_on"]) <= seen}
        if not ready:
            break
        seen |= ready
    if seen != set(rows):
        raise ValueError("Integration dependency graph is incomplete or cyclic")
    return rows


def verified(proof, policy, key, *, max_bytes=180000):
    if (
        not key
        or not isinstance(proof, dict)
        or set(proof) != {"body", "mac"}
        or not isinstance(proof["body"], dict)
        or len(encoded(proof)) > max_bytes
    ):
        raise ValueError("Bounded signed integration proof required")
    body = proof["body"]
    if not hmac.compare_digest(str(proof["mac"]), signed(body, key)["mac"]):
        raise ValueError("Integration proof authentication failed")
    native = policy["schema_version"] == "epic-integration-policy/v2"
    fields = {
        "schema_version",
        "owner",
        "epic_id",
        "graph",
        "children",
        "graph_digest",
        "config_digest",
        "policy_digest",
        "action",
        "action_id",
        "issued_at",
        "expires_at",
    }
    if native:
        fields |= {"native_identity", "bootstrap", "purpose"}
    if (
        set(body) != fields
        or body["schema_version"]
        != ("epic-integration-action/v2" if native else "epic-integration-action/v1")
        or body["owner"] != policy["owner"]
        or type(body["issued_at"]) is not int
        or type(body["expires_at"]) is not int
        or not 0 < body["expires_at"] - body["issued_at"] <= 7200
    ):
        raise ValueError("Integration proof authority differs")
    if native:
        if body["purpose"] not in {"observe", "write"}:
            raise ValueError("Native proof must declare read or write authority")
        caller = body["native_identity"]
        if (
            not isinstance(caller, dict)
            or set(caller) != {"automation_id", "run_id", "attempt_id"}
            or caller["automation_id"] != policy["owner"]
            or not re.fullmatch(r"run_[A-Za-z0-9]+", caller.get("run_id", ""))
            or not re.fullmatch(r"att_[A-Za-z0-9]+", caller.get("attempt_id", ""))
        ):
            raise ValueError("Native integration caller identity differs")
        bootstrap = body["bootstrap"]
        if (
            not isinstance(bootstrap, dict)
            or set(bootstrap) != {"kind", "expected_head", "target_head", "previous_closed"}
            or bootstrap["kind"] != "ensure"
            or bootstrap["target_head"] != body["action"].get("target_head")
        ):
            raise ValueError("Native integration requires its frozen bootstrap")
        sha(bootstrap["target_head"])
        if bootstrap["expected_head"] is not None:
            sha(bootstrap["expected_head"])
        if body["action"].get("kind") == "ensure" and body["action"] != bootstrap:
            raise ValueError("Native seed action changed after admission")
    if body["policy_digest"] != identity(policy):
        raise ValueError("Integration proof belongs to another installed policy")
    uuid(body["epic_id"])
    sha(body["config_digest"], 64)
    if body["graph_digest"] != identity(body["graph"]):
        raise ValueError("Integration graph digest differs")
    graph_checked(body["graph"], body["children"], policy)
    keys = ["epic_id", "graph_digest", "config_digest", "policy_digest", "action"]
    if native:
        keys.append("bootstrap")
    if body["action_id"] != identity({k: body[k] for k in keys}):
        raise ValueError("Integration action identity differs")
    return body


def workflow_evidence(read, prefix, head, number):
    """Select this PR's suites, never an earlier child's green checks on the SHA."""
    runs = read(prefix + "/actions/runs?event=pull_request&head_sha=" + head + "&per_page=100")
    checks = read(prefix + "/commits/" + head + "/check-runs?per_page=100&filter=all")
    statuses = read(prefix + "/commits/" + head + "/statuses?per_page=100")
    if (
        runs.get("total_count", 101) > 100
        or checks.get("total_count", 101) > 100
        or len(statuses) >= 100
    ):
        raise ValueError("PR workflow evidence is incomplete")
    runs = [
        r
        for r in runs["workflow_runs"]
        if r.get("head_sha") == head
        and r.get("event") == "pull_request"
        and any(p.get("number") == number for p in r.get("pull_requests", []))
    ]
    suites = {r["check_suite_id"] for r in runs}
    selected = [c for c in checks["check_runs"] if c.get("check_suite", {}).get("id") in suites]
    return runs, selected, statuses
