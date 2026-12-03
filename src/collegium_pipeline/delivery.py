"""Resumable single-task delivery and bounded CI repair; never merges."""

import fcntl
import html
import json
import os
import shlex
import time
from contextlib import contextmanager
from pathlib import Path

from .artifacts import Artifacts
from .broker import PRBroker, changes_checked
from .ci import inspect_ci
from .config import config_digest
from .delivery_workers import CheckoutProtocolError, NativeJobs, validation_commands
from .domain import PolicyError, Task, digest, select_model
from .effort import runtime_evidence, tool_result
from .quality import verify_pr
from .service_test import candidate_gate, failure_evidence


def task_pr_description(task, doc, config):
    """Creation-time evidence only; never publish requirements or worker logs."""

    def code(value, limit=160):
        text = str(value)
        if len(text) > limit:
            text = text[:limit] + "…"
        return "<code>" + html.escape(text) + "</code>"

    paths = sorted(doc["candidate"]["payload"]["changes"])
    lines = [
        "## Task",
        code(task.title),
        "Source: " + code(task.source) + " / " + code(task.source_id),
        "",
        "## At PR creation",
        "Candidate head: " + code(doc["head"]),
        "Latest candidate paths:",
        *["- " + code(path) for path in paths[:20]],
    ]
    if len(paths) > 20:
        lines.append(f"- {len(paths) - 20} additional paths; see Files changed.")
    lines += [
        "",
        "Independent validation and review passed this creation-time head.",
        "Validation commands:",
        *["- " + code(shlex.join(argv)) for argv in validation_commands(config)[:20]],
        "Full validation receipts are retained by the coordinator.",
        "",
        "PR CI is evaluated after creation. See Checks for the current head; "
        "these creation-time receipts do not certify later revisions. "
        "This description grants no merge authority.",
    ]
    if config.get("pr_description"):
        lines += ["", "## Profile notes", config["pr_description"].strip()]
    return "\n".join(lines)


@contextmanager
def serial_lock(journal_path):
    path = Path(str(journal_path) + ".delivery.lock")
    fd = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise PolicyError("Another local delivery coordinator holds this journal") from exc
        yield
    finally:
        os.close(fd)


class EvidenceOnly:
    """Permit observations, never dispatch, abort, or repository mutations."""

    def __init__(self, target):
        self.target = target

    def request(self, method, *args, **kwargs):
        if method != "GET":
            raise PolicyError("Finalization permits observations only")
        return self.target.request(method, *args, **kwargs)

    def __getattr__(self, name):
        if name not in {"scope", "ref", "read", "pr_evidence"}:
            raise PolicyError("Finalization prohibits repository mutations")
        return getattr(self.target, name)


class Delivery:
    def __init__(self, config, journal, github, http, artifacts, *, workers=None, clock=time.time):
        self.config, self.journal, self.github, self.clock = config, journal, github, clock
        self.artifacts = Artifacts(artifacts)
        self.broker = PRBroker(config, journal, github)
        self.workers = workers or NativeJobs(config, journal, http, self.artifacts, clock=clock)
        journal.connection.execute(
            "CREATE TABLE IF NOT EXISTS deliveries("
            "run_id TEXT PRIMARY KEY REFERENCES runs(id), document TEXT NOT NULL)"
        )

    def _save(self, run_id, doc):
        with self.journal.transaction():
            self.journal.connection.execute(
                "INSERT INTO deliveries VALUES(?,?) ON CONFLICT(run_id) "
                "DO UPDATE SET document=excluded.document",
                (run_id, json.dumps(doc, sort_keys=True)),
            )
            self.journal._event(
                run_id,
                "delivery_tick",
                {"state": doc["state"], "cycle": doc["cycle"], "head": doc["head"]},
            )
            if doc["state"] == "ready_for_acceptance":
                from .capacity import Capacity

                capacity = Capacity(self.journal, self.config)
                claim = capacity.get(run_id)
                if claim and claim["epic"]:
                    capacity.hold_ready(run_id)
        return {"run_id": run_id, **doc}

    def _load(self, run_id):
        row = self.journal.connection.execute(
            "SELECT document FROM deliveries WHERE run_id=?", (run_id,)
        ).fetchone()
        return json.loads(row[0]) if row else None

    def finalize(self, run_id):
        """Collect an existing final review and CI after dispatch time expires.

        No new jobs, repository writes, budget changes or retries are authorized.
        The caller retains the normal lock, fence and write-ahead checkpoints.
        """
        doc = self._load(run_id)
        if (
            not doc
            or not doc.get("pr")
            or self.config.get("repair_pr_mode") != "keep_ready"
            or doc["state"]
            not in {"reviewing", "readying_pr", "waiting_ci", "ready_for_acceptance"}
        ):
            raise PolicyError("Only an existing final review/CI permits evidence finalization")
        if doc["state"] == "reviewing":
            key = f"{doc['cycle']}:reviewing:{doc['plan_attempt']}"
            jobs = self.journal.connection.execute(
                "SELECT id FROM runs WHERE source_id=? AND repository=?",
                (run_id + ":" + key, self.config["repository"]),
            ).fetchall()
            if len(jobs) != 1:
                raise PolicyError("Finalization cannot create a review job")
            child, events = self.journal.get(jobs[0][0]), self.journal.events(jobs[0][0])
            if (
                child["state"] in {"failed", "reconciling"}
                or len([e for e in events if e["kind"] == "launched"]) != 1
                or not (
                    child["pending_intent"] or any(e["kind"] == "worker_completed" for e in events)
                )
            ):
                raise PolicyError("Finalization requires the confirmed original review launch")
        github, broker_http = self.github, self.broker.github
        worker_http, platform_http = self.workers.http, self.workers.platform.http
        self.github = self.broker.github = EvidenceOnly(github)
        self.workers.http = EvidenceOnly(worker_http)
        self.workers.platform.http = EvidenceOnly(platform_http)
        self._evidence_only = True
        try:
            self.journal.record(run_id, "evidence_only_finalization", {"head": doc["head"]})
            return self.step(run_id)
        finally:
            self._evidence_only = False
            self.github, self.broker.github = github, broker_http
            self.workers.http, self.workers.platform.http = worker_http, platform_http

    def retry_truncated_validation(self, run_id):
        return self._retry_validation(run_id)

    def retry_validation_scope(self, run_id):
        return self._retry_validation(run_id, scope=True)

    def _retry_validation(self, run_id, *, scope=False):
        """Explicitly reject a terminal legacy receipt hidden by Claude's output preview.

        The candidate, admission, configuration and old packet remain immutable. A
        fresh bounded validation attempt is permitted only after this exact failure.
        """
        kind = "validation_scope_retry" if scope else "validation_output_retry"
        doc = self._load(run_id)
        if doc and (doc.get("feedback") or {}).get("kind") == kind:
            return doc
        if (
            not doc
            or doc["state"] != "validating"
            or doc.get("protocol_failures", 0) >= self.config["max_repair_attempts"]
            or self.journal.get(run_id)["config_digest"] != config_digest(self.config)
        ):
            raise PolicyError("Output retry requires an unchanged validating admission")
        key = f"{doc['cycle']}:validating:{doc['plan_attempt']}"
        rows = self.journal.connection.execute(
            "SELECT id FROM runs WHERE source_id=?", (run_id + ":" + key,)
        ).fetchall()
        if len(rows) != 1 or key in doc["used_jobs"]:
            raise PolicyError("Output retry requires one unaccepted validation")
        job = rows[0]["id"]
        child, events = self.journal.get(job), self.journal.events(job)
        launches = [e["data"] for e in events if e["kind"] == "launched"]
        if len(launches) != 1:
            raise PolicyError("Output retry cannot replace an unknown launch")
        launch = launches[0]
        packet = json.loads(json.loads(child["task"])["requirements"])
        if (
            packet["revision"]
            != {
                "head": doc["head"],
                "base": doc["base"],
                "acceptance_digest": Task(
                    **json.loads(self.journal.get(run_id)["task"])
                ).acceptance_digest,
                "config_digest": config_digest(self.config),
            }
            or packet["stage"] != "validating"
        ):
            raise PolicyError("Original validation packet differs from its admitted revision")
        observed = self.workers.platform.observations(launch["session_id"], launch["turn_id"])
        if observed["turn"]["status"] != "completed" or not observed["turn"].get("finished_at"):
            raise PolicyError("Output retry cannot replace an unfinished turn")
        binding = self.workers.binding(
            select_model("executor", profile=self.config.get("model_policy", "codex"))
        )
        runtime_evidence(observed, binding, **{k: launch[k] for k in ("session_id", "turn_id")})
        user = next(e for e in observed["events"] if e.get("type") == "user.message")
        if (
            json.loads(
                "".join(p.get("text", "") for p in user["content"] if p.get("type") == "text")
            )
            != packet
        ):
            raise PolicyError("Original validation prompt differs")
        _, checked = tool_result(
            observed, packet["checkout_command"], index=1, harness=binding.harness
        )
        output = checked.get("output", "")
        if scope:
            lines = [line for line in output.splitlines() if line.startswith("COLLEGIUM_CHECKOUT=")]
            checkout = json.loads(lines[0].split("=", 1)[1]) if len(lines) == 1 else {}
            result = json.loads(observed["turn"].get("answer") or "null")
            commands = checkout.get("results", [])
            if (
                checkout.get("head") != doc["head"]
                or not commands
                or [c.get("argv") for c in commands] != validation_commands(self.config)
                or any(c.get("exit_code") != 0 for c in commands)
                or not isinstance(result, dict)
                or result.get("verdict") != "fail"
                or not result.get("blocking_findings")
            ):
                raise PolicyError(
                    "Scope retry requires completed passing commands and a rejected verdict"
                )
        elif (
            not output.startswith("<persisted-output>")
            or "Output too large" not in output
            or any(line.startswith("COLLEGIUM_CHECKOUT=") for line in output.splitlines())
        ):
            raise PolicyError("Output retry requires the observed persisted-output failure")
        if child["state"] != "failed":
            self.workers._reject_checkout(
                run_id,
                job,
                child,
                observed,
                {
                    "observation_digest": self.artifacts.put(observed),
                    "reason": (
                        "Validation verdict scope rejected; configured commands passed"
                        if scope
                        else "Pinned checkout receipt hidden by persisted output"
                    ),
                },
            )
        elif not any(e["kind"] == "checkout_rejected" for e in events):
            raise PolicyError("Output retry cannot replace an unrelated failed worker")
        self.account_usage(run_id, doc)
        doc.update(
            plan_attempt=doc["plan_attempt"] + 1,
            protocol_failures=doc.get("protocol_failures", 0) + 1,
            feedback={"kind": kind, "rejected_job": job, "head": doc["head"]},
        )
        self.journal.record(run_id, kind, doc["feedback"])
        return self._save(run_id, doc)

    def reconfigure_validation(self, run_id, previous_config, reason):
        """Explicit operator correction after a definitively completed invalid validation.

        Preserve the admission, PR, candidate and old packet. Only validation argv and
        its token allowance may change; uncertain launches can never enter this path.
        The caller holds serial_lock, and supplies the new, validated configuration.
        """
        if not isinstance(reason, str) or not reason.strip():
            raise PolicyError("Validation reconfiguration needs an explicit reason")
        changed = {
            k
            for k in self.config.keys() | previous_config.keys()
            if self.config.get(k) != previous_config.get(k)
        }
        allowed = {"validation_commands", "repair_validation_commands", "max_total_tokens"}
        doc, run = self._load(run_id), self.journal.get(run_id)
        if (
            not changed
            or changed - allowed
            or run["config_digest"] != config_digest(previous_config)
            or run["state"] != "planning"
            or run["pending_intent"]
            or not doc
            or doc["state"] != "validating"
            or doc.get("protocol_failures", 0) >= self.config["max_repair_attempts"]
            or validation_commands(previous_config, repaired=bool(doc.get("service_red")))
            == validation_commands(self.config, repaired=bool(doc.get("service_red")))
        ):
            raise PolicyError("Only a recorded validation failure permits this correction")
        key = f"{doc['cycle']}:validating:{doc['plan_attempt']}"
        rows = self.journal.connection.execute(
            "SELECT id FROM runs WHERE source_id=? AND repository=?",
            (run_id + ":" + key, self.config["repository"]),
        ).fetchall()
        if len(rows) != 1 or key in doc["used_jobs"]:
            raise PolicyError("Validation has no single unaccepted worker")
        job = rows[0]["id"]
        child = self.journal.get(job)
        events = self.journal.events(job)
        observations = [e for e in events if e["kind"] == "delivery_observation"]
        launches = [e for e in events if e["kind"] == "launched"]
        if child["state"] != "planning" or len(launches) != 1 or not observations:
            raise PolicyError("Validation launch is not definitively observable")
        observed = self.artifacts.get(observations[-1]["data"]["artifact_digest"])
        if observed["turn"]["status"] != "completed" or observed["turn"].get("error"):
            raise PolicyError("An unfinished or failed turn cannot be replaced")
        started = next(e for e in events if e["kind"] == "job_started")
        packet = self.artifacts.get(started["data"]["packet_digest"])
        binding = NativeJobs(previous_config, self.journal, None, self.artifacts).binding(
            select_model("executor", profile=previous_config.get("model_policy", "codex"))
        )
        runtime_evidence(
            observed, binding, **{k: launches[0]["data"][k] for k in ("session_id", "turn_id")}
        )
        _, checked = tool_result(
            observed, packet["checkout_command"], index=1, harness=binding.harness
        )
        markers = [
            s for s in checked.get("output", "").splitlines() if s.startswith("COLLEGIUM_CHECKOUT=")
        ]
        if len(markers) != 1:
            raise PolicyError("Original validation lacks pinned command evidence")
        checkout = json.loads(markers[0].split("=", 1)[1])
        commands = checkout.get("results", [])
        if (
            checkout.get("head") != doc["head"]
            or [r.get("argv") for r in commands]
            != validation_commands(previous_config, repaired=bool(doc.get("service_red")))
            or not commands
            or any(type(r.get("exit_code")) is not int for r in commands)
            or not any(r["exit_code"] != 0 for r in commands)
        ):
            raise PolicyError("Only an actual nonzero validation command can be corrected")
        idle = [e for e in observed["events"] if e.get("type") == "session.status_idle"]
        if not idle:
            raise PolicyError("Rejected validation usage is not settled")
        tokens = sum(
            v
            for k, v in idle[-1].get("usage", {}).items()
            if k.endswith("tokens") and type(v) is int and v >= 0
        )
        doc["tokens"] += tokens
        doc["used_jobs"].append(key)
        doc["protocol_failures"] = doc.get("protocol_failures", 0) + 1
        doc["plan_attempt"] += 1
        doc.update(
            validation=None,
            review=None,
            feedback={
                "kind": "validation_reconfigured",
                "reason": reason,
                "previous_commands": commands,
            },
        )
        receipt = {
            "reason": reason,
            "job": job,
            "key": key,
            "head": doc["head"],
            "observation_digest": observations[-1]["data"]["artifact_digest"],
            "rejected_tokens": tokens,
            "previous_config": self.artifacts.put(previous_config),
            "new_config": self.artifacts.put(self.config),
            "previous_config_digest": config_digest(previous_config),
            "new_config_digest": config_digest(self.config),
        }
        with self.journal.transaction():
            current = self.journal.get(run_id)
            if current["version"] != run["version"] or self.journal.get(job) != child:
                raise PolicyError("Validation correction raced another coordinator")
            self.journal.connection.execute(
                "UPDATE runs SET state='failed',pending_intent=NULL,version=version+1 WHERE id=?",
                (job,),
            )
            self.journal._event(job, "validation_rejected", receipt)
            self.journal.connection.execute(
                "UPDATE runs SET config_digest=?,version=version+1 WHERE id=?",
                (config_digest(self.config), run_id),
            )
            self.journal.connection.execute(
                "UPDATE deliveries SET document=? WHERE run_id=?", (json.dumps(doc), run_id)
            )
            self.journal._event(run_id, "delivery_validation_reconfigured", receipt)
        return {"run_id": run_id, **doc}

    def account_usage(self, run_id, doc):
        """Apply persisted discarded-turn usage to the delivery's token budget."""
        total = self.workers.unaccepted_usage(run_id)
        applied = doc.get("unaccepted_tokens", doc.get("drained_tokens", 0))
        if total > applied:
            doc["tokens"] += total - applied
            doc["unaccepted_tokens"] = total
            self._save(run_id, doc)

    def _worker(self, run_id, doc, stage, selection=None):
        self.account_usage(run_id, doc)
        key = f"{doc['cycle']}:{stage}:{doc['plan_attempt']}"
        if key not in doc["job_keys"]:
            if len(doc["job_keys"]) >= self.config.get("max_worker_jobs", 24):
                raise PolicyError("Delivery worker-job budget exhausted")
            amendments = [
                e["data"] for e in self.journal.events(run_id) if e["kind"] == "manual_token_budget"
            ]
            budget = (
                amendments[-1]["max_total_tokens"]
                if amendments
                else self.config.get("max_total_tokens", 100000)
            )
            if doc["tokens"] >= budget:
                raise PolicyError("Delivery token admission budget exhausted")
            doc["job_keys"].append(key)
            self._save(run_id, doc)
        context = {k: doc[k] for k in ("plan", "candidate", "validation", "feedback")}
        if doc.get("base_refresh"):
            context["base_refresh"] = doc["base_refresh"]
        from .capacity import Capacity

        claim = Capacity(self.journal, self.config).get(run_id)
        if claim and (claim["epic"] or self.config.get("scheduling")):
            context["ticket_scope"] = {k: claim[k] for k in ("paths", "resources")}
        if self.config.get("service_test"):
            context["service_red"] = doc.get("service_red")
        result = self.workers.step(run_id, key, stage, doc["head"], doc["base"], context, selection)
        if result is None:
            return None
        if key not in doc["used_jobs"]:
            doc["tokens"] += result["observed_tokens"]
            doc["used_jobs"].append(key)
        self.journal.record(
            run_id,
            "delivery_worker_receipt",
            {"key": key, "artifact_digest": self.artifacts.put(result)},
        )
        return result

    def retry_external_checks(self, run_id):
        """Re-observe a permission-bound gate on the original reviewed candidate."""
        from .shutdown import requested

        if requested(self.journal, run_id):
            return
        if self.journal.get(run_id)["config_digest"] != config_digest(self.config):
            raise PolicyError("External check retry configuration differs")
        doc = self._load(run_id)
        if not doc or doc["state"] != "blocked":
            return
        if not (doc.get("reason") or "").startswith("External CI action required: "):
            return
        external = (doc.get("feedback") or {}).get("external_actions", [])
        if not external or set(external) - set(self.config.get("external_action_checks", [])):
            return
        if not doc.get("pr") or any(
            not doc.get(stage) or doc[stage]["revision"]["head"] != doc["head"]
            for stage in ("validation", "review")
        ):
            raise PolicyError("External check retry requires the original reviewed PR")
        doc.update(state="waiting_ci", reason=None, ci_started_at=self.clock())
        self.journal.record(run_id, "external_checks_reobserved", {"head": doc["head"]})
        self._save(run_id, doc)

    def retry_failed_execution(self, run_id):
        """Owner resume may retry only a terminal, unpublished empty implementation."""
        doc = self._load(run_id)
        if not doc or doc["state"] != "failed":
            return
        feedback = doc.get("feedback") or {}
        pending = self.journal.connection.execute(
            "SELECT id FROM runs WHERE source_id LIKE ? AND pending_intent IS NOT NULL",
            (run_id + ":%",),
        ).fetchone()
        if (
            doc.get("candidate")
            or doc.get("pr")
            or doc["head"] != doc["base"]
            or feedback.get("stage") not in {"implementing", "fixing"}
            or feedback.get("verdict") != "fail"
            or feedback.get("payload", {}).get("changes") != {}
            or pending
        ):
            raise PolicyError("Failed pilot needs an explicit replan; cannot retry uncertain work")
        self._repair(run_id, doc, feedback, digest({"kind": "empty_implementation"}))
        if doc["state"] == "fixing":
            doc["same_cause"] = max(1, doc["same_cause"])
            doc["reason"] = None
            self.journal.record(
                run_id,
                "manual_execution_retry",
                {
                    "session_id": feedback["session_id"],
                    "stage": feedback["stage"],
                },
            )
        self._save(run_id, doc)

    def _repair(self, run_id, doc, feedback, fingerprint):
        if getattr(self, "_evidence_only", False):
            doc.update(
                state="blocked",
                reason="Evidence finalization cannot admit repairs",
                feedback=feedback,
            )
            return
        if self.config.get("service_test") and not doc.get("service_red"):
            doc.update(
                state="blocked",
                reason="Service repair requires an actual initial PR CI failure",
                feedback=feedback,
            )
            return
        if doc["repairs"] >= self.config["max_repair_attempts"]:
            doc.update(state="failed", reason="Repair attempt limit exhausted", feedback=feedback)
            return
        doc["repairs"] += 1
        doc["same_cause"] = (
            doc["same_cause"] + 1 if doc["failure_fingerprint"] == fingerprint else 0
        )
        doc.update(
            failure_fingerprint=fingerprint,
            feedback=feedback,
            state="fixing",
            cycle=doc["cycle"] + 1,
        )
        # No worker may mutate the PR; convert to draft before publishing repaired code.
        if doc.get("pr") and self.config.get("repair_pr_mode", "draft") == "draft":
            pr = doc["pr"]
            self.broker.draft(run_id, pr["number"], pr["node_id"], draft=True, cycle=doc["cycle"])

    def step(self, run_id, *, epic_owner=None, expected_base=None):
        from .delivery_workers import require_aggregate_route

        require_aggregate_route(self.config, self.journal, self.workers)
        from .capacity import Capacity
        from .ticket_cloud import paused

        if paused(self.journal, run_id):
            return {
                "run_id": run_id,
                **(self._load(run_id) or {"state": "queued"}),
                "paused": True,
                "action": "paused",
            }
        # Admission policy is checked before capacity can persist any claim.
        if not self.config.get("execution_enabled") or not self.config.get("broker_enabled"):
            return self._step(run_id)
        if self.journal.get(run_id)["config_digest"] != config_digest(self.config):
            raise PolicyError("Run configuration differs before capacity admission")
        from .jira_projection_apply import not_started
        from .jira_projection_apply import pending as pending_projection

        if any(
            not not_started(self.journal, op) for op in pending_projection(self.journal, run_id)
        ):
            raise PolicyError("Reconcile the unknown Jira projection before delivery dispatch")
        capacity = Capacity(self.journal, self.config)
        doc = self._load(run_id)
        claim = capacity.get(run_id)
        if claim and claim["epic"] and claim["epic"] != epic_owner:
            return {
                "run_id": run_id,
                **(doc or {"state": "queued"}),
                "action": "managed_by_epic",
                "epic_owner": claim["epic"],
            }
        observed_only = getattr(self, "_evidence_only", False)
        terminal = doc and doc["state"] in {"blocked", "failed"}
        if terminal:
            self.workers.drain(run_id)
            self.account_usage(run_id, doc)
        if (
            not terminal
            and not observed_only
            and not capacity.acquire(run_id, epic_owner=epic_owner)
        ):
            return {"run_id": run_id, **(doc or {"state": "queued"}), "action": "waiting_capacity"}
        self.expected_base = expected_base
        self.epic_owner = epic_owner if claim and claim["epic"] == epic_owner else None
        from .domain import AdmissionHeld

        try:
            result = self._step(run_id)
        except AdmissionHeld as held:
            return {
                "run_id": run_id,
                **(self._load(run_id) or {"state": "queued"}),
                "action": "aggregate_held",
                "reason": str(held),
            }
        if result["state"] in {"ready_for_acceptance", "blocked", "failed"}:
            if result["state"] == "ready_for_acceptance" and claim and claim["epic"]:
                capacity.hold_ready(run_id)
            else:
                capacity.release(run_id)
        return result

    def graph_base_observation(self, run_id, doc, pr, base):
        """Use a live ref only for the canonical graph-authorized refreshed child."""
        if self.config.get("epic_origin"):
            return self.github.namespace_base_observation(doc, pr, base)
        if pr["base"]["sha"] == base:
            return None
        receipt = doc.get("native_refresh")
        spec = self.config.get("epic_delivery") or {}
        if (
            not receipt
            or spec.get("schema_version") != "epic-delivery/v2"
            or spec.get("child_merges") != "signed_integration"
            or doc["base"] != base
            or receipt.get("new_base") != base
            or pr["base"].get("ref") != spec["integration_branch"]
        ):
            return None
        from .epic_profile import configured

        configured(self.config)
        refreshes = [
            e["data"] for e in self.journal.events(run_id) if e["kind"] == "native_base_refresh"
        ]
        if not refreshes or refreshes[-1] != receipt:
            return None
        rows = self.journal.connection.execute(
            "SELECT epics.document,runs.config_digest FROM epic_nodes "
            "JOIN epics ON epics.run_id=epic_nodes.epic_id "
            "JOIN runs ON runs.id=epics.run_id WHERE epic_nodes.run_id=?",
            (run_id,),
        ).fetchall()
        if len(rows) != 1 or rows[0]["config_digest"] != config_digest(self.config):
            return None
        parent = json.loads(rows[0]["document"])
        if (
            parent.get("epic_publication", {}).get("profile_digest") != digest(spec)
            or not any(
                n["run_id"] == run_id and n.get("native_refresh") == receipt
                for n in parent["nodes"].values()
            )
            or self.github.ref(spec["integration_branch"]) != base
        ):
            return None
        observed = {
            "repository_id": self.config["repository_id"],
            "ref": spec["integration_branch"],
            "sha": base,
            "pr_snapshot_sha": pr["base"]["sha"],
            "action_id": receipt["action_id"],
        }
        prior = [
            e["data"] for e in self.journal.events(run_id) if e["kind"] == "native_pr_base_observed"
        ]
        if not prior or prior[-1] != observed:
            self.journal.record(run_id, "native_pr_base_observed", observed)
        return observed

    def _step(self, run_id):
        config = self.config
        run = self.journal.get(run_id)
        if (
            config.get("execution_profile", "delivery") != "delivery"
            or config.get("execution_enabled") is not True
            or config.get("broker_enabled") is not True
        ):
            raise PolicyError("Delivery and its write broker must be explicitly enabled")
        if (
            run["config_digest"] != config_digest(config)
            or self.journal.events(run_id)[0]["data"].get("purpose", "delivery") != "delivery"
        ):
            raise PolicyError("Run configuration or purpose differs")
        if run["state"] != "planning" or run["pending_intent"]:
            raise PolicyError("Run belongs to a different stage controller")
        doc = self._load(run_id)
        if doc and doc["state"] in {"failed", "blocked"}:
            return {"run_id": run_id, **doc}
        if doc and doc["state"] == "ready_for_acceptance":
            doc["state"] = "waiting_ci"
        self.github.scope()
        base = self.github.ref(config["base_branch"])
        if getattr(self, "expected_base", None) is not None and base != self.expected_base:
            raise PolicyError("Base changed after prerequisite verification; no dispatch")
        if not base:
            raise PolicyError("Configured base branch is unavailable")
        if config.get("epic_origin"):
            base = self.github.model_base(doc, base)
        if doc is None:
            doc = {
                "state": "planning",
                "base": base,
                "head": base,
                "cycle": 0,
                "repairs": 0,
                "same_cause": 0,
                "failure_fingerprint": None,
                "plan_attempt": 0,
                "tokens": 0,
                "job_keys": [],
                "used_jobs": [],
                "started_at": self.clock(),
                "ci_started_at": None,
                "plan": None,
                "candidate": None,
                "validation": None,
                "review": None,
                "feedback": None,
                "pr": None,
                "branch": "collegium/" + run_id,
                "delivered": False,
                "pr_description_version": 1,
            }
            self._save(run_id, doc)
        if base != doc["base"]:
            doc.update(
                state="blocked",
                reason="Base changed; explicit replan and fresh validation/review required",
            )
            return self._save(run_id, doc)
        windows = [
            e["data"]
            for e in self.journal.events(run_id)
            if e["kind"] == "manual_delivery_deadline"
        ]
        deadline = (
            windows[-1]["deadline"]
            if windows
            else doc["started_at"] + config.get("max_delivery_seconds", 3600)
        )
        if not getattr(self, "_evidence_only", False) and self.clock() > deadline:
            if windows and getattr(self, "epic_owner", None):
                starts = [
                    e["data"]
                    for e in self.journal.events(self.epic_owner)
                    if e["kind"] == "epic_start"
                    and e["data"].get("native_run") == windows[-1].get("native_run")
                ]
                from .epic_drive import observation_seconds

                if len(starts) == 1 and deadline == starts[0]["started_at"] + observation_seconds(
                    config
                ):
                    # A slow parent tick may cross its window inside this call.
                    # Hold the original child revision/turn for the epic's pause;
                    # standalone delivery deadlines retain their existing policy.
                    return {"run_id": run_id, **doc, "action": "epic_window_exhausted"}
            self.workers.stop_root(run_id)
            # Do not abandon an active native turn and silently launch a replacement.
            doc.update(
                state="blocked",
                reason="Delivery deadline exceeded; inspect recorded child turns before resuming",
            )
            return self._save(run_id, doc)
        if doc["head"] != doc["base"] and self.github.ref(doc["branch"]) != doc["head"]:
            # A persisted commit intent can reconcile the sole outstanding update.
            if doc["state"] != "publishing":
                doc.update(state="blocked", reason="Run branch changed outside the controller")
                return self._save(run_id, doc)
        if doc.get("pr"):
            pr = self.github.read(f"/pulls/{doc['pr']['number']}")
            base_observation = self.graph_base_observation(run_id, doc, pr, base)
            if (
                pr["state"] != "open"
                or pr["node_id"] != doc["pr"]["node_id"]
                or (pr["base"]["sha"] != base and base_observation is None)
                or pr["base"]["repo"]["id"] != config["repository_id"]
                or pr["head"]["repo"]["id"] != config["repository_id"]
                or pr["head"]["ref"] != doc["branch"]
                or (doc["state"] != "publishing" and pr["head"]["sha"] != doc["head"])
            ):
                doc.update(state="blocked", reason="PR identity, scope or revision changed")
                return self._save(run_id, doc)
        stage = doc["state"]
        if stage in {
            "planning",
            "plan_review",
            "implementing",
            "validating",
            "reviewing",
            "fixing",
        }:
            selection = (
                select_model(
                    "fixer",
                    same_cause_failures=doc["same_cause"],
                    profile=config.get("model_policy", "codex"),
                )
                if stage == "fixing"
                else None
            )
            try:
                result = self._worker(run_id, doc, stage, selection)
            except CheckoutProtocolError as exc:
                self.account_usage(run_id, doc)
                if getattr(self, "_evidence_only", False):
                    doc.update(state="blocked", reason=str(exc))
                    return self._save(run_id, doc)
                count = doc.get("protocol_failures", 0) + 1
                doc.update(
                    protocol_failures=count,
                    feedback={
                        "kind": "checkout_protocol_rejected",
                        "reason": str(exc),
                        "instructions": (
                            "The previous completed worker changed or failed the pinned checkout. "
                            "Copy checkout_command VERBATIM as the second tool. Do not "
                            "regenerate, re-encode or edit its base64/data, repository or head. "
                            "The packet already contains the correct repository and SHA. This is "
                            "a bounded retry of a definitive failure, not permission to change "
                            "scope. "
                        ),
                    },
                )
                self.journal.record(
                    run_id,
                    "worker_protocol_rejected",
                    {"stage": stage, "count": count, "reason": str(exc)},
                )
                if count > config["max_repair_attempts"]:
                    doc.update(state="failed", reason="Checkout protocol retry limit exhausted")
                else:
                    doc["plan_attempt"] += 1
                return self._save(run_id, doc)
            if result is None:
                return {"run_id": run_id, **doc, "action": "waiting_worker"}
            if stage in {"plan_review", "reviewing"}:
                producer = doc["plan"] if stage == "plan_review" else doc["candidate"]
                if producer is None or producer["session_id"] == result["session_id"]:
                    raise PolicyError("Review is not independent")
            if result["verdict"] != "pass":
                if stage == "validating" and any(
                    row.get("timed_out") is True for row in result.get("commands", [])
                ):
                    doc.update(
                        state="blocked",
                        reason=(
                            "Validation command timed out; inspect the installed timeout "
                            "and environment policy before retrying"
                        ),
                        feedback=result,
                    )
                    self.journal.record(
                        run_id,
                        "validation_timeout_blocked",
                        {"head": doc["head"], "job_key": result["job_key"]},
                    )
                elif (
                    stage in {"planning", "plan_review"}
                    and doc["plan_attempt"] < config["max_repair_attempts"]
                ):
                    doc.update(
                        state="planning", plan_attempt=doc["plan_attempt"] + 1, feedback=result
                    )
                elif stage in {"implementing", "fixing", "validating", "reviewing"}:
                    empty = stage in {"implementing", "fixing"} and not result["payload"].get(
                        "changes"
                    )
                    self._repair(
                        run_id,
                        doc,
                        result,
                        digest({"kind": "empty_implementation"})
                        if empty
                        else digest({"stage": stage, "findings": result["blocking_findings"]}),
                    )
                    if empty and doc["state"] == "fixing":
                        doc["same_cause"] = max(1, doc["same_cause"])
                else:
                    doc.update(
                        state="failed",
                        reason="Worker could not produce an acceptable candidate",
                        feedback=result,
                    )
            elif stage == "planning":
                doc.update(plan=result, state="plan_review")
            elif stage == "plan_review":
                doc.update(state="implementing")
            elif stage in {"implementing", "fixing"}:
                changes_checked(result["payload"].get("changes"), config["allowed_paths"])
                from .capacity import Capacity

                claim = Capacity(self.journal, config).get(run_id)
                if claim:
                    changes_checked(result["payload"]["changes"], claim["paths"])
                candidate_gate(config, doc, result["payload"]["changes"])
                doc.update(candidate=result, validation=None, review=None, state="publishing")
            elif stage == "validating":
                doc.update(validation=result, state="reviewing")
            elif stage == "reviewing":
                doc.update(
                    review=result,
                    state="opening_pr" if doc["pr"] is None else "readying_pr",
                    ci_started_at=self.clock(),
                )
        elif stage == "publishing":
            self.broker.branch(run_id, doc.get("branch_base", doc["base"]))
            doc["head"] = self.broker.commit(
                run_id,
                doc["branch"],
                doc["head"],
                doc["candidate"]["payload"]["changes"],
                doc["cycle"],
            )
            if config.get("service_test") and doc["cycle"] == 0:
                doc["service_initial_head"] = doc["head"]
            doc.update(state="validating")
        elif stage == "opening_pr":
            description = {}
            if doc.get("pr_description_version") == 1:
                context = digest(
                    {
                        "task": run["task"],
                        "head": doc["head"],
                        "paths": sorted(doc["candidate"]["payload"]["changes"]),
                        "commands": validation_commands(config),
                        "notes": config.get("pr_description"),
                    }
                )
                intended = any(
                    e["kind"] == "broker_intent" and e["data"]["key"] == "pr"
                    for e in self.journal.events(run_id)
                )
                if intended and doc.get("pr_description_context") != context:
                    raise PolicyError("Frozen PR context changed; reconcile the original PR action")
                if not intended and doc.get("pr_description_context") != context:
                    doc["pr_description"] = task_pr_description(
                        Task(**json.loads(run["task"])), doc, config
                    )
                    doc["pr_description_context"] = context
                    self._save(run_id, doc)
                description["description"] = doc["pr_description"]
            doc["pr"] = self.broker.open_pr(
                run_id,
                doc["branch"],
                doc["head"],
                base,
                Task(**json.loads(run["task"])).title,
                **description,
            )
            doc.update(state="waiting_ci", ci_started_at=self.clock())
        elif stage == "readying_pr":
            pr = doc["pr"]
            if config.get("repair_pr_mode", "draft") == "draft" and not config.get("pr_draft"):
                self.broker.draft(
                    run_id, pr["number"], pr["node_id"], draft=False, cycle=doc["cycle"]
                )
            doc.update(state="waiting_ci", ci_started_at=self.clock())
        elif stage == "waiting_ci":
            pr, checks, statuses = self.github.pr_evidence(doc["pr"]["number"])
            base_observation = self.graph_base_observation(run_id, doc, pr, base)
            if pr["head"]["sha"] != doc["head"] or (
                pr["base"]["sha"] != doc["base"] and base_observation is None
            ):
                raise PolicyError("PR changed during CI observation")
            ci = inspect_ci(
                checks,
                statuses,
                head=doc["head"],
                required=config["required_checks"],
                external_action_checks=config.get("external_action_checks", []),
                wait_external_actions=self.clock() - doc["ci_started_at"]
                < config.get("external_action_wait_seconds", 0),
            )
            self.journal.record(
                run_id,
                "ci_observed",
                {
                    "artifact_digest": self.artifacts.put(
                        {"pr": pr, "checks": checks, "statuses": statuses}
                    ),
                    "state": ci["state"],
                    "head": doc["head"],
                    **(
                        {"external_actions": ci["external_actions"]}
                        if ci.get("external_actions")
                        else {}
                    ),
                },
            )
            if ci["state"] == "green":
                if config.get("service_test") and (
                    not doc.get("service_red")
                    or doc["service_red"]["pr_number"] != doc["pr"]["number"]
                    or doc["service_red"]["head"] != doc.get("service_initial_head")
                    or doc["head"] == doc.get("service_initial_head")
                    or doc["cycle"] < 1
                ):
                    doc.update(state="blocked", reason="Service test never proved red then repair")
                    return self._save(run_id, doc)
                if (
                    not doc["validation"]
                    or not doc["review"]
                    or doc["review"]["revision"]["head"] != doc["head"]
                    or doc["validation"]["revision"]["head"] != doc["head"]
                ):
                    raise PolicyError("Current revision lacks validation and review")
                if pr["draft"] and not config.get("pr_draft"):
                    if config.get("repair_pr_mode") == "keep_ready":
                        doc.update(
                            state="blocked",
                            reason="Owner made the PR draft; manual ready transition required",
                        )
                        return self._save(run_id, doc)
                    self.broker.draft(
                        run_id, pr["number"], pr["node_id"], draft=False, cycle=doc["cycle"]
                    )
                    return self._save(run_id, doc)
                if pr.get("mergeable") is False:
                    doc.update(state="blocked", reason="PR has merge conflicts")
                elif pr.get("mergeable") is True:
                    verify_pr(
                        pr,
                        repository_id=config["repository_id"],
                        head=doc["head"],
                        base=base,
                        allow_draft=config.get("pr_draft", False),
                        base_observation=base_observation,
                    )
                    doc.update(state="ready_for_acceptance", delivered=False, ci_green=True)
            elif ci["state"] == "red":
                if config.get("service_test") and doc["cycle"] == 0:
                    if doc["head"] != doc.get("service_initial_head"):
                        raise PolicyError("Service initial PR revision changed")
                    doc["service_red"] = failure_evidence(
                        config, doc, checks, ci, github=self.github
                    )
                    self.journal.record(run_id, "service_red_verified", doc["service_red"])
                    ci["service_assertion"] = doc["service_red"]
                self._repair(run_id, doc, ci, ci["fingerprint"])
            elif ci["state"] == "blocked":
                doc.update(
                    state="blocked",
                    reason="External CI action required: " + ", ".join(ci["external_actions"])
                    if ci.get("external_actions")
                    else "CI skipped, cancelled, stale or awaiting external action",
                    feedback=ci,
                )
            if doc["state"] == "waiting_ci" and self.clock() - doc["ci_started_at"] > config.get(
                "ci_timeout_seconds", 900
            ):
                # A late owner/provider response must remain resumable on the
                # reviewed PR; ordinary build timeouts still need inspection.
                code_checks = [
                    name
                    for name in config["required_checks"]
                    if name not in config.get("external_action_checks", [])
                ]
                external_only = ci.get("external_actions") and (
                    not code_checks
                    or inspect_ci(checks, statuses, head=doc["head"], required=code_checks)["state"]
                    == "green"
                )
                doc.update(
                    state="blocked",
                    reason="External CI action required: " + ", ".join(ci["external_actions"])
                    if external_only
                    else "CI deadline exceeded; pending/missing checks do not trigger fixes",
                    feedback=ci,
                )
        else:
            raise PolicyError("Unknown delivery state")
        return self._save(run_id, doc)

    def stop(self, run_id, reason):
        try:
            self.workers.stop_root(run_id)
        finally:
            doc = self._load(run_id)
            if doc and doc["state"] not in {"ready_for_acceptance", "failed", "blocked"}:
                doc.update(
                    state="blocked",
                    reason=reason + "; recorded child launches require reconciliation",
                )
                self._save(run_id, doc)
