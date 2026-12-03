"""Durable original command/RPC hold. This module never grants an external effect."""

import json
import re
from uuid import uuid4

from . import bindings, commands, custody, native_reply, native_state, outbox
from .ledger import Denied, digest, encoded, root_id


def pending(journal, root):
    table = journal.connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='aggregate_client_requests'"
    ).fetchone()
    if not table:
        return None
    rows = journal.connection.execute(
        "SELECT document,state,item_id,native_run FROM aggregate_client_requests "
        "WHERE root=? AND state IN (0,1)",
        (root,),
    ).fetchall()
    if len(rows) > 1:
        raise Denied("aggregate_root_has_multiple_holds")
    if not rows:
        return None
    document, state, item_id, native_run = rows[0]
    return {
        "document": json.loads(document),
        "state": state,
        "item_id": item_id,
        "native_run": native_run,
        "native_grant": False,
    }


def canonical(journal, run_id):
    row = journal.get(run_id)
    admitted = [e["data"].get("purpose") for e in journal.events(run_id) if e["kind"] == "admitted"]
    if admitted == ["delivery_worker"]:
        parent = row["source_id"].split(":", 1)[0]
        if not root_id(parent):
            raise Denied("aggregate_worker_has_no_canonical_parent")
        return canonical(journal, parent)
    if len(admitted) != 1 or admitted[0] not in {"delivery", "epic", "investigation"}:
        raise Denied("aggregate_client_root_not_admitted")
    return run_id


def guard(journal):
    """Keep state/status/drain ticks possible; block model/repository/Jira effect hooks."""
    current = getattr(journal, "aggregate_hold_guard", None)
    if current is not None:
        if journal.before_effect is not current:
            raise Denied("aggregate_guard_replaced")
        return
    before = journal.before_effect
    if not callable(before):
        raise Denied("aggregate_client_requires_write_ahead")

    def before_effect(operation):
        if operation.get("kind") != "tick":
            if (
                journal.connection.execute(
                    "SELECT 1 FROM sqlite_master WHERE name='aggregate_job_abandonments'"
                ).fetchone()
                and journal.connection.execute(
                    "SELECT 1 FROM aggregate_job_abandonments WHERE job=?", (operation["run_id"],)
                ).fetchone()
            ):
                raise Denied("aggregate_job_permanently_abandoned")
            root = canonical(journal, operation["run_id"])
            if pending(journal, root) is not None:
                raise Denied("aggregate_command_still_held")
        return before(operation)

    journal.aggregate_hold_guard = before_effect
    journal.before_effect = before_effect


class Holds:
    def consume_first_prompt(self, root, request_digest, operation, http):
        from . import consumption

        return consumption.consume_first_prompt(self, root, request_digest, operation, http)

    def consume_permit(self, root, request_digest, operation, http):
        from . import consumption

        return consumption.consume(self, root, request_digest, operation, http)

    def submit(self, root, request_digest, http):
        from . import client_rpc

        return client_rpc.submit(self, root, request_digest, http)

    def submit_ack(self, root, request_digest, http):
        from . import client_rpc

        return client_rpc.submit(self, root, request_digest, http, ack=True)

    def prepare_ack(self, root, request_digest):
        from . import client_ack

        return client_ack.prepare(self, root, request_digest)

    def record_ack_receipt(self, root, request_digest, *, item_id=None, native_run=None):
        from . import client_ack

        return client_ack.record(self, root, request_digest, item_id=item_id, native_run=native_run)

    def confirm_ack(self, root, request_digest, http):
        from . import client_ack

        return client_ack.confirm(self, root, request_digest, http)

    def rearm_ack(self, root, request_digest, http):
        from . import client_ack

        return client_ack.rearm(self, root, request_digest, http)

    def __init__(self, journal, binding, policy, authority_project, writer):
        self.journal = journal
        self.binding = bindings.checked(binding, policy, authority_project)
        self.writer = json.loads(encoded(custody.context_checked(writer)))
        self.native = {k: writer[k] for k in ("automation_id", "run_id", "attempt_id")}
        self.policy = json.loads(encoded(policy))
        if writer["automation_id"] == binding["authority"]["automation_id"]:
            raise Denied("aggregate_client_is_authority")
        if journal.connection.in_transaction:
            raise Denied("aggregate_client_requires_idle_journal")
        columns = journal.connection.execute(
            "PRAGMA table_info(aggregate_client_requests)"
        ).fetchall()
        if columns and "request_id" not in {row[1] for row in columns}:
            raise Denied("aggregate_client_uuid_protocol_requires_migration")
        present = journal.connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='aggregate_client_binding'"
        ).fetchone()
        if present:
            row = journal.connection.execute(
                "SELECT document FROM aggregate_client_binding WHERE id=1"
            ).fetchone()
            if row is None or row[0] != encoded(self.binding).decode():
                raise Denied("aggregate_binding_change_requires_migration")
        guard(journal)

    def begin(self, root, command, *, action_digest=None, request_id=None):
        if self.journal.connection.in_transaction:
            raise Denied("aggregate_client_requires_idle_journal")
        command = json.loads(encoded(commands.command_checked(command)))
        if command["origin"] != self.writer or canonical(self.journal, root) != root:
            raise Denied("aggregate_client_command_origin_differ")
        if action_digest is not None and (
            not isinstance(action_digest, str) or not re.fullmatch(r"[a-f0-9]{64}", action_digest)
        ):
            raise Denied("aggregate_client_action_digest_differ")
        existing = pending(self.journal, root)
        if existing:
            request = existing["document"]["request"]
            if (
                request["command"] != command
                or existing["document"]["action_digest"] != action_digest
                or request_id is not None
                and request["id"] != request_id
            ):
                raise Denied("aggregate_root_has_unresolved_command")
            if existing["state"] == 1:
                return {
                    "request_digest": existing["document"]["request_digest"],
                    "request_id": request["id"],
                    "state": "held",
                    "native_grant": False,
                }
        else:
            request = {
                "id": request_id if request_id is not None else str(uuid4()),
                "root": root,
                "command": command,
            }
        outbox.request_checked(request)
        if (
            self.journal.connection.execute(
                "SELECT 1 FROM sqlite_master WHERE name='aggregate_unsubmitted_requests'"
            ).fetchone()
            and self.journal.connection.execute(
                "SELECT 1 FROM aggregate_unsubmitted_requests WHERE request_id=?", (request["id"],)
            ).fetchone()
        ):
            raise Denied("aggregate_request_permanently_unsubmitted")
        # Pin the complete external trust anchor using the same real write-ahead path.
        bindings.pin(
            self.journal,
            root,
            self.binding,
            self.policy,
            self.binding["authority"]["project_id"],
            self.native,
        )
        document = {
            "request_digest": digest(request),
            "request": request,
            "policy_digest": digest(self.policy),
            "config_digest": self.journal.get(root)["config_digest"],
            "action_digest": action_digest,
        }
        with self.journal.transaction():
            if (
                self.journal.connection.execute(
                    "SELECT 1 FROM sqlite_master WHERE name='aggregate_unsubmitted_requests'"
                ).fetchone()
                and self.journal.connection.execute(
                    "SELECT 1 FROM aggregate_unsubmitted_requests WHERE request_id=?",
                    (request["id"],),
                ).fetchone()
            ):
                raise Denied("aggregate_request_permanently_unsubmitted")
            self.journal.connection.execute(
                "CREATE TABLE IF NOT EXISTS aggregate_client_requests "
                "(request_digest TEXT PRIMARY KEY,root TEXT NOT NULL,document TEXT NOT NULL,"
                "state INTEGER NOT NULL CHECK(state IN (0,1,2,3)),item_id TEXT,native_run TEXT,"
                "request_id TEXT NOT NULL UNIQUE)"
            )
            self.journal.connection.execute(
                "CREATE UNIQUE INDEX IF NOT EXISTS aggregate_root_hold "
                "ON aggregate_client_requests(root) WHERE state IN (0,1)"
            )
            by_uuid = self.journal.connection.execute(
                "SELECT request_digest,root,document,state FROM aggregate_client_requests "
                "WHERE request_id=?",
                (request["id"],),
            ).fetchone()
            if by_uuid:
                if tuple(by_uuid[:3]) != (
                    document["request_digest"],
                    root,
                    encoded(document).decode(),
                ):
                    raise Denied("aggregate_request_uuid_changed")
                if by_uuid[3] == 2:
                    raise Denied("aggregate_request_already_observed")
            prior = self.journal.connection.execute(
                "SELECT root,document FROM aggregate_client_requests WHERE request_digest=?",
                (document["request_digest"],),
            ).fetchone()
            if prior:
                if tuple(prior) != (root, encoded(document).decode()):
                    raise Denied("aggregate_client_request_changed")
            else:
                if pending(self.journal, root) is not None:
                    raise Denied("aggregate_root_has_unresolved_command")
                self.journal.connection.execute(
                    "INSERT INTO aggregate_client_requests VALUES(?,?,?,0,NULL,NULL,?)",
                    (document["request_digest"], root, encoded(document).decode(), request["id"]),
                )
                self.journal._event(root, "aggregate_command_intent", document)
        checkpoint = bindings.durable_tick(self.journal, root, self.native)
        return {
            "request_digest": document["request_digest"],
            "checkpoint": checkpoint,
            "native_grant": False,
        }

    def prepare_submission(self, root, request_digest):
        """At most one may_post. A recovered submitting row is observation-only."""
        if self.journal.connection.in_transaction:
            raise Denied("aggregate_client_requires_idle_journal")
        held = pending(self.journal, root)
        if held is None or held["document"]["request_digest"] != request_digest:
            raise Denied("aggregate_client_request_not_held")
        if held["state"] != 0:
            return {"may_post": False, "must_observe": True, "native_grant": False}
        if held["document"]["request"]["command"]["origin"] != self.writer:
            raise Denied("aggregate_unsubmitted_origin_needs_reconciliation")
        with self.journal.transaction():
            changed = self.journal.connection.execute(
                "UPDATE aggregate_client_requests SET state=1 WHERE request_digest=? AND state=0",
                (request_digest,),
            ).rowcount
            if changed != 1:
                raise Denied("aggregate_client_submission_changed")
            self.journal._event(
                root, "aggregate_rpc_submit_intent", {"request_digest": request_digest}
            )
        try:
            checkpoint = bindings.durable_tick(self.journal, root, self.native)
        except Exception:
            # This preparation never returned permission/payload to its caller.
            # A local retry can persist the positive before-return fact; a cold
            # restored state1 still cannot assume that a POST was not sent.
            with self.journal.transaction():
                self.journal.connection.execute(
                    "UPDATE aggregate_client_requests SET state=0 "
                    "WHERE request_digest=? AND state=1 AND item_id IS NULL AND native_run IS NULL",
                    (request_digest,),
                )
                self.journal._event(
                    root,
                    "aggregate_rpc_preparation_not_returned",
                    {
                        "request_digest": request_digest,
                    },
                )
            raise
        return {
            "may_post": True,
            "must_observe": False,
            "checkpoint": checkpoint,
            "payload": {
                "data": {
                    "action": "aggregate",
                    "operation": "command",
                    "request": held["document"]["request"],
                }
            },
            "native_grant": False,
        }

    def record_receipt(self, root, request_digest, *, item_id=None, native_run=None):
        """Keep native identities before waiting; this is not result verification."""
        if self.journal.connection.in_transaction:
            raise Denied("aggregate_client_requires_idle_journal")
        if (
            not item_id
            and not native_run
            or item_id is not None
            and (not native_state.item_identity(item_id))
            or native_run is not None
            and (
                not isinstance(native_run, str) or not re.fullmatch(r"run_[a-f0-9]{32}", native_run)
            )
        ):
            raise Denied("aggregate_rpc_receipt_identity_differ")
        with self.journal.transaction():
            held = pending(self.journal, root)
            if (
                held is None
                or held["state"] != 1
                or held["document"]["request_digest"] != request_digest
            ):
                raise Denied("aggregate_rpc_was_not_submitted")
            for field, value in (("item_id", item_id), ("native_run", native_run)):
                if held[field] is not None and value is not None and held[field] != value:
                    raise Denied("aggregate_rpc_receipt_changed")
            item_id, native_run = item_id or held["item_id"], native_run or held["native_run"]
            self.journal.connection.execute(
                "UPDATE aggregate_client_requests SET item_id=?,native_run=? "
                "WHERE root=? AND request_digest=? AND state=1",
                (item_id, native_run, root, request_digest),
            )
            self.journal._event(
                root,
                "aggregate_rpc_receipt",
                {"request_digest": request_digest, "item_id": item_id, "native_run": native_run},
            )
        checkpoint = bindings.durable_tick(self.journal, root, self.native)
        return {"checkpoint": checkpoint, "native_grant": False}

    def observe(self, root, request_digest, http):
        """Fetch with own access and durably retain the first exact observed reply.

        Does not release the command hold, consume a permit or send an ACK. A
        future compiled ACK adapter must authenticate this source checkpoint.
        Task data cannot supply a purported verified result to this method.
        """
        if self.journal.connection.in_transaction:
            raise Denied("aggregate_client_requires_idle_journal")
        before = pending(self.journal, root)
        if (
            before is None
            or before["state"] != 1
            or before["document"]["request_digest"] != request_digest
        ):
            raise Denied("aggregate_reply_request_not_held")
        result = native_reply.read(
            self.binding,
            self.policy,
            self.binding["authority"]["project_id"],
            http,
            before["document"]["request"],
        )
        producer = json.loads(result["receipt"])["body"]["producer"]
        document = {
            "request_digest": request_digest,
            "request": before["document"]["request"],
            "authority_binding": self.binding,
            "receipt": result["receipt"],
            "receipt_digest": result["receipt_digest"],
            "producer_item": result["producer_item"],
            "producer_run": producer["run_id"],
            "observer": self.writer,
            "archive_sha256": result["archive_sha256"],
            "native": result["native"],
        }
        with self.journal.transaction():
            held = pending(self.journal, root)
            if held is None or held["state"] != 1 or held["document"] != before["document"]:
                raise Denied("aggregate_reply_hold_changed")
            if (
                held["item_id"] is not None
                and held["item_id"] != document["producer_item"]
                or held["native_run"] is not None
                and held["native_run"] != producer["run_id"]
            ):
                raise Denied("aggregate_reply_native_identity_differ")
            self.journal.connection.execute(
                "CREATE TABLE IF NOT EXISTS aggregate_client_observations "
                "(request_digest TEXT PRIMARY KEY,document TEXT NOT NULL)"
            )
            previous = self.journal.connection.execute(
                "SELECT document FROM aggregate_client_observations WHERE request_digest=?",
                (request_digest,),
            ).fetchone()
            duplicate = previous is not None
            if duplicate:
                observed = json.loads(previous[0])
                if any(
                    observed[k] != document[k]
                    for k in (
                        "request_digest",
                        "request",
                        "authority_binding",
                        "receipt",
                        "receipt_digest",
                        "producer_item",
                        "producer_run",
                    )
                ):
                    raise Denied("aggregate_observed_reply_changed")
            else:
                self.journal.connection.execute(
                    "INSERT INTO aggregate_client_observations VALUES(?,?)",
                    (request_digest, encoded(document).decode()),
                )
                self.journal.connection.execute(
                    "UPDATE aggregate_client_requests SET item_id=?,native_run=? "
                    "WHERE request_digest=? AND state=1",
                    (document["producer_item"], producer["run_id"], request_digest),
                )
                self.journal._event(
                    root,
                    "aggregate_reply_observed",
                    {
                        "request_digest": request_digest,
                        "receipt_digest": result["receipt_digest"],
                    },
                )
        checkpoint = bindings.durable_tick(self.journal, root, self.native)
        return {
            "checkpoint": checkpoint,
            "duplicate": duplicate,
            "native_grant": False,
            "requires_authenticated_ack": True,
        }
