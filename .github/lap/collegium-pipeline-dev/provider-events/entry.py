"""Standalone provider hints processor; no delivery admission or repository writes."""

import json
import os
import sys
from pathlib import Path


def main(root=None, environ=None, http=None, event=None):
    root = Path(root or Path(__file__).resolve().parent)
    environ = os.environ if environ is None else environ
    sys.path.insert(0, str(root))
    from collegium_pipeline.provider_checkpoint import Checkpoint, compact
    from collegium_pipeline.provider_events import Ledger, policy_checked
    from collegium_pipeline.provider_github import Github
    from collegium_pipeline.provider_ingress import authenticate
    from collegium_pipeline.provider_refetch import Reader
    from collegium_pipeline.provider_store_owner import control_checked
    from collegium_pipeline.provider_store_rpc import Exchange
    from collegium_pipeline.store import Journal
    from collegium_pipeline.transport import JsonHttp

    policy = policy_checked(json.loads((root / "policy.json").read_text()))
    binding = json.loads((root / "store-binding.json").read_text())
    key = environ.get("PIPELINE_CONTROL_KEY")
    if not key:
        raise ValueError("Provider events need their project control key")
    http = http or JsonHttp(policy["server"], {"X-Api-Key": key})
    identity = {
        field: environ.get(variable)
        for field, variable in (
            ("automation_id", "LAP_AUTOMATION_ID"),
            ("run_id", "LAP_RUN_ID"),
            ("attempt_id", "LAP_ATTEMPT_ID"),
        )
    }
    event = json.loads(Path("/job/event.json").read_text()).get("data") if event is None else event
    if not isinstance(event, dict):
        raise ValueError("Provider event data must be an object")
    proof, operation = None, "ingest"
    if event.get("action") == "provider-events":
        control_checked(policy, identity, event, http)
        operation = event["operation"]
    else:
        proof = authenticate(
            policy,
            identity,
            event,
            http,
            key,
            service=event.get("schema_version") == "provider-event-service/v1",
        )
    state = Path(environ["ARANARIUM_STATE_DIR"]) / "provider-events"
    state.mkdir(mode=0o700, parents=True, exist_ok=True)
    journal = Journal(state / "journal.sqlite")
    try:
        exchange = Exchange(policy, binding, http, key, state / "rpc")
        checkpoint = Checkpoint(journal, policy, key, exchange, identity)
        ledger = Ledger(journal, policy, key, checkpoint.save)
        checkpoint.restore(persist_staged=operation != "status")
        receipt = ledger.receive(proof) if proof else None
        processed = None
        if operation != "status":
            processed = ledger.process_one(Reader(policy, Github(policy, identity, http, key)))
        compact(journal)
        return {
            "schema_version": "provider-events-result/v1",
            "operation": operation,
            "provenance": proof["body"]["provenance"] if proof else "manual-control",
            "native_identity": identity,
            "received": receipt,
            "processed": processed,
            "status": ledger.status(),
            "checkpoint_write_pending": checkpoint.staged_write,
            "agent_started": False,
            "repository_mutated": False,
        }
    finally:
        journal.close()


if __name__ == "__main__":
    try:
        print(json.dumps(main()))
    except (ValueError, OSError, RuntimeError, KeyError) as error:
        print(
            json.dumps(
                {
                    "error": type(error).__name__,
                    "outcome": "inspect_original_provider_event_and_checkpoint",
                }
            ),
            file=sys.stderr,
        )
        raise SystemExit(2) from None
