"""Bounded controller child recovery; no new native run or resumed schedule."""

import hashlib
import hmac
import json
import os
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path


def main(entry, environ=None, launch=None, pause=None):
    environ = dict(os.environ if environ is None else environ)
    event = json.loads(Path("/job/event.json").read_text())["data"]
    automatic = event.get("action") in {"ticket", "mcp-pilot"} and event.get("operation") in {
        "start",
        "start-jira",
        "review-findings",
        "projection-apply",
    }
    automatic = automatic or (
        event.get("action") == "epic"
        and event.get("profile") in {"epic-execution", "epic-native", "epic-template"}
        and event.get("operation") in {"start", "start-jira", "resume", "refresh-final-target"}
    )
    state = Path(environ.get("ARANARIUM_STATE_DIR", "/state")) / (
        "mcp-pilot" if event.get("action") == "mcp-pilot" else "collegium-pipeline"
    )
    child = None

    def stop(signum, _frame):
        if child is not None:
            child.terminate()
        raise SystemExit(128 + signum)

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    for generation in range(4):
        child = (launch or subprocess.Popen)([sys.executable, entry], env=environ)
        code = child.wait()
        if not automatic or code not in {75, -9, -15, 137, 143} or generation == 3:
            return code if code >= 0 else 128 - code
        state.mkdir(mode=0o700, parents=True, exist_ok=True)
        witness = {
            "automation_id": environ["LAP_AUTOMATION_ID"],
            "run_id": environ["LAP_RUN_ID"],
            "attempt_id": environ["LAP_ATTEMPT_ID"],
            "generation": generation + 1,
            "exit_code": code,
        }
        body = json.dumps(witness, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()
        witness["mac"] = hmac.new(
            environ["PIPELINE_CONTROL_KEY"].encode(), body, hashlib.sha256
        ).hexdigest()
        path = state / "automatic-restart.json"
        temporary = path.with_suffix(".tmp")
        temporary.write_text(json.dumps(witness))
        temporary.chmod(0o600)
        temporary.replace(path)
        loss = state / "automatic-service-loss.json"
        cache_lost = False
        if loss.exists():
            proof = json.loads(loss.read_text())
            signature = proof.pop("mac", "")
            encoded = json.dumps(proof, sort_keys=True, separators=(",", ":")).encode()
            if hmac.compare_digest(
                hmac.new(
                    environ["PIPELINE_CONTROL_KEY"].encode(), encoded, hashlib.sha256
                ).hexdigest(),
                str(signature),
            ) and all(
                proof.get(k) == witness[k] for k in ("automation_id", "run_id", "attempt_id")
            ):
                for name in ("journal.sqlite3", "journal.sqlite3-wal", "journal.sqlite3-shm"):
                    (state / name).unlink(missing_ok=True)
                shutil.rmtree(state / "artifacts", ignore_errors=True)
                loss.unlink()
                cache_lost = True
        environ["PIPELINE_AUTOMATIC_RECOVERY"] = str(path)
        delay = (5, 15, 30)[generation]
        print(
            "COLLEGIUM_AUTOMATIC_RESTART="
            + json.dumps(
                {
                    **{k: witness[k] for k in ["generation", "exit_code", "run_id", "attempt_id"]},
                    "service_cache_lost": cache_lost,
                    "retry_delay_seconds": delay,
                }
            ),
            flush=True,
        )
        (pause or time.sleep)(delay)
    return 75


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1]))
