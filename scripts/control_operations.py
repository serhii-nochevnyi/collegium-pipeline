"""Read-only operations view over fixed native checkpoint sources.

This view never restores live state, launches a worker, evaluates a prompt or
turns cached CI/review into acceptance authority. All text outside the typed
metadata projection remains in the journal and is never returned here.
"""

import base64
import hashlib
import json
import lzma
import re
import sqlite3
import subprocess
import tarfile
import tempfile
import time
import zlib
from concurrent.futures import ThreadPoolExecutor
from copy import copy
from pathlib import Path
from uuid import UUID

from collegium_pipeline.checkpoint_codec import unpack
from collegium_pipeline.credentials import DEV_SERVER
from collegium_pipeline.domain import BASE_ROUTES, PolicyError
from collegium_pipeline.recovery import store_binding_matches

MAX_REPLY = 22000
MAX_ROWS = 20
MAX_SOURCES = 8
TERMINAL = {"ready_for_acceptance", "cancelled", "drained", "failed", "blocked"}


STATES = set(
    "admitted queued planning plan_review implementing validating reviewing fixing "
    "publishing opening_pr waiting_ci ready_for_acceptance failed blocked cancelled drained "
    "blocked_children blocked_dependency waiting_final_target_refresh running merged "
    "waiting_integration_probe waiting_prerequisite_evidence publishing_final_pr "
    "waiting_integration_ci integration_validation integration_review "
    "retrying_integration_validation retrying_integration_review "
    "assessing researching synthesizing investigation_review needs_input "
    "ready_for_decision decision_approved ready_for_handoff paused awaiting_merge "
    "waiting_integration_capacity waiting_integration_revalidation waiting_final_pr_ci "
    "closing_integration_probe waiting_base_refresh awaiting_external_merge "
    "integrating_validating integrating_reviewing retrying_integration_validating "
    "retrying_integration_reviewing".split()
)


def choice(value, allowed):
    return value if isinstance(value, str) and value in allowed else None


def hex_value(value, length):
    return (
        value
        if isinstance(value, str) and re.fullmatch(r"[a-f0-9]{" + str(length) + "}", value)
        else None
    )


def graph_key(value):
    return (
        value if isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9_.-]{1,100}", value) else None
    )


def worker_stage(source_id):
    parts = source_id.split(":")[1:]
    if len(parts) >= 3 and parts[0] == "epic":
        return choice(parts[2], {"validating", "reviewing"})
    if len(parts) >= 2 and parts[0] == "investigation":
        return choice(
            parts[1], {"assessing", "researching", "synthesizing", "investigation_review"}
        )
    return (
        choice(
            parts[1],
            {"planning", "plan_review", "implementing", "validating", "reviewing", "fixing"},
        )
        if len(parts) >= 2
        else None
    )


def native_id(value, prefixes):
    return value if any(identifier(value, p) for p in prefixes) else None


def identifier(value, prefix):
    return isinstance(value, str) and re.fullmatch(prefix + r"_[0-9a-f]{32}", value) is not None


def uuid(value):
    try:
        return isinstance(value, str) and str(UUID(value)) == value
    except ValueError:
        return False


def label(value, limit=160):
    return (
        value
        if isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9_.:/-]{1," + str(limit) + "}", value)
        else None
    )


def mapping(value):
    return value if isinstance(value, dict) else {}


def number(value):
    return value if type(value) is int and value >= 0 else None


def source_checked(source, scope):
    binding = source.get("binding") if isinstance(source, dict) else None
    if (
        not isinstance(source, dict)
        or set(source) != {"binding", "namespace"}
        or source["namespace"] not in {"delivery", "service", "diagnostic"}
        or not isinstance(binding, dict)
        or set(binding) != {"automation_id", "approved_digest", "owner"}
        or not identifier(binding["automation_id"], "aut")
        or not identifier(binding["owner"], "aut")
        or binding["owner"] not in scope["owners"]
        or not isinstance(binding["approved_digest"], str)
        or not re.fullmatch(r"[0-9a-f]{64}", binding["approved_digest"])
    ):
        raise PolicyError("Operations source differs from its fixed scope")
    return binding


def read_source(source, scope, http, directory, *, deadline=None):
    """Use only Viewer GETs; capture bytes before resolving the producer history."""
    http = copy(http)
    deadline = deadline if deadline is not None else time.monotonic() + 20

    def get(path):
        if deadline - time.monotonic() < 8:
            raise PolicyError("Operations capture observation window exhausted")
        previous = getattr(http, "timeout", 3)
        http.timeout = min(previous, 3) if type(previous) in (int, float) else 3
        try:
            return http.request("GET", path)
        finally:
            http.timeout = previous

    binding = source_checked(source, scope)
    if scope["server"] != DEV_SERVER or getattr(http, "origin", None) != DEV_SERVER:
        raise PolicyError("Operations sources require their exact DEV origin")
    path = "/api/automations/" + binding["automation_id"]
    row, _ = get(path)
    code, _ = get(path + "/code")
    target = row.get("target") or {}
    if (
        row.get("id") != binding["automation_id"]
        or row.get("project_id") != scope["project_id"]
        or row.get("status") != "paused"
        or not store_binding_matches(row, code, binding["approved_digest"])
        or target.get("kind") != "script"
        or target.get("secrets") != ["project/PIPELINE_CONTROL_KEY"]
        or any(target.get(k) for k in ("repositories", "mcp_servers", "variables"))
    ):
        raise PolicyError("Operations cannot read an unapproved checkpoint store")
    revisions, _ = get(path + "/state/versions")
    current = [v for v in revisions["versions"] if v.get("is_current")]
    if not current and revisions.get("current") is None:
        return None, {"state": "no_committed_history", "store": binding["automation_id"]}
    if len(current) != 1 or type(current[0].get("version")) is not int or current[0]["version"] < 1:
        raise PolicyError("Operations needs one exact committed state version")
    state = current[0]
    if not identifier(state.get("written_by_attempt"), "att"):
        raise PolicyError("Operations state has no native producer")
    archive = directory / "state.tar"
    config = ["url=" + json.dumps(DEV_SERVER + path + "/state?version=" + str(state["version"]))]
    config += ["header=" + json.dumps(k + ": " + v) for k, v in http.headers.items()]
    window = min(5, deadline - time.monotonic() - 5)
    if window < 3:
        raise PolicyError("Operations capture observation window exhausted")
    reply = subprocess.run(
        [
            "curl",
            "--disable",
            "--silent",
            "--show-error",
            "--fail",
            "--max-time",
            str(window),
            "--max-filesize",
            "6000000",
            "--output",
            str(archive),
            "--config",
            "-",
        ],
        input="\n".join(config) + "\n",
        capture_output=True,
        text=True,
        timeout=window + 5,
    )
    if reply.returncode:
        raise PolicyError("Pinned operations state could not be captured")
    history, _ = get(path + "/runs?limit=32")
    producer = None
    for candidate in history["runs"]:
        detail, _ = get(path + "/runs/" + candidate["id"])
        if any(a.get("id") == state["written_by_attempt"] for a in detail.get("attempts", [])):
            producer = detail
            break
    if (
        not producer
        or producer.get("automation_id") != binding["automation_id"]
        or producer.get("code_ref") != "v" + str(code["current"]["version"])
        or producer.get("status") not in {"succeeded", "failed", "cancelled"}
    ):
        raise PolicyError("Operations state producer differs from the frozen native code")
    prefix = "checkpoints/" + source["namespace"] + "/"
    with tarfile.open(archive) as value:
        members = value.getmembers()
        if len(members) > 4096 or len({m.name for m in members}) != len(members):
            raise PolicyError("Operations state archive members differ")
        head_member = value.getmember(prefix + "head.json")
        if not head_member.isfile() or head_member.size > 4096:
            raise PolicyError("Operations checkpoint head differs")
        head = json.load(value.extractfile(head_member))
        if (
            type(head.get("size")) is not int
            or not 0 < head["size"] <= 5000000
            or not isinstance(head.get("checkpoint"), str)
            or not re.fullmatch(r"[0-9a-f]{64}", head["checkpoint"])
        ):
            raise PolicyError("Operations checkpoint size or identity differs")
        parts = []
        for n in range((head["size"] + 119999) // 120000):
            member = value.getmember(prefix + head["checkpoint"] + "/" + str(n))
            if not member.isfile() or not 0 < member.size <= 120000:
                raise PolicyError("Operations checkpoint part differs")
            parts.append(value.extractfile(member).read())
    data = b"".join(parts)
    if len(data) != head["size"] or hashlib.sha256(data).hexdigest() != head["checkpoint"]:
        raise PolicyError("Operations checkpoint content digest differs")
    snapshot = unpack(data)
    if (
        snapshot.get("schema_version") not in {"checkpoint/v1", "checkpoint/v2"}
        or snapshot.get("identity", {}).get("automation_id") != binding["owner"]
    ):
        raise PolicyError("Operations checkpoint belongs to another native owner")
    journal = base64.b64decode(snapshot["journal"], validate=True)
    after, _ = get(path + "/code")
    if after["current"] != code["current"]:
        raise PolicyError("Checkpoint code moved during operations capture")
    evidence = {
        "state": "captured",
        "store": binding["automation_id"],
        "owner": binding["owner"],
        "version": state["version"],
        "committed_at_ms": state["committed_at"],
        "producer_run": producer["id"],
        "producer_attempt": state["written_by_attempt"],
        "code_ref": producer["code_ref"],
        "checkpoint": head["checkpoint"],
        "authentication": "platform_state_provenance",
        "mac_verified": False,
    }
    return journal, evidence


def action(doc, state):
    if state in {"cancelled", "drained"}:
        return "none"
    hold = mapping(doc.get("finalization_hold"))
    if hold:
        return (
            hold.get("required_action")
            if hold.get("required_action")
            in {"review_target_revision", "check_target_access", "review_new_target_policy"}
            else "inspect_original_evidence"
        )
    if mapping(doc.get("observation_window")).get("state") == "exhausted":
        return "resume_original_run"
    if state in {"ready_for_decision", "decision_approved"}:
        return "review_investigation_decision"
    if state == "ready_for_acceptance":
        return "review_acceptance_evidence"
    if state in {"blocked", "failed", "blocked_children"}:
        return "inspect_original_evidence"
    return "observe"


def analyze(connection, evidence, *, now=time.time):
    """Project typed metadata only; never return prompts, errors or artifact bodies."""
    connection.row_factory = sqlite3.Row
    tables = {r[0] for r in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if not {"runs", "events"} <= tables:
        raise PolicyError("Operations journal has no canonical run schema")
    runs = {r["id"]: dict(r) for r in connection.execute("SELECT * FROM runs")}
    docs, parents = {}, {}
    for table, lane in (
        ("deliveries", "ticket"),
        ("epics", "epic"),
        ("investigations", "investigate"),
    ):
        if table not in tables:
            continue
        for row in connection.execute("SELECT run_id,document FROM " + table):
            if row["run_id"] not in runs or not uuid(row["run_id"]) or row["run_id"] in docs:
                raise PolicyError("Operations canonical document identity differs")
            document = json.loads(row["document"])
            docs[row["run_id"]] = (lane, document)
            if lane == "epic":
                for node in document["nodes"].values():
                    parents.setdefault(node["run_id"], []).append(row["run_id"])
    routes, launches, admitted, starts, ci_records = {}, {}, {}, {}, {}
    for event in connection.execute(
        "SELECT run_id,kind,data FROM events "
        "WHERE kind IN ('admitted','dispatch_request','launched','epic_start','ci_observed') "
        "ORDER BY sequence"
    ):
        data = json.loads(event["data"])
        if event["kind"] == "admitted":
            admitted.setdefault(event["run_id"], data)
        elif event["kind"] == "epic_start":
            starts.setdefault(event["run_id"], data.get("started_at"))
        elif event["kind"] == "ci_observed":
            ci_records[(event["run_id"], data.get("head"))] = data
        elif event["kind"] == "dispatch_request":
            binding = data["request"].get("binding") or {}
            routes[(event["run_id"], data.get("intent"))] = {"binding": binding}
        else:
            launches[(event["run_id"], data.get("intent"))] = data
    for root, admission in admitted.items():
        if root not in docs and root in runs and uuid(root):
            purpose = admission.get("purpose")
            if purpose in {"delivery", "epic", "investigation"}:
                lane = {"delivery": "ticket", "epic": "epic", "investigation": "investigate"}[
                    purpose
                ]
                docs[root] = (lane, {"state": "admitted", "document_initialized": False})
                if root in parents:
                    inherited = {
                        choice(n.get("state"), STATES)
                        for parent in parents[root]
                        for n in docs[parent][1]["nodes"].values()
                        if n["run_id"] == root
                    }
                    if len(inherited) == 1 and None not in inherited:
                        docs[root][1].update(state=inherited.pop(), state_reference="epic_node")
    workers = []
    for (job, intent), route in routes.items():
        row = runs.get(job, {})
        if not row.get("pending_intent") or row["pending_intent"] != intent:
            continue
        parent = row["source_id"].split(":", 1)[0]
        if parent not in docs or admitted.get(job, {}).get("purpose") != "delivery_worker":
            continue
        binding, launch = route["binding"], launches.get((job, intent), {})
        selection = binding.get("selection") or {}
        workers.append(
            {
                "job": job,
                "run_id": parent,
                "stage": worker_stage(row["source_id"]),
                "agent_id": native_id(binding.get("agent_id"), ("agent",)),
                "session_id": native_id(launch.get("session_id"), ("ses",)),
                "turn_id": native_id(launch.get("turn_id"), ("run", "turn")),
                "launch_recorded": bool(launch),
                "requested_route": {
                    k: choice(selection.get(k), allowed)
                    for k, allowed in {
                        "role": set(BASE_ROUTES)
                        | {
                            "planner",
                            "plan_reviewer",
                            "executor",
                            "validator",
                            "reviewer",
                            "fixer",
                            "researcher",
                            "assessor",
                            "synthesizer",
                            "investigation_reviewer",
                        },
                        "model": {"opus", "sonnet", "haiku", "gpt-6.2-sol", "gpt-6-luna"},
                        "effort": {"low", "medium", "high", "xhigh", "max", "ultra"},
                        "reason": {
                            "base",
                            "same_cause_repeat",
                            "repeat_tier_exhausted",
                            "critical_or_checkpoint",
                            "very_complex",
                            "investigation_policy/v1",
                        },
                    }.items()
                },
                "runtime_metadata": "not_refetched",
                "pending_accounting": True,
            }
        )
    claims = {}
    if "ticket_claims" in tables:
        for claim in connection.execute("SELECT run_id,state FROM ticket_claims"):
            if claim["run_id"] in docs:
                claims.setdefault(claim["run_id"], []).append(
                    choice(
                        claim["state"],
                        {"active", "waiting", "parked", "dormant", "awaiting_merge", "released"},
                    )
                )
    rows, counts, tokens, unknown_tokens = [], {}, 0, 0
    for root, (lane, doc) in docs.items():
        run = runs[root]
        state = choice(doc.get("state"), STATES) or "unknown"
        counts[state] = counts.get(state, 0) + 1
        own_tokens = number(doc.get("tokens"))
        if own_tokens is None:
            unknown_tokens += 1
        else:
            tokens += own_tokens
        start = doc.get("started_at", starts.get(root))
        started = start if type(start) in (float, int) and start >= 0 else None
        publication = (
            doc.get("final_pr")
            if lane == "epic"
            else {"pr": doc.get("pr"), "head": doc.get("head")}
        )
        publication = mapping(publication)
        pr = publication.get("pr") or {}
        repository = run["repository"]
        if not isinstance(repository, str) or not re.fullmatch(
            r"[A-Za-z0-9_-]+/[A-Za-z0-9_.-]+", repository
        ):
            repository = None
        pr_number = number(pr.get("number")) if isinstance(pr, dict) else None
        pr_url = (
            "https://github.com/" + repository + "/pull/" + str(pr_number)
            if repository and pr_number
            else None
        )
        head = doc.get("integration_head") if lane == "epic" else doc.get("head")
        ci = (
            mapping(publication.get("ci"))
            if publication.get("ci")
            else mapping(doc.get("integration_ci"))
            if lane == "epic"
            else ci_records.get((root, head), {})
        )
        ci = ci if head and ci.get("head", publication.get("head")) == head else {}
        rows.append(
            {
                "run_id": root,
                "lane": lane,
                "repository": repository,
                "state": state,
                "document_initialized": doc.get("document_initialized", True),
                "state_reference": doc.get("state_reference", "canonical_document")
                if doc.get("document_initialized", True) or doc.get("state_reference")
                else "admission_only",
                "paused": doc.get("paused") is True,
                "parent_epics": parents.get(root, []),
                "claim_states": claims.get(root, []),
                "head": hex_value(head, 40),
                "base": hex_value(doc.get("base"), 40),
                "config_digest": hex_value(run["config_digest"], 64),
                "own_accounted_tokens": own_tokens,
                "age_seconds": max(0, now() - started) if started else None,
                "age_reference": (
                    "epic_start"
                    if root in starts and "started_at" not in doc
                    else "execution_start"
                )
                if started
                else "unavailable",
                "required_action": action(doc, state),
                "pr": {"number": pr_number, "url": pr_url} if pr_number else None,
                "child_states": {
                    graph_key(k): choice(n.get("state"), STATES)
                    for k, n in mapping(doc.get("nodes")).items()
                }
                if lane == "epic"
                else None,
                "dependencies": {
                    graph_key(t["key"]): [graph_key(v) for v in t["depends_on"]]
                    for t in mapping(doc.get("graph")).get("tickets", [])
                }
                if lane == "epic"
                else None,
                "evidence": {
                    k: {
                        "artifact_digest": doc.get(k)
                        if isinstance(doc.get(k), str) and re.fullmatch(r"[a-f0-9]{64}", doc[k])
                        else None,
                        "verdict": choice(mapping(doc.get(k)).get("verdict"), {"pass", "fail"}),
                        "session_id": native_id(mapping(doc.get(k)).get("session_id"), ("ses",)),
                    }
                    for k in ("validation", "review")
                },
                "ci_snapshot": choice(ci.get("state"), {"green", "red", "waiting", "blocked"}),
                "ci_evidence_digest": hex_value(ci.get("artifact_digest", ci.get("evidence")), 64),
                "hold_code": choice(
                    mapping(doc.get("finalization_hold")).get("code"),
                    {"final_target_changed", "final_target_unavailable"},
                ),
                "provider_ci_refetched": False,
                "acceptance_authority": False,
            }
        )
    rows.sort(key=lambda r: (r["state"] in TERMINAL, r["run_id"]))
    return {
        "rows": rows,
        "workers": workers,
        "state_counts": counts,
        "canonical_runs": len(docs),
        "accounted_tokens": tokens,
        "unknown_token_runs": unknown_tokens,
        "source": evidence,
    }


def overview(scope, http, *, read=read_source, clock=time.time):
    sources = scope.get("sources")
    if not isinstance(sources, list) or not 1 <= len(sources) <= MAX_SOURCES:
        raise PolicyError("Operations overview requires its configured native sources")
    if len({s["binding"]["automation_id"] for s in sources}) != len(sources):
        raise PolicyError("Operations sources cannot be counted twice")
    results, failures, rows, workers, seen = [], [], [], [], set()
    total_tokens, unknown_tokens, state_counts = 0, 0, {}
    deadline = time.monotonic() + 20

    def capture(source):
        with tempfile.TemporaryDirectory(prefix="pipeline-operations-") as temporary:
            directory = Path(temporary)
            data, evidence = read(source, scope, http, directory, deadline=deadline)
            if data is None:
                return None, evidence
            path = directory / "journal.sqlite"
            path.write_bytes(data)
            connection = sqlite3.connect(path.resolve().as_uri() + "?mode=ro&immutable=1", uri=True)
            try:
                return analyze(connection, evidence, now=clock), evidence
            finally:
                connection.close()

    for source in sources:
        source_checked(source, scope)
    with ThreadPoolExecutor(max_workers=min(3, len(sources))) as pool:
        pending = [pool.submit(capture, source) for source in sources]
        for source, future in zip(sources, pending, strict=True):
            try:
                found, evidence = future.result()
                if found is None:
                    results.append(evidence)
                    continue
                if any(row["run_id"] in seen for row in found["rows"]):
                    raise PolicyError(
                        "Operations source roots overlap; aggregate accounting is ambiguous"
                    )
                seen.update(row["run_id"] for row in found["rows"])
                rows.extend(found["rows"])
                workers.extend(found["workers"])
                total_tokens += found["accounted_tokens"]
                unknown_tokens += found["unknown_token_runs"]
                for state, count in found["state_counts"].items():
                    state_counts[state] = state_counts.get(state, 0) + count
                results.append(evidence)
            except (
                ValueError,
                KeyError,
                TypeError,
                OSError,
                RuntimeError,
                sqlite3.Error,
                tarfile.TarError,
                subprocess.SubprocessError,
                lzma.LZMAError,
                zlib.error,
            ):
                failures.append(
                    {
                        "store": source["binding"]["automation_id"],
                        "code": "source_capture_unavailable",
                        "required_action": "inspect_source_binding_and_native_state",
                    }
                )
    rows.sort(key=lambda r: (r["state"] in TERMINAL, r["run_id"]))
    report = {
        "schema_version": "operations-overview/v1",
        "project_id": scope["project_id"],
        "captured_at": clock(),
        "coverage": "configured_checkpoint_sources",
        "complete": not failures,
        "sources": results,
        "unavailable": failures,
        "canonical_runs": len(seen),
        "state_counts": state_counts,
        "accounted_tokens": total_tokens,
        "unknown_token_runs": unknown_tokens,
        "billed_usd": None,
        "billed_usd_state": "unknown",
        "rows": rows[:MAX_ROWS],
        "omitted_rows": max(0, len(rows) - MAX_ROWS),
        "workers": workers[:32],
        "omitted_workers": max(0, len(workers) - 32),
        "evidence_is_snapshot": True,
        "agent_started": False,
        "repository_mutated": False,
        "global_budget_enforcement": "not_provided_by_view",
        "acceptance_authority": False,
    }
    while len(json.dumps(report).encode()) > MAX_REPLY:
        if report["workers"]:
            report["workers"].pop()
            report["omitted_workers"] += 1
        elif report["rows"]:
            report["rows"].pop()
            report["omitted_rows"] += 1
        else:
            raise PolicyError("Operations metadata exceeds its output bound")
    return report
