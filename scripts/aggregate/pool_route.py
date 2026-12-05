"""Native worker route; never installs or migrates a bundle."""

from contextlib import contextmanager
from dataclasses import asdict

from collegium_pipeline.delivery_workers import NativeJobs
from collegium_pipeline.investigation_workers import InvestigationJobs
from collegium_pipeline.platform import Collegium

from .admission import job_stage
from .client_hold import canonical
from .ledger import Denied
from .origin import DEV
from .worker_http import WorkerHttp


class PoolPlatform:
    def __init__(self, admissions, pool, prepare_root=None):
        self.admissions = admissions
        self.client = admissions.client
        self.pool = pool
        self.http = self.original_http = pool.platform.http
        self.pool_http = pool.http
        self.prepare_root = prepare_root

    @contextmanager
    def routed(self, journal, job):
        previous = getattr(journal, "aggregate_worker_scope", None)
        if previous is not None:
            raise Denied("admission_worker_route_nested")
        journal.aggregate_worker_scope = (self.admissions, job)
        try:
            yield
        finally:
            journal.aggregate_worker_scope = previous

    def finish_root(self, root, *, close=False):
        if self.http is not self.original_http or self.pool.http is not self.pool_http:
            raise Denied("admission_evidence_only_no_dispatch")
        journal = self.client.journal
        tables = {
            r[0]
            for r in journal.connection.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
        registered = (
            "aggregate_admission_roots" in tables
            and journal.connection.execute(
                "SELECT 1 FROM aggregate_admission_roots WHERE root=?", (root,)
            ).fetchone()
        )
        if not registered:
            from collegium_pipeline.config import config_digest

            from .admission import require_fresh_registration

            events = journal.events(root)
            if (
                journal.connection.in_transaction
                or canonical(journal, root) != root
                or self.admissions.access.origin != DEV
                or journal.get(root)["config_digest"] != config_digest(self.pool.config)
                or not any(
                    e["kind"] == "manual_shutdown" and e["data"].get("mode") in {"cancel", "drain"}
                    for e in events
                )
                or any(e["kind"].startswith("aggregate_") for e in events)
                or any(
                    table in tables
                    and journal.connection.execute(
                        "SELECT 1 FROM " + table + " WHERE root=? LIMIT 1", (root,)
                    ).fetchone()
                    for table in ("aggregate_admission_steps", "aggregate_client_requests")
                )
            ):
                raise Denied("unregistered_shutdown_requires_no_effect_proof")
            require_fresh_registration(journal, root)
            return {"state": "ready", "configured": True, "reason": "shutdown_without_admission"}
        closing = close or any(
            e["kind"] == "manual_shutdown" and e["data"].get("mode") in {"cancel", "drain"}
            for e in journal.events(root)
        )
        result = self.admissions.finish_root(root, close=closing)
        return {
            **result,
            "configured": True,
            **(
                {"root_closed": True}
                if closing
                and result["state"] == "ready"
                and result.get("result", {}).get("status") == "prepared"
                else {}
            ),
        }

    def _platform(self, journal, job, *, settle=True):
        if self.http is not self.original_http or self.pool.http is not self.pool_http:
            raise Denied("admission_evidence_only_no_dispatch")
        if journal is not self.client.journal:
            raise Denied("admission_pool_journal_differ")
        root = canonical(journal, job)
        if self.prepare_root is not None:
            self.prepare_root(root)
        if settle:
            settled = self.admissions.settle_ready(root)
            if settled["state"] == "denied":
                raise Denied("admission_settlement_denied")
            if settled["state"] == "held":
                return None, settled
        ready = self.admissions.ensure_job(root, job, job_stage(journal.get(job)["source_id"]))
        if ready["state"] == "denied":
            raise Denied("admission_authority_denied")
        if ready["state"] != "ready":
            return None, ready
        return Collegium(
            WorkerHttp(self.client, root, ready["request_digest"], self.admissions.access)
        ), ready

    def dispatch(self, journal, job, version, **kwargs):
        platform, state = self._platform(journal, job)
        if platform is None:
            return {"action": "aggregate_held", **state}
        with self.routed(journal, job):
            if self.pool.config.get("reuse_worker_sessions") is True:
                from . import continuations

                kwargs["continuation"] = continuations.select(
                    self.client,
                    canonical(journal, job),
                    job,
                    asdict(kwargs["binding"]),
                    access=self.admissions.access,
                    size=kwargs.get("size"),
                )
            return platform.dispatch(journal, job, version, **kwargs)

    def resume_dispatch(self, journal, job, **kwargs):
        platform, state = self._platform(journal, job, settle=False)
        if platform is None:
            raise Denied("admission_resume_still_held")
        with self.routed(journal, job):
            return platform.resume_dispatch(journal, job, **kwargs)

    def observe(self, session_id, turn_id):
        return Collegium(self.http).observe(session_id, turn_id)

    def observations(self, session_id, turn_id):
        observed = Collegium(self.http).observations(session_id, turn_id)
        if (
            self.pool.config.get("reuse_worker_sessions") is True
            and observed["turn"].get("status") == "completed"
        ):
            from collegium_pipeline.platform import scope_turn_observation

            observed = scope_turn_observation(observed)
        return observed


def attach(pool, admissions, *, prepare_root=None):
    if (
        type(pool) not in (NativeJobs, InvestigationJobs)
        or pool.journal is not admissions.client.journal
    ):
        raise Denied("admission_requires_native_job_pool")
    if isinstance(pool.platform, PoolPlatform):
        if pool.platform.admissions is not admissions or pool.platform.prepare_root != prepare_root:
            raise Denied("admission_pool_route_already_bound")
        return pool.platform
    if type(pool.platform) is not Collegium:
        raise Denied("admission_pool_route_replaced")
    access = admissions.access
    if (
        any(
            getattr(http, "origin", None) != DEV or getattr(http, "headers", None) != access.headers
            for http in (pool.http, pool.platform.http, access)
        )
        or pool.config.get("server", DEV) != DEV
    ):
        raise Denied("admission_pool_dev_access_differ")
    pool.platform = PoolPlatform(admissions, pool, prepare_root)
    return pool.platform
