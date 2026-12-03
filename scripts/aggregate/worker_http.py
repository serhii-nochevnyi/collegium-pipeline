"""Opt-in worker HTTP boundary. Not installed until explicit aggregate cutover.

Admission and acknowledged SUBMIT must precede dispatch. This adapter does not
run a second controller or turn an uncertain first use into a new submission.
"""

import json
from urllib.parse import quote

from collegium_pipeline.platform import agent_digest
from collegium_pipeline.recovery import session_name
from collegium_pipeline.transport import RemoteError as PlatformRemoteError

from . import bindings, consumption, continuations
from .ledger import Denied, digest, encoded
from .origin import DEV
from .transport import JsonHttp, RemoteError


class WorkerHttp:
    def __init__(self, client, root, request_digest, access):
        if access.origin != DEV or client.binding["server"] != DEV:
            raise Denied("worker_http_is_dev_only")
        self.client, self.root, self.wanted = client, root, request_digest
        self.origin, self.headers = access.origin, dict(access.headers)
        self.http = JsonHttp(self.origin, self.headers)

    def _dispatch(self):
        document, _ = consumption._observed(self.client, self.root, self.wanted)
        command = document["request"]["command"]
        if command["operation"] != "submit_job":
            raise Denied("worker_http_requires_job")
        job = command["arguments"]["identity"]
        row = self.client.journal.get(job)
        intent = row["pending_intent"]
        history = self.client.journal.events(job)
        requests = [
            e["data"]
            for e in history
            if e["kind"] == "dispatch_request" and e["data"].get("intent") == intent
        ]
        intents = [
            e["data"]
            for e in history
            if e["kind"] == "dispatch_intent" and e["data"].get("intent") == intent
        ]
        if len(requests) != 1 or len(intents) != 1:
            raise Denied("worker_http_dispatch_missing")
        request = requests[0]["request"]
        if (
            digest(request) != intents[0]["request_digest"]
            or request["config"] != row["config_digest"]
            or request["acceptance"] != row["task"]
            or request["binding"]["project_id"] != self.client.writer["project_id"]
        ):
            raise Denied("worker_http_dispatch_differ")
        return job, intent, request

    def _preflight(self, binding, session=None):
        if getattr(self.client, "source_pin", None) is not None:
            from . import origin

            origin.current_source(
                self.http,
                "/api/automations/" + self.client.writer["automation_id"],
                self.client.source_pin,
                self.client.writer,
            )
        agent, _ = self.http.request("GET", "/api/agents/" + quote(binding["agent_id"], safe=""))
        if (
            agent.get("id") != binding["agent_id"]
            or agent.get("project_id") != self.client.writer["project_id"]
            or agent_digest(agent) != binding["approved_agent_digest"]
        ):
            raise Denied("worker_http_agent_differ")
        if session is not None:
            path, identity = session
            actual, _ = self.http.request("GET", path)
            if any(actual.get(key) != value for key, value in identity.items()):
                raise Denied("worker_http_native_session_differ")

    def _refused(self, context):
        """Record no-POST only for a fresh exact source attempt, never an old retry."""
        if not context or context.get("posted"):
            return
        operation, selected = context["operation"], context["selected"]
        table = context["table"]
        journal = self.client.journal
        with journal.transaction():
            exists = journal.connection.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)
            ).fetchone()
            prior = (
                exists
                and journal.connection.execute(
                    f"SELECT document FROM {table} WHERE kind=? AND identity=?",
                    ("submit_job", operation["run_id"]),
                ).fetchone()
            )
            if prior and not context.get("claimed"):
                return
            # Atomic absence check + marker: another invocation cannot claim
            # and submit this same selected attempt after this refusal.
            try:
                consumption._first_attempt(
                    self.client,
                    "submit_job",
                    operation["run_id"],
                    [],
                    operation,
                    selected,
                    context.get("prompt_binding"),
                )
            except Denied:
                return
            journal._event(operation["run_id"], "effect_not_started", {"operation": operation})
            journal._event(
                self.root,
                "worker_http_before_post_refused",
                {
                    "operation": operation,
                    "attempt_sequence": selected,
                    "request_digest": self.wanted,
                },
            )
        bindings.durable_tick(journal, self.root, self.client.native)

    def _post(self, path, payload, headers, context):
        job, intent, request = self._dispatch()
        if request.get("continuation") is not None:
            return self._continued(job, intent, request, path, payload, headers, context)
        binding = request["binding"]
        first_prompt = path != "/session"
        operation = {
            "kind": "prompt" if first_prompt else "session_create",
            "run_id": job,
            "intent": intent,
        }
        document, _ = consumption._observed(self.client, self.root, self.wanted)
        _, _, events = consumption._scope(
            self.client, self.root, document, operation, first_prompt=first_prompt
        )
        context.update(
            operation=operation,
            selected=events[-1]["sequence"],
            table="aggregate_first_prompts" if first_prompt else "aggregate_permit_consumptions",
        )
        session = None
        if path == "/session":
            expected = {
                key: binding[key] for key in ("runtime", "agent_id", "environment_id", "harness")
            }
            expected["name"] = session_name(intent)
            if "size" in request:
                expected["size"] = request["size"]
            if "session_effort" in request:
                expected["effort"] = request["session_effort"]
            if payload != expected or headers:
                raise Denied("worker_http_session_payload_differ")
            self._preflight(binding)
            result = self.client.consume_permit(self.root, self.wanted, operation, self.http)
        else:
            source = consumption._prompt_binding(self.client, self.root, self.wanted, operation)
            context["prompt_binding"] = source
            session_id = source["session_id"]
            session_path = "/session/" + quote(session_id, safe="")
            expected = {
                "parts": [{"type": "text", "text": request["prompt"]}],
                "model": {"modelID": binding["api_model"]},
            }
            if (
                path != session_path + "/prompt_async"
                or payload != expected
                or headers != {"Idempotency-Key": intent}
            ):
                raise Denied("worker_http_prompt_payload_differ")
            identity = {
                key: binding[key]
                for key in ("agent_id", "project_id", "runtime", "harness", "environment_id")
            }
            identity.update(id=session_id, name=session_name(intent))
            session = (session_path, identity)
            self._preflight(binding, session)
            result = self.client.consume_first_prompt(self.root, self.wanted, operation, self.http)
        if result["claimed"] is not True:
            raise Denied("worker_http_existing_claim_requires_reconciliation")
        context["claimed"] = True
        self._preflight(binding, session)
        with self.client.journal.transaction():
            if self._dispatch() != (job, intent, request):
                raise Denied("worker_http_dispatch_changed")
            latest, _ = consumption._observed(self.client, self.root, self.wanted)
            _, _, events = consumption._scope(
                self.client, self.root, latest, operation, first_prompt=first_prompt
            )
            if (
                first_prompt
                and consumption._prompt_binding(self.client, self.root, self.wanted, operation)
                != context["prompt_binding"]
            ):
                raise Denied("worker_http_prompt_binding_changed")
            consumption._first_attempt(
                self.client,
                "submit_job",
                job,
                events,
                operation,
                context["selected"],
                context.get("prompt_binding"),
            )
        context["posted"] = True
        return self.http.request("POST", path, payload, headers=headers)

    def _continued(self, job, intent, request, path, payload, headers, context):
        if getattr(self.client, "continuations_enabled", False) is not True:
            raise Denied("continuation_http_requires_explicit_source_policy")
        binding = request["binding"]
        source = continuations.validate(self.client, self.root, job, request)
        session_path = "/session/" + quote(source["session_id"], safe="")
        if (
            path != session_path + "/prompt_async"
            or payload
            != {
                "parts": [{"type": "text", "text": request["prompt"]}],
                "model": {"modelID": binding["api_model"]},
            }
            or headers != {"Idempotency-Key": intent, "Lap-Busy": "refuse"}
        ):
            raise Denied("continuation_http_payload_differ")
        operation = {"kind": "prompt", "run_id": job, "intent": intent}
        document, _ = consumption._observed(self.client, self.root, self.wanted)
        _, _, events = consumption._scope(self.client, self.root, document, operation)
        context.update(
            operation=operation,
            selected=events[-1]["sequence"],
            table="aggregate_permit_consumptions",
        )
        identity = {
            key: binding[key]
            for key in ("agent_id", "project_id", "runtime", "harness", "environment_id")
        }
        identity.update(id=source["session_id"], name=source["session_name"])

        def preflight():
            self._preflight(binding, (session_path, identity))
            prior, _ = self.http.request(
                "GET", session_path + "/turns/" + quote(source["previous_turn_id"], safe="")
            )
            session, _ = self.http.request("GET", session_path)
            runs, _ = self.http.request(
                "GET", "/api/agents/" + quote(binding["agent_id"], safe="") + "/runs?limit=100"
            )
            latest = next(
                (r for r in runs.get("runs", []) if r.get("session_id") == source["session_id"]),
                None,
            )
            if (
                prior.get("id") != source["previous_turn_id"]
                or prior.get("session_id") != source["session_id"]
                or prior.get("status") != "completed"
                or session.get("status") not in {"idle", "completed"}
                or session.get("effort") not in (None, binding["selection"]["effort"])
                or latest is None
                or latest.get("id") != source["previous_turn_id"]
            ):
                raise Denied("continuation_http_anchor_not_latest_completed")

        preflight()
        result = self.client.consume_permit(self.root, self.wanted, operation, self.http)
        if result["claimed"] is not True:
            raise Denied("continuation_existing_claim_requires_reconciliation")
        context["claimed"] = True
        preflight()
        with self.client.journal.transaction():
            if self._dispatch() != (job, intent, request):
                raise Denied("continuation_dispatch_changed")
            latest, _ = consumption._observed(self.client, self.root, self.wanted)
            consumption._scope(self.client, self.root, latest, operation)
            consumption._first_attempt(
                self.client, "submit_job", job, [], operation, context["selected"]
            )
        context["posted"] = True
        reply, metadata = self.http.request("POST", path, payload, headers=headers)
        from . import continuation_receipts

        continuation_receipts.record(
            self.client, self.root, job, intent, request, self.wanted, reply
        )
        return reply, metadata

    def request(self, method, path, payload=None, *, headers=None):
        # Freeze caller-owned objects before validation and network submission.
        payload = json.loads(encoded(payload))
        headers = json.loads(encoded(headers or {}))
        context = {}
        try:
            if method == "GET" and payload is None and not headers:
                return self.http.request(method, path)
            if method != "POST" or not isinstance(path, str):
                raise Denied("worker_http_uncovered_effect")
            return self._post(path, payload, headers, context)
        except Denied:
            self._refused(context)
            raise
        except RemoteError as error:
            self._refused(context)
            # Preserve the coordinator's existing unknown-launch recovery path;
            # never include raw response bodies or credentials in its journal.
            raise PlatformRemoteError(
                "Worker native request failed; reconcile original identity",
                status=error.status,
                unknown_outcome=error.unknown_outcome,
            ) from None
        except OSError:
            self._refused(context)
            raise
