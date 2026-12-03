"""Local accounting core; native custody/authentication/enforcement are not deployed.

The native adapter must derive canonical scopes, authenticate job/action and
settlement evidence, then publish prepared state by CAS before any external
submission. Required native quality/writer gates remain independent obligations.
"""

import hashlib
import json
from contextlib import contextmanager
from uuid import UUID

STAGES = ("work", "validation", "review")
EMPTY = "*" * 36
ZERO = "0" * 20


class Denied(ValueError):
    pass


def encoded(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


def digest(value):
    return hashlib.sha256(encoded(value)).hexdigest()


def uint(value):
    return type(value) is int and 0 <= value < 2**63


def root_id(value):
    try:
        return isinstance(value, str) and str(UUID(value)) == value
    except ValueError:
        return False


def ceiling(policy, domain):
    if not isinstance(domain, str) or "*" in domain:
        raise Denied("unknown_budget_domain")
    if domain in policy["ceilings"]:
        return policy["ceilings"][domain]
    if domain.startswith("epic:") and root_id(domain[5:]) and "epic:*" in policy["ceilings"]:
        return policy["ceilings"]["epic:*"]
    raise Denied("unknown_budget_domain")


class Ledger:
    def __init__(
        self, connection, policy, *, prepare=lambda _: None, max_bytes=4_000_000, bootstrap=True
    ):
        if (
            not isinstance(policy, dict)
            or set(policy)
            != {"epoch", "ceilings", "quality_reserve", "unknown_cost", "job_slots", "write_slots"}
            or not root_id(policy["epoch"])
            or policy["unknown_cost"] not in {"deny_new_work", "token_only"}
            or not isinstance(policy["ceilings"], dict)
            or "global" not in policy["ceilings"]
            or any(
                not isinstance(v, dict)
                or set(v) != {"tokens", "active", "writes"}
                or any(not uint(n) for n in v.values())
                for v in policy["ceilings"].values()
            )
            or not isinstance(policy["quality_reserve"], dict)
            or set(policy["quality_reserve"]) != {"validation", "review"}
            or any(not uint(v) or not v for v in policy["quality_reserve"].values())
            or not isinstance(policy["job_slots"], dict)
            or set(policy["job_slots"]) != set(STAGES)
            or any(not uint(v) or not 1 <= v <= 32 for v in policy["job_slots"].values())
            or not uint(policy["write_slots"])
            or not 1 <= policy["write_slots"] <= 64
        ):
            raise Denied("invalid_aggregate_policy")
        if connection.in_transaction:
            raise Denied("aggregate_authority_requires_its_own_connection")
        self.db = connection
        self.db.row_factory = None
        self._policy = json.loads(encoded(policy))
        self.policy_digest = digest(self._policy)
        self.prepare, self.max_bytes = prepare, max_bytes
        if not bootstrap:
            return
        with self.transaction():
            self.schema()
            existing = self.db.execute("SELECT policy FROM authority_control WHERE id=1").fetchone()
            if existing and existing[0] != encoded(self._policy).decode():
                raise Denied("policy_epoch_change_requires_explicit_migration")
            if not existing:
                self.db.execute(
                    "INSERT INTO authority_control VALUES(1,?,0)", (encoded(self._policy).decode(),)
                )

    def schema(self):
        if not self.db.in_transaction:
            raise Denied("schema_requires_atomic_transaction")
        sql = (
            "CREATE TABLE IF NOT EXISTS authority_control "
            "(id INTEGER PRIMARY KEY,policy TEXT,stopped INTEGER);"
            "CREATE TABLE IF NOT EXISTS authority_roots "
            "(id TEXT PRIMARY KEY,request TEXT,status INTEGER);"
            "CREATE TABLE IF NOT EXISTS authority_jobs "
            "(root TEXT,slot INTEGER,job TEXT,stage INTEGER,"
            "maximum TEXT,tokens TEXT,status INTEGER,"
            "PRIMARY KEY(root,slot));"
            "CREATE UNIQUE INDEX IF NOT EXISTS authority_job_identity "
            "ON authority_jobs(job) WHERE status <> 0;"
            "CREATE TABLE IF NOT EXISTS authority_effects "
            "(root TEXT,slot INTEGER,action TEXT,status INTEGER,PRIMARY KEY(root,slot));"
            "CREATE UNIQUE INDEX IF NOT EXISTS authority_effect_identity "
            "ON authority_effects(action) WHERE status <> 0;"
        )
        for statement in sql.split(";"):
            if statement.strip():
                self.db.execute(statement)

    @property
    def policy(self):
        return json.loads(encoded(self._policy))

    def snapshot(self):
        return {
            name: self.db.execute("SELECT * FROM " + name + " ORDER BY 1,2").fetchall()
            for name in (
                "authority_control",
                "authority_roots",
                "authority_jobs",
                "authority_effects",
            )
        }

    @contextmanager
    def transaction(self):
        if self.db.in_transaction:
            raise Denied("aggregate_authority_requires_its_own_transaction")
        self.db.execute("BEGIN IMMEDIATE")
        try:
            yield
            snapshot = self.snapshot()
            if len(encoded(snapshot)) > self.max_bytes:
                raise Denied("aggregate_state_capacity")
            self.prepare(snapshot)  # Prepare only; publishing native CAS remains mandatory.
            self.db.commit()
        except BaseException:
            self.db.rollback()
            raise

    def stopped(self):
        return bool(
            self.db.execute("SELECT stopped FROM authority_control WHERE id=1").fetchone()[0]
        )

    def status(self):
        """No-effect heartbeat lets native denials commit a fresh producer context."""
        return {"stopped": self.stopped()}

    def stop(self):
        with self.transaction():
            self.db.execute("UPDATE authority_control SET stopped=1 WHERE id=1")
        return {"stopped": True}

    def record(self, root):
        row = self.db.execute(
            "SELECT request,status FROM authority_roots WHERE id=?", (root,)
        ).fetchone()
        if not row:
            raise Denied("unknown_canonical_root")
        return json.loads(row[0]), row[1]

    def totals(self, domain):
        totals = dict.fromkeys(("tokens", "active", "writes", "write_reserve"), 0)
        for root, request, status in self.db.execute("SELECT * FROM authority_roots"):
            request = json.loads(request)
            if domain not in request["domains"]:
                continue
            usage = dict.fromkeys(STAGES, 0)
            for stage, tokens in self.db.execute(
                "SELECT stage,tokens FROM authority_jobs WHERE root=? AND status=3", (root,)
            ):
                usage[STAGES[stage]] += int(tokens)
            totals["tokens"] += sum(usage.values())
            if status == 0:
                totals["tokens"] += sum(max(0, request["tokens"][k] - n) for k, n in usage.items())
            totals["active"] += self.db.execute(
                "SELECT COUNT(*) FROM authority_jobs WHERE root=? AND status IN (1,2)", (root,)
            ).fetchone()[0]
            for (state,) in self.db.execute(
                "SELECT status FROM authority_effects WHERE root=?", (root,)
            ):
                totals["writes"] += state == 3
                totals["write_reserve"] += status == 0 and state in {0, 1, 2}
        return totals

    def reserve(self, request):
        if (
            not isinstance(request, dict)
            or set(request) != {"root", "domains", "tokens"}
            or not root_id(request["root"])
            or not isinstance(request["domains"], list)
            or any(not isinstance(d, str) for d in request["domains"])
            or len(request["domains"]) not in {3, 4}
            or sum(d.startswith("project:") for d in request["domains"]) != 1
            or sum(d.startswith("repository:") for d in request["domains"]) != 1
            or sum(d.startswith("epic:") for d in request["domains"]) != len(request["domains"]) - 3
            or len(request["domains"]) != len(set(request["domains"]))
            or "global" not in request["domains"]
            or not isinstance(request["tokens"], dict)
            or set(request["tokens"]) != set(STAGES)
            or any(not uint(v) for v in request["tokens"].values())
            or any(request["tokens"][k] < n for k, n in self._policy["quality_reserve"].items())
        ):
            raise Denied("invalid_canonical_reservation")
        receipt = digest({"policy": self.policy_digest, "request": request})
        with self.transaction():
            existing = self.db.execute(
                "SELECT request FROM authority_roots WHERE id=?", (request["root"],)
            ).fetchone()
            if existing:
                if existing[0] != encoded(request).decode():
                    raise Denied("canonical_reservation_changed")
                return {"id": receipt, "duplicate": True}
            if self.stopped():
                raise Denied("emergency_stop")
            if self._policy["unknown_cost"] != "token_only":
                raise Denied("unknown_billed_cost")
            if self.db.execute("SELECT COUNT(*) FROM authority_roots").fetchone()[0] >= 512:
                raise Denied("aggregate_identity_capacity")
            for domain in request["domains"]:
                used, cap = self.totals(domain), ceiling(self._policy, domain)
                if (
                    used["tokens"] + sum(request["tokens"].values()) > cap["tokens"]
                    or used["writes"] + used["write_reserve"] + self._policy["write_slots"]
                    > cap["writes"]
                ):
                    raise Denied("aggregate_admission_exhausted")
            root = request["root"]
            self.db.execute(
                "INSERT INTO authority_roots VALUES(?,?,0)", (root, encoded(request).decode())
            )
            slot = 0
            # Reserve identity AND terminal-result storage before any paid job.
            for stage, name in enumerate(STAGES):
                for _ in range(self._policy["job_slots"][name]):
                    self.db.execute(
                        "INSERT INTO authority_jobs VALUES(?,?,?,?,?,?,0)",
                        (root, slot, EMPTY, stage, ZERO, ZERO),
                    )
                    slot += 1
            for slot in range(self._policy["write_slots"]):
                self.db.execute(
                    "INSERT INTO authority_effects VALUES(?,?,?,0)", (root, slot, EMPTY)
                )
        return {"id": receipt, "duplicate": False}

    def prepare_job(self, root, job, stage, maximum):
        if not root_id(job) or stage not in STAGES or not uint(maximum) or not maximum:
            raise Denied("invalid_canonical_job")
        with self.transaction():
            request, status = self.record(root)
            old = self.db.execute(
                "SELECT root,stage,maximum FROM authority_jobs WHERE job=? AND status<>0", (job,)
            ).fetchone()
            if old:
                if old != (root, STAGES.index(stage), f"{maximum:020d}"):
                    raise Denied("canonical_job_changed")
                return {"duplicate": True}
            if self.stopped() or status != 0:
                raise Denied("new_paid_job_denied")
            for domain in request["domains"]:
                if self.totals(domain)["active"] + 1 > ceiling(self._policy, domain)["active"]:
                    raise Denied("aggregate_compute_exhausted")
            rows = self.db.execute(
                "SELECT slot,maximum,tokens,status FROM authority_jobs "
                "WHERE root=? AND stage=? ORDER BY slot",
                (root, STAGES.index(stage)),
            ).fetchall()
            used = sum(
                int(tokens) if state == 3 else int(limit) if state in {1, 2} else 0
                for _, limit, tokens, state in rows
            )
            free = next((slot for slot, _, _, state in rows if state == 0), None)
            if free is None or used + maximum > request["tokens"][stage]:
                raise Denied("stage_reserve_exhausted")
            self.db.execute(
                "UPDATE authority_jobs SET job=?,maximum=?,status=1 WHERE root=? AND slot=?",
                (job, f"{maximum:020d}", root, free),
            )
        return {"duplicate": False}

    def prepare_write(self, root, action):
        if not root_id(action):
            raise Denied("invalid_logical_action")
        with self.transaction():
            _, status = self.record(root)
            old = self.db.execute(
                "SELECT root,status FROM authority_effects WHERE action=? AND status<>0", (action,)
            ).fetchone()
            if old:
                if old[0] != root:
                    raise Denied("logical_action_changed")
                return {"status": old[1], "duplicate": True}
            if self.stopped() or status != 0:
                raise Denied("new_write_denied")
            row = self.db.execute(
                "SELECT slot FROM authority_effects WHERE root=? AND status=0 "
                "ORDER BY slot LIMIT 1",
                (root,),
            ).fetchone()
            if not row:
                raise Denied("aggregate_write_exhausted")
            self.db.execute(
                "UPDATE authority_effects SET action=?,status=1 WHERE root=? AND slot=?",
                (action, root, row[0]),
            )
        return {"status": 1, "duplicate": False}

    def submitted(self, identity, *, job=False):
        table, column = ("authority_jobs", "job") if job else ("authority_effects", "action")
        with self.transaction():
            row = self.db.execute(
                f"SELECT status FROM {table} WHERE {column}=? AND status<>0", (identity,)
            ).fetchone()
            if not row:
                raise Denied("unknown_logical_action")
            if row[0] != 1:
                return {"status": row[0], "may_submit": False, "must_reconcile": True}
            if self.stopped():
                raise Denied("new_write_denied")
            self.db.execute(f"UPDATE {table} SET status=2 WHERE {column}=?", (identity,))
        return {"status": 2, "may_submit": True, "must_reconcile": False}

    def settle_write(self, action, outcome):
        if outcome not in {"settled", "absent"}:
            raise Denied("settlement_requires_verified_terminal_evidence")
        state = 3 if outcome == "settled" else 4
        with self.transaction():
            row = self.db.execute(
                "SELECT status FROM authority_effects WHERE action=? AND status<>0", (action,)
            ).fetchone()
            if not row:
                raise Denied("unknown_logical_action")
            if row[0] == 1 and state == 3:
                raise Denied("effect_has_no_submission_intent")
            if row[0] in {3, 4} and row[0] != state:
                raise Denied("terminal_effect_changed")
            self.db.execute("UPDATE authority_effects SET status=? WHERE action=?", (state, action))

    def settle_job_absent(self, job):
        """Only the adapter's verified positive no-paid-effect evidence may call this."""
        with self.transaction():
            row = self.db.execute(
                "SELECT status FROM authority_jobs WHERE job=? AND status<>0", (job,)
            ).fetchone()
            if not row:
                raise Denied("unregistered_paid_job")
            if row[0] == 3:
                raise Denied("terminal_job_changed")
            if row[0] == 4:
                return {"duplicate": True}
            self.db.execute("UPDATE authority_jobs SET status=4 WHERE job=?", (job,))
        return {"duplicate": False}

    def usage(self, root, job, stage, tokens):
        if not root_id(job) or stage not in STAGES or not uint(tokens):
            raise Denied("invalid_verified_usage")
        with self.transaction():
            self.record(root)
            row = self.db.execute(
                "SELECT root,stage,tokens,status FROM authority_jobs WHERE job=? AND status<>0",
                (job,),
            ).fetchone()
            if not row or row[:2] != (root, STAGES.index(stage)):
                raise Denied("unregistered_paid_job")
            if row[3] == 3:
                if int(row[2]) != tokens:
                    raise Denied("verified_usage_changed")
                return {"duplicate": True}
            if row[3] != 2:
                raise Denied("job_has_no_submission_intent")
            self.db.execute(
                "UPDATE authority_jobs SET tokens=?,status=3 WHERE job=?", (f"{tokens:020d}", job)
            )
        return {"duplicate": False}

    def close(self, root):
        with self.transaction():
            self.record(root)
            for table in ("authority_jobs", "authority_effects"):
                if self.db.execute(
                    f"SELECT 1 FROM {table} WHERE root=? AND status IN (1,2)", (root,)
                ).fetchone():
                    raise Denied("unsettled_external_actions")
            self.db.execute("UPDATE authority_roots SET status=1 WHERE id=?", (root,))
