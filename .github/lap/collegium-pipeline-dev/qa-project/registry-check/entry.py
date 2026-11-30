"""Read-only registry probe and isolated candidate precommit checks; no LLM or Git writes."""

import hashlib
import json
import os
import re
import signal
import subprocess
import tempfile
import time
from pathlib import Path

from candidate_artifacts import decode_candidate


def probe():
    token = os.environ.get("NPM_TOKEN", "")
    status, code = 0, None
    if token:
        config = (
            "\n".join(
                [
                    "url = "
                    + json.dumps(
                        "https://artifactory.infrateam.xyz:443/artifactory/api/npm/npm/@pdffiller/flaky-reporter/-/@pdffiller/flaky-reporter-0.0.3.tgz"
                    ),
                    "header = " + json.dumps("Authorization: Bearer " + token),
                ]
            )
            + "\n"
        )
        r = subprocess.run(
            [
                "curl",
                "--silent",
                "--head",
                "--max-time",
                "45",
                "--output",
                "/dev/null",
                "--write-out",
                "%{http_code}",
                "--config",
                "-",
            ],
            input=config,
            capture_output=True,
            text=True,
            check=False,
        )
        code = r.returncode
        if r.stdout.isdigit():
            status = int(r.stdout)
    value = {
        "env_present": bool(token),
        "http_status": status,
        "transport_exit_code": code,
        "method": "HEAD",
        "host": "artifactory.infrateam.xyz",
    }
    print("COLLEGIUM_QA_REGISTRY=" + json.dumps(value), flush=True)
    return 0 if status == 200 and code == 0 else 2


def progress(phase, **data):
    print(
        "COLLEGIUM_QA_PROGRESS=" + json.dumps({"phase": phase, "at": time.time(), **data}),
        flush=True,
    )


def validate(event):
    scope = json.loads(Path("registry-check/scope.json").read_text())
    if set(event) != {"action", "base", "candidate", "request_id"} or not re.fullmatch(
        "[0-9a-f]{40}", event["base"]
    ):
        raise ValueError("Unknown candidate check")
    files = decode_candidate(event["candidate"])
    if set(files) != set(scope["allowed_paths"]):
        raise ValueError("Candidate differs from the exact six-file scope")
    with tempfile.TemporaryDirectory(prefix="qa-candidate-") as name:
        root = Path(name)

        def git(*args):
            return subprocess.check_output(
                ["git", *args], cwd=root, text=True, stderr=subprocess.DEVNULL, timeout=180
            ).strip()

        progress("clone_started")
        git(
            "clone",
            "--no-checkout",
            "--depth",
            "1",
            "--single-branch",
            "--branch",
            scope["base_branch"],
            "https://github.com/" + scope["repository"] + ".git",
            ".",
        )
        progress("clone_finished")
        current = git(
            "ls-remote", "--heads", "origin", "refs/heads/" + scope["base_branch"]
        ).split()
        if current != [event["base"], "refs/heads/" + scope["base_branch"]]:
            raise ValueError("QA epic base moved")
        git("checkout", "--detach", event["base"])
        for p, text in files.items():
            target = root / p
            if any(x.is_symlink() for x in [target, *target.parents]):
                raise ValueError("Candidate path crosses a symlink")
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(text)
        run_env = dict(os.environ)
        version = (root / ".nvmrc").read_text().strip().removeprefix("v")
        node_bin = (
            Path(run_env.get("NVM_DIR", str(Path.home() / ".nvm")))
            / "versions/node"
            / ("v" + version)
            / "bin"
        )
        run_env["PATH"] = str(node_bin) + os.pathsep + run_env.get("PATH", "")
        rows = []
        for index, argv in enumerate(scope["validation_commands"]):
            progress("command_started", index=index)
            with tempfile.TemporaryFile() as log:
                child = subprocess.Popen(
                    argv,
                    cwd=root,
                    env=run_env,
                    stdout=log,
                    stderr=subprocess.STDOUT,
                    start_new_session=True,
                )
                deadline = time.monotonic() + 600
                while True:
                    try:
                        code = child.wait(timeout=min(30, max(0.01, deadline - time.monotonic())))
                        break
                    except subprocess.TimeoutExpired:
                        if time.monotonic() >= deadline:
                            os.killpg(child.pid, signal.SIGKILL)
                            child.wait()
                            code = 124
                            break
                        size = os.fstat(log.fileno()).st_size
                        tail = os.pread(log.fileno(), min(size, 1500), max(0, size - 1500))
                        progress(
                            "command_running",
                            index=index,
                            log_tail=tail.decode("utf-8", errors="replace").replace(
                                os.environ.get("NPM_TOKEN") or "__NO_TOKEN__", "[REDACTED]"
                            ),
                        )
                log.seek(0)
                content = log.read()
            rows.append(
                {
                    "argv": argv,
                    "exit_code": code,
                    "log_sha256": hashlib.sha256(content).hexdigest(),
                    "log_bytes": len(content),
                    "log_tail": content.decode("utf-8", errors="replace")[-3000:].replace(
                        os.environ.get("NPM_TOKEN") or "__NO_TOKEN__", "[REDACTED]"
                    ),
                }
            )
            progress("command_finished", index=index, exit_code=code, log_tail=rows[-1]["log_tail"])
        unchanged = all((root / p).read_text() == text for p, text in files.items())
        tracked = set(git("diff", "--name-only").splitlines())
        untouched = tracked <= set(scope["allowed_paths"])
        value = {
            "request_id": event["request_id"],
            "candidate_sha256": event["candidate"]["sha256"],
            "base": event["base"],
            "results": rows,
            "files_unchanged": unchanged,
            "protected_files_unchanged": untouched,
            "passed": unchanged and untouched and all(r["exit_code"] == 0 for r in rows),
        }
        print("COLLEGIUM_QA_CANDIDATE=" + json.dumps(value), flush=True)
        return 0 if value["passed"] else 2


def main():
    progress("script_started")
    event = json.loads(Path("/job/event.json").read_text()).get("data")
    if event == {"action": "qa-registry-check"}:
        return probe()
    if isinstance(event, dict) and event.get("action") == "qa-candidate-check":
        return validate(event)
    raise ValueError("Unknown QA diagnostic")


if __name__ == "__main__":
    raise SystemExit(main())
