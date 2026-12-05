import json
from uuid import uuid4

from . import bindings, client_ack, client_hold, commands, unsubmitted
from .ledger import Denied, digest, encoded, uint


class WorkerAdmissions:
    def finish_root(self, root, *, close=False):
        from . import job_settlement

        return job_settlement.finish_root(self, root, close=close)

    def settle_job(self, root, job):
        from . import job_settlement

        return job_settlement.settle_job(self, root, job)

    def settle_ready(self, root):
        from . import job_settlement

        return job_settlement.settle_ready(self, root)

    def __init__(self, client, access):
        self.client, self.access = client, access

    def register_root(
        self, root, reservation, maxima, *, max_phase_generations=4, allow_job_abandonment=False
    ):
        journal = self.client.journal
        if journal.connection.in_transaction or client_hold.canonical(journal, root) != root:
            raise Denied("admission_requires_idle_canonical_root")
        commands.command_checked(self._command("reserve", request=reservation))
        if (
            reservation["root"] != root
            or set(maxima) != {"work", "validation", "review"}
            or any(not uint(v) or v == 0 for v in maxima.values())
            or not uint(max_phase_generations)
            or not 1 <= max_phase_generations <= 16
            or type(allow_job_abandonment) is not bool
        ):
            raise Denied("admission_root_policy_differ")
        value = json.loads(
            encoded({"reservation": reservation, "maxima": maxima, "binding": self.client.binding})
        )
        value["config_digest"] = journal.get(root)["config_digest"]
        value["repository"] = journal.get(root)["repository"]
        value["max_phase_generations"] = max_phase_generations
        value["allow_job_abandonment"] = allow_job_abandonment
        require_fresh_registration(journal, root)
        if journal.connection.execute(
            "SELECT 1 FROM sqlite_master WHERE name='aggregate_client_binding'"
        ).fetchone():
            bindings._current_binding(self.client)
        else:
            bindings.pin(
                journal,
                root,
                self.client.binding,
                self.client.policy,
                self.client.binding["authority"]["project_id"],
                self.client.native,
            )
        with journal.transaction():
            journal.connection.execute(
                "CREATE TABLE IF NOT EXISTS aggregate_admission_roots "
                "(root TEXT PRIMARY KEY,document TEXT NOT NULL)"
            )
            old = journal.connection.execute(
                "SELECT document FROM aggregate_admission_roots WHERE root=?", (root,)
            ).fetchone()
            if old:
                value["binding"] = bindings.binding_for_root(self.client, root)
                if json.loads(old[0]) != value:
                    raise Denied("admission_root_policy_changed")
            else:
                require_fresh_registration(journal, root)
                journal.connection.execute(
                    "INSERT INTO aggregate_admission_roots VALUES(?,?)",
                    (root, encoded(value).decode()),
                )
                journal._event(root, "aggregate_admission_root_registered", value)
        return bindings.durable_tick(journal, root, self.client.native)

    def _command(self, operation, **arguments):
        return {"operation": operation, "arguments": arguments, "origin": self.client.writer}

    def _held(self, reason):
        return {"state": "held", "reason": reason, "native_grant": False}

    def _retire(self, root, key, document, command):
        unsubmitted.retire(
            self.client,
            root,
            {"id": document["request_id"], "root": root, "command": document["command"]},
            phase_key=key,
        )
        return self._rotate(root, key, document, command, "positively_unsubmitted_old_attempt")

    def _rotate(self, root, key, document, command, reason):
        journal = self.client.journal
        with journal.transaction():
            plan = json.loads(
                journal.connection.execute(
                    "SELECT document FROM aggregate_admission_roots WHERE root=?", (root,)
                ).fetchone()[0]
            )
            generation = document.get("generation", 0) + 1
            if generation >= plan["max_phase_generations"]:
                return self._held("admission_phase_retry_limit")
            request = {"id": str(uuid4()), "root": root, "command": command}
            following = {
                "command": command,
                "request_id": request["id"],
                "request_digest": digest(request),
                "generation": generation,
            }
            if document.get("action_digest") is not None:
                following["action_digest"] = document["action_digest"]
            changed = journal.connection.execute(
                "UPDATE aggregate_admission_steps SET document=? "
                "WHERE root=? AND key=? AND document=?",
                (encoded(following).decode(), root, key, encoded(document).decode()),
            ).rowcount
            if changed != 1:
                raise Denied("admission_generation_changed")
            journal._event(
                root,
                "aggregate_admission_generation",
                {"key": key, "previous": document, "following": following, "reason": reason},
            )
            bindings.record_phase_binding(self.client, root, key, following)
        bindings.durable_tick(journal, root, self.client.native)
        return self._held("admission_next_generation_prepared")

    def _step(self, root, key, command, *, action_digest=None):
        client, journal = self.client, self.client.journal
        with journal.transaction():
            journal.connection.execute(
                "CREATE TABLE IF NOT EXISTS aggregate_admission_steps "
                "(root TEXT,key TEXT,document TEXT NOT NULL,PRIMARY KEY(root,key))"
            )
            row = journal.connection.execute(
                "SELECT document FROM aggregate_admission_steps WHERE root=? AND key=?", (root, key)
            ).fetchone()
            if row:
                document = json.loads(row[0])
                bindings.binding_for_phase(client, root, key, document)
                if document.get("action_digest") != action_digest:
                    raise Denied("admission_action_digest_changed")
                if any(document["command"][k] != command[k] for k in ("operation", "arguments")):
                    raise Denied("admission_step_changed")
                if any(
                    document["command"]["origin"][k] != self.client.writer[k]
                    for k in ("project_id", "automation_id")
                ):
                    raise Denied("admission_source_owner_changed")
            else:
                if client_hold.pending(journal, root) is not None:
                    return self._held("another_root_command")
                request = {"id": str(uuid4()), "root": root, "command": command}
                document = {
                    "command": command,
                    "request_id": request["id"],
                    "request_digest": digest(request),
                }
                if action_digest is not None:
                    document["action_digest"] = action_digest
                journal.connection.execute(
                    "INSERT INTO aggregate_admission_steps VALUES(?,?,?)",
                    (root, key, encoded(document).decode()),
                )
                journal._event(root, "aggregate_admission_step", {"key": key, **document})
                bindings.record_phase_binding(client, root, key, document)
        bindings.durable_tick(journal, root, client.native)
        wanted = document["request_digest"]
        row = (
            journal.connection.execute(
                "SELECT state FROM aggregate_client_requests WHERE request_digest=?", (wanted,)
            ).fetchone()
            if journal.connection.execute(
                "SELECT 1 FROM sqlite_master WHERE name='aggregate_client_requests'"
            ).fetchone()
            else None
        )
        if row is None:
            held = client_hold.pending(journal, root)
            if held is not None:
                return self._held("another_root_command")
            if document["command"]["origin"] != client.writer:
                return self._retire(root, key, document, command)
            client.begin(
                root,
                document["command"],
                request_id=document["request_id"],
                action_digest=action_digest,
            )
            row = (0,)
        if row[0] == 0:
            if document["command"]["origin"] != client.writer:
                return self._retire(root, key, document, command)
            client.submit(root, wanted, self.access)
            return self._held("command_submitted_observe_original")
        if row[0] == 3:
            return self._retire(root, key, document, command)
        if row[0] == 1:
            observed = journal.connection.execute(
                "SELECT 1 FROM sqlite_master WHERE name='aggregate_client_observations'"
            ).fetchone()
            observed = (
                observed
                and journal.connection.execute(
                    "SELECT 1 FROM aggregate_client_observations WHERE request_digest=?", (wanted,)
                ).fetchone()
            )
            if not observed:
                try:
                    client.observe(root, wanted, self.access)
                except Denied as error:
                    return self._held(str(error))
            ack = client_ack._get(client, root, wanted)
            if ack is None or ack[2] == 0:
                client.submit_ack(root, wanted, self.access)
                return self._held("ack_submitted_observe_original")
            try:
                client.confirm_ack(root, wanted, self.access)
            except Denied as error:
                try:
                    client.rearm_ack(root, wanted, self.access)
                except Denied:
                    return self._held(str(error))
                return self._held("terminal_ack_rearmed_next_tick")
        from .consumption import _observed

        _, observed = _observed(client, root, wanted)
        result = json.loads(observed["receipt"])["body"]["result"]
        if result["status"] != "prepared":
            if (
                result.get("code") == "source_native_attempt_is_not_current"
                and document["command"]["origin"] != client.writer
            ):
                return self._rotate(root, key, document, command, result["code"])
            if result.get("code") in {
                "aggregate_compute_exhausted",
                "aggregate_admission_exhausted",
                "source_evidence_unavailable",
            }:
                return self._rotate(root, key, document, command, result["code"])
            return {"state": "denied", "result": result, "native_grant": False}
        return {"state": "ready", "request_digest": wanted, "result": result, "native_grant": False}

    def ensure_job(self, root, job, stage):
        journal = self.client.journal
        if journal.connection.in_transaction:
            raise Denied("admission_requires_idle_journal")
        if client_hold.canonical(journal, job) != root or job == root:
            raise Denied("admission_worker_parent_differ")
        if any(e["kind"] == "manual_shutdown" for e in journal.events(root)):
            return self._held("source_shutdown_requested")
        row = (
            journal.connection.execute(
                "SELECT document FROM aggregate_admission_roots WHERE root=?", (root,)
            ).fetchone()
            if journal.connection.execute(
                "SELECT 1 FROM sqlite_master WHERE name='aggregate_admission_roots'"
            ).fetchone()
            else None
        )
        if row is None:
            raise Denied("admission_root_not_registered")
        plan = json.loads(row[0])
        if (
            stage not in plan["maxima"]
            or plan["binding"] != bindings.binding_for_root(self.client, root)
            or any(plan[k] != journal.get(root)[k] for k in ("config_digest", "repository"))
            or stage != job_stage(journal.get(job)["source_id"])
        ):
            raise Denied("admission_job_policy_differ")
        for key, command in (
            ("reserve", self._command("reserve", request=plan["reservation"])),
            (
                "prepare:" + job,
                self._command(
                    "prepare_job", root=root, job=job, stage=stage, maximum=plan["maxima"][stage]
                ),
            ),
            ("submit:" + job, self._command("submit_job", identity=job)),
        ):
            result = self._step(root, key, command)
            if result["state"] != "ready":
                return result
        value = result["result"]["value"]
        if value != {"status": 2, "may_submit": True, "must_reconcile": False}:
            return self._held("existing_job_requires_reconciliation")
        return result


def require_fresh_registration(journal, root):
    table = journal.connection.execute(
        "SELECT 1 FROM sqlite_master WHERE name='aggregate_admission_roots'"
    ).fetchone()
    if (
        table
        and journal.connection.execute(
            "SELECT 1 FROM aggregate_admission_roots WHERE root=?",
            (root,),
        ).fetchone()
    ):
        return
    related = [
        r[0]
        for r in journal.connection.execute(
            "SELECT id FROM runs WHERE id=? OR source_id LIKE ?",
            (root, root + ":%"),
        )
    ]
    if any(
        (e["kind"] == "effect_attempt" and e["data"]["operation"].get("kind") != "tick")
        or e["kind"]
        in {
            "dispatch_intent",
            "dispatch_request",
            "session_created",
            "session_continuation_intent",
            "session_continued",
            "launched",
            "worker_completed",
            "broker_intent",
            "broker_done",
        }
        for run in related
        for e in journal.events(run)
    ):
        raise Denied("admission_legacy_root_requires_migration")


def job_stage(source_id):
    parts = source_id.split(":")[1:]
    stage = (
        parts[2]
        if parts and parts[0] == "epic" and len(parts) >= 3
        else parts[1]
        if len(parts) >= 2
        else None
    )
    result = {
        "validating": "validation",
        "reviewing": "review",
        "plan_review": "review",
        "investigation_review": "review",
        "planning": "work",
        "implementing": "work",
        "fixing": "work",
        "assessing": "work",
        "researching": "work",
        "synthesizing": "work",
    }.get(stage)
    if result is None:
        raise Denied("admission_unknown_worker_stage")
    return result
