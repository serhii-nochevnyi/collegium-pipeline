"""Dedicated paused provider-store executor; no GitHub credentials or agent tools."""

import json
import os
import sys
from pathlib import Path


def main(root=None, environ=None, http=None):
    root = Path(root or Path(__file__).resolve().parent)
    environ = os.environ if environ is None else environ
    sys.path.insert(0, str(root))
    from collegium_pipeline.provider_checkpoint import Store
    from collegium_pipeline.provider_events import policy_checked
    from collegium_pipeline.provider_store_owner import helper_checked, owner_checked
    from collegium_pipeline.transport import JsonHttp

    policy = policy_checked(json.loads((root / "policy.json").read_text()))
    key = environ.get("PIPELINE_CONTROL_KEY")
    if not key:
        raise ValueError("Provider store needs its project control key")
    http = http or JsonHttp(policy["server"], {"X-Api-Key": key})
    identity = {
        field: environ.get(variable)
        for field, variable in (
            ("automation_id", "LAP_AUTOMATION_ID"),
            ("run_id", "LAP_RUN_ID"),
            ("attempt_id", "LAP_ATTEMPT_ID"),
        )
    }
    proof = json.loads(Path("/job/event.json").read_text()).get("data")
    helper_checked(policy, identity, proof, http)
    store = Store(
        Path(environ["ARANARIUM_STATE_DIR"]) / "provider-checkpoints",
        policy,
        key,
        lambda owner: owner_checked(policy, owner, http, key),
    )
    return store.exchange(proof)


if __name__ == "__main__":
    try:
        print(json.dumps(main()))
    except (ValueError, OSError, RuntimeError, KeyError) as error:
        print(
            json.dumps(
                {"error": type(error).__name__, "outcome": "inspect_original_provider_store_run"}
            ),
            file=sys.stderr,
        )
        raise SystemExit(2) from None
