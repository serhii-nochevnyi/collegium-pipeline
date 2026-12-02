"""Person-confirmed investigation decisions and sealed, paused delivery admission."""

import hmac
import json
import time
from dataclasses import asdict

from .config import config_digest
from .domain import PolicyError, Task, digest
from .epics import graph_checked
from .investigation_policy import REVIEW_CHECKS
from .investigations import validate_synthesis
from .recovery import canonical, intended_execution, mac


def person_run(http, identity, event, *, status="running", recoverable=False):
    row, _ = http.request(
        "GET", "/api/automations/" + identity["automation_id"] + "/runs/" + identity["run_id"]
    )
    actor = row.get("started_by") or {}
    item = row.get("item") or {}
    attempts = row.get("attempts", [])
    from .automatic_recovery import current_attempt

    valid_attempt = (
        current_attempt(row, identity, recovery=recoverable)
        if status == "running"
        else (
            len(attempts) == 1
            and attempts[0].get("id") == identity["attempt_id"]
            and attempts[0].get("status") == status
        )
    )
    if (
        row.get("id") != identity["run_id"]
        or row.get("automation_id") != identity["automation_id"]
        or row.get("status") != status
        or actor.get("kind") != "person"
        or not isinstance(actor.get("id"), str)
        or not actor["id"].startswith("usr_")
        or item.get("source") != "manual"
        or item.get("event", {}).get("type") != "lap.automation.manual"
        or item.get("event", {}).get("data") != event
        or not valid_attempt
    ):
        raise PolicyError("Decision requires a server-verified person-started manual run")
    return row


def target_scope(config):
    if config["execution_enabled"] or config["broker_enabled"] or not config.get("epic"):
        raise PolicyError("Decision admission requires the disabled installed working profile")
    target = {
        "profile": "working",
        **{k: config[k] for k in ("server", "project_id", "repository", "repository_id")},
        "controller_id": config["recovery_store"]["owner"],
        "config_digest": config_digest(intended_execution(config)),
    }
    if config.get("epic_origin"):
        from .epic_templates import VALIDATION_ROOT, config_origin_checked

        origin = config_origin_checked(config)
        if origin["root_id"] != VALIDATION_ROOT:
            raise PolicyError("Template approval needs its installed pre-admission policy")
        target.update(profile="epic-template", template_digest=origin["template_digest"])
    return target


def preview(engine, root, delivery):
    doc = engine.load(root)
    if doc["state"] not in {"ready_for_decision", "decision_approved"}:
        raise PolicyError("Decision requires a completed independently reviewed proposal")
    target = target_scope(delivery)
    if any(
        engine.config[k] != delivery[k]
        for k in ("server", "project_id", "repository", "repository_id")
    ):
        raise PolicyError(
            "Investigation and delivery must share the same project/repository origin"
        )
    sources = engine.artifacts.get(doc["sources"])["sources"]
    synthesis = engine.artifacts.get(doc["synthesis"])
    review = engine.artifacts.get(doc["review"])
    payload = validate_synthesis(synthesis["payload"], sources, engine.config)
    checks = review.get("payload", {})
    if (
        synthesis["verdict"] != "pass"
        or review["verdict"] != "pass"
        or synthesis["session_id"] == review["session_id"]
        or checks.get("subject_digest") != doc["synthesis"]
        or checks.get("research_digests") != doc["research"]
        or checks.get("checks") != dict.fromkeys(REVIEW_CHECKS, True)
        or any(q["blocking"] for q in payload["open_questions"] + checks["open_questions"])
    ):
        raise PolicyError("Proposal/review evidence does not authorize a decision")
    identity = "investigation-decision:" + root + ":" + doc["synthesis"]
    graph = {
        "schema_version": "epic/v1",
        "version": 1,
        "strategy": delivery.get("epic_delivery", {}).get("strategy", "direct_to_base"),
        "epic": asdict(
            Task(
                "text",
                identity,
                delivery["repository"],
                payload["proposed_adr"]["title"],
                json.dumps(
                    {
                        "adr": payload["proposed_adr"],
                        "recommendation": payload["recommendation"],
                        "investigation_run_id": root,
                        "head": doc["head"],
                    },
                    sort_keys=True,
                ),
            )
        ),
        "tickets": [],
    }
    for ticket in payload["tickets"]:
        if ticket["validation_commands"] != delivery["validation_commands"]:
            raise PolicyError("Approved graph cannot change delivery validation commands")
        graph["tickets"].append(
            {
                "key": ticket["key"],
                "task": asdict(
                    Task(
                        "text",
                        identity + ":" + ticket["key"],
                        delivery["repository"],
                        ticket["title"],
                        json.dumps(
                            {
                                "requirements": ticket["requirements"],
                                "acceptance": ticket["acceptance"],
                                "validation_commands": ticket["validation_commands"],
                                "investigation_run_id": root,
                                "subject_digest": doc["synthesis"],
                                "head": doc["head"],
                            },
                            sort_keys=True,
                        ),
                    )
                ),
                "depends_on": ticket["depends_on"],
                "paths": ticket["paths"],
                "resources": None,
            }
        )
    graph = graph_checked(graph, delivery)
    result = {
        "run_id": root,
        "subject_digest": doc["synthesis"],
        "review_digest": doc["review"],
        "graph": graph,
        "graph_digest": digest(graph),
        "target": target,
        "evidence_fresh": all(s.get("expires_at", float("inf")) > time.time() for s in sources),
        "decision_approved": bool(doc.get("approval")),
        "agent_started": False,
    }
    if len(canonical(result)) > 100_000:
        raise PolicyError("Decision graph exceeds its bounded transport; split the proposal")
    return result


def approve(engine, root, delivery, request, http, identity, event, key):
    if not isinstance(request, dict) or set(request) != {
        "subject_digest",
        "graph_digest",
        "target_config_digest",
        "reason",
    }:
        raise PolicyError("Approve exact subject/graph digests with an explicit reason")
    if not isinstance(request["reason"], str) or not 1 <= len(request["reason"].strip()) <= 2000:
        raise PolicyError("Decision reason must be bounded nonempty text")
    native = person_run(http, identity, event)
    view = preview(engine, root, delivery)
    if any(request[k] != view[k] for k in ("subject_digest", "graph_digest")) or (
        request["target_config_digest"] != view["target"]["config_digest"]
    ):
        raise PolicyError("Proposal or graph changed since operator review")
    doc = engine.load(root)
    if doc.get("approval"):
        envelope = engine.artifacts.get(doc["approval"])
        if envelope["body"]["request"] != request:
            raise PolicyError("An immutable decision already exists with a different request")
        return envelope
    if not view["evidence_fresh"]:
        raise PolicyError("Investigation evidence expired; refresh before approval")
    body = {
        "schema_version": "investigation-decision/v1",
        "source": {
            "automation_id": identity["automation_id"],
            "run_id": root,
            "head": doc["head"],
            "revision": doc["revision"],
            "subject_digest": doc["synthesis"],
            "review_digest": doc["review"],
            "sources_digest": doc["sources"],
        },
        "target": view["target"],
        "graph": view["graph"],
        "graph_digest": view["graph_digest"],
        "approved_by": native["started_by"],
        "approved_at": native["started_at"],
        "origin": identity,
        "request": request,
        "evidence_expires_at": min(
            (
                s["expires_at"]
                for s in engine.artifacts.get(doc["sources"])["sources"]
                if "expires_at" in s
            ),
            default=None,
        ),
    }
    envelope = {"body": body, "approval_id": digest(body), "signature": mac(body, key)}
    with engine.journal.transaction():
        doc.update(
            approval=engine.artifacts.put(envelope),
            decision_approved=True,
            state="decision_approved",
        )
        engine.journal.record(
            root,
            "investigation_decision_approved",
            {
                "approval_id": envelope["approval_id"],
                "actor": body["approved_by"],
                "graph_digest": body["graph_digest"],
                "origin": identity,
            },
        )
        engine.save(root, doc)
    return envelope


def verified_import(envelope, config, http, identity, event, key, decision_owner):
    person_run(http, identity, event)
    if not isinstance(envelope, dict) or set(envelope) != {"body", "approval_id", "signature"}:
        raise PolicyError("A sealed investigation decision is required")
    body = envelope["body"]
    if (
        not isinstance(body, dict)
        or not isinstance(envelope["signature"], str)
        or not hmac.compare_digest(mac(body, key), envelope["signature"])
        or digest(body) != envelope["approval_id"]
        or body.get("schema_version") != "investigation-decision/v1"
        or body.get("target") != target_scope(config)
        or body.get("source", {}).get("automation_id") != decision_owner
    ):
        raise PolicyError("Decision seal or target delivery policy differs")
    source_event = {
        "action": "investigate",
        "operation": "approve-decision",
        "run_id": body["source"]["run_id"],
        "decision": body["request"],
    }
    native = person_run(http, body["origin"], source_event, status="succeeded")
    if (
        native["started_by"] != body["approved_by"]
        or body["source"]["automation_id"] != body["origin"]["automation_id"]
    ):
        raise PolicyError("Decision operator or source origin differs")
    graph = graph_checked(body["graph"], config)
    if digest(graph) != body["graph_digest"]:
        raise PolicyError("Approved graph content changed")
    link = {
        "approval_id": envelope["approval_id"],
        "investigation_run_id": body["source"]["run_id"],
        "subject_digest": body["source"]["subject_digest"],
        "graph_digest": body["graph_digest"],
        "approved_by": body["approved_by"],
        "approval_origin": body["origin"],
    }
    if config.get("epic_origin"):
        link.update(investigation_owner=decision_owner, target=target_scope(config))
    return body, graph, link


def import_graph(engine, envelope, config, http, identity, event, key, decision_owner):
    body, graph, link = verified_import(
        envelope, config, http, identity, event, key, decision_owner
    )
    with engine.journal.transaction():
        found = engine.journal.connection.execute(
            "SELECT id FROM runs WHERE repository=? AND source=? AND source_id=?",
            (graph["epic"]["repository"], graph["epic"]["source"], graph["epic"]["source_id"]),
        ).fetchone()
        if found:
            result = engine.load(found[0])
            if result.get("investigation_handoff") != link:
                raise PolicyError("Delivery identity has no matching approved handoff")
            return {"run_id": found[0], **result}
        if body["evidence_expires_at"] is not None and body["evidence_expires_at"] <= time.time():
            raise PolicyError("Approved source observations expired before delivery admission")
        result = engine.admit(graph, approved_decision=True)
        result = engine.pause(result["run_id"], True)
        doc = engine.load(result["run_id"])
        doc["investigation_handoff"] = link
        engine.journal.record(result["run_id"], "approved_graph_imported", link)
        return engine.save(result["run_id"], doc)
