"""Import uncertain continuation phases without replaying session mutations."""

import json
from urllib.parse import quote

from .domain import PolicyError, Selection, digest
from .platform import WorkerBinding, agent_digest
from .session_effort import LEVELS

PHASES = {"session_update": "effort", "prompt": "message"}


def pending(journal, operation=None):
    tables = {
        r[0]
        for r in journal.connection.execute("SELECT name FROM sqlite_master WHERE type='table'")
    }
    requested = operation is not None and operation.get("kind") == "session_continue"
    if "session_continuations" not in tables:
        if requested:
            raise PolicyError("Continuation checkpoint has no original intent table")
        return []
    if "session_continuation_claims" not in tables:
        raise PolicyError("Continuation checkpoint has no session ownership claims")
    rows = journal.connection.execute(
        "SELECT * FROM session_continuations WHERE turn_id IS NULL ORDER BY id"
    ).fetchall()
    result = []
    for row in rows:
        request = json.loads(row["request"])
        phases = [
            phase
            for phase, stored in PHASES.items()
            if row["phase"] in {stored, "reconciling_" + phase}
        ]
        if len(phases) != 1:
            raise PolicyError("Continuation journal phase is not recognized")
        descriptor = {
            "kind": "session_continue",
            "run_id": row["root"],
            "operation_id": row["id"],
            "request_digest": digest(request),
            "phase": phases[0],
        }
        claim = journal.connection.execute(
            "SELECT operation_id FROM session_continuation_claims WHERE session_id=?",
            (request.get("session_id"),),
        ).fetchone()
        intents = [
            e["data"]
            for e in journal.events(row["root"])
            if e["kind"] == "session_continuation_intent"
            and e["data"].get("operation_id") == row["id"]
        ]
        if (
            not claim
            or claim[0] != row["id"]
            or intents
            != [{"operation_id": row["id"], "request_digest": descriptor["request_digest"]}]
            or set(request) != {"session_id", "previous_turn_id", "prompt", "effort", "binding"}
            or any(
                not isinstance(request.get(k), str) or not request[k]
                for k in request
                if k != "effort"
            )
            or request["effort"] is not None
            and request["effort"] not in LEVELS
        ):
            raise PolicyError("Continuation request, admission or session claim changed")
        result.append((descriptor, request))
    if requested and operation not in [item[0] for item in result]:
        raise PolicyError("Continuation checkpoint differs from its original phase and request")
    return result


def reconcile(config, journal, http, *, profiles=None, operation=None):
    from .recovery import root_profile

    results = []
    for descriptor, request in pending(journal, operation):
        profile = root_profile(config, journal, descriptor["run_id"], profiles)
        matches = [
            v
            for v in profile.get("workers", {}).values()
            if v.get("approved_agent_digest") == request["binding"]
        ]
        if len(matches) != 1:
            raise PolicyError("Continuation worker is absent or ambiguous in its frozen profile")
        binding = WorkerBinding(**{**matches[0], "selection": Selection(**matches[0]["selection"])})
        agent, _ = http.request("GET", "/api/agents/" + quote(binding.agent_id, safe=""))
        if agent_digest(agent) != binding.approved_agent_digest:
            raise PolicyError("Continuation worker changed before recovery")
        session_path = "/session/" + quote(request["session_id"], safe="")
        session, _ = http.request("GET", session_path)
        expected = {
            "id": request["session_id"],
            "agent_id": binding.agent_id,
            "project_id": binding.project_id,
            "runtime": binding.runtime,
            "harness": binding.harness,
            "environment_id": binding.environment_id,
        }
        if any(session.get(k) != v for k, v in expected.items()):
            raise PolicyError("Continuation session differs from its original scope")
        anchor, _ = http.request(
            "GET", session_path + "/turns/" + quote(request["previous_turn_id"], safe="")
        )
        if (
            anchor.get("id") != request["previous_turn_id"]
            or anchor.get("session_id") != request["session_id"]
            or anchor.get("status") != "completed"
        ):
            raise PolicyError("Continuation has no verified completed original anchor")
        # A pre-effect checkpoint cannot distinguish a crash before submission
        # from a lost reply. Neither matching text nor the current session setting
        # is a causal response receipt. Keep the claim and prohibit automatic replay.
        held = {
            "kind": "session_continue",
            "run_id": descriptor["run_id"],
            "operation_id": descriptor["operation_id"],
            "request_digest": descriptor["request_digest"],
            "session_id": request["session_id"],
            "phase": descriptor["phase"],
            "state": "reconciling",
            "reason": "original_response_not_checkpointed",
        }
        with journal.transaction():
            current = journal.connection.execute(
                "SELECT phase FROM session_continuations WHERE id=?", (descriptor["operation_id"],)
            ).fetchone()[0]
            phase = "reconciling_" + descriptor["phase"]
            if current != phase:
                journal.connection.execute(
                    "UPDATE session_continuations SET phase=? WHERE id=?",
                    (phase, descriptor["operation_id"]),
                )
                journal.record(descriptor["run_id"], "session_continuation_reconciling", held)
        results.append(held)
    return results
