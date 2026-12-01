"""Signed generic epic ref/merge actions; no ordinary writes or default-branch merge."""

import fcntl
import json
import os
import subprocess
import tempfile
import time
from pathlib import Path

import native_github_broker as native

from collegium_pipeline import epic_integration_contract as contract

ordinary_execute = native.execute
MARKER = "Collegium-Epic-Integration: "


def prepare_lease(body, state, *, now=time.time):
    """Validate prospectively; commit ownership only at an accepted effect boundary."""
    binding = {k: body[k] for k in ("epic_id", "graph_digest", "config_digest", "policy_digest")}
    binding.update(
        target_head=body["action"]["target_head"],
        children_digest=contract.identity(body["children"]),
    )
    path = state / "lease.json"
    prior = json.loads(path.read_text()) if path.exists() else None
    action = body["action"]
    same_owner = prior and {k: prior.get(k) for k in binding} == binding
    if same_owner:
        if action.get("kind") == "ensure" and prior["bootstrap_digest"] != contract.identity(
            action
        ):
            raise ValueError("An active epic cannot refresh its frozen integration seed")

        def existing():
            pass

        existing.reconcile = True
        return existing
    closed = action.get("previous_closed")
    if action.get("kind") != "ensure" or (
        prior is not None
        and (
            not isinstance(closed, dict)
            or closed
            != {
                **prior,
                "state": closed.get("state"),
            }
            or closed["state"] not in {"cancelled", "drained"}
        )
    ):
        raise ValueError("Integration ref belongs to another accepted epic")
    if prior is None and closed is not None:
        raise ValueError("Unknown previous integration owner")
    if not body["issued_at"] - 30 <= now() <= body["expires_at"]:
        raise ValueError("Expired authority cannot acquire an integration lease")
    binding["bootstrap_digest"] = contract.identity(action)

    def commit():
        if not body["issued_at"] - 30 <= now() <= body["expires_at"]:
            raise ValueError("Expired authority cannot acquire an integration lease")
        temporary = path.with_suffix(".tmp")
        temporary.write_text(json.dumps(binding, sort_keys=True))
        temporary.replace(path)

    commit.reconcile = False
    return commit


def current_checks(read, prefix, head, required):
    checks = read(prefix + "/commits/" + head + "/check-runs?per_page=100&filter=all")
    statuses = read(prefix + "/commits/" + head + "/statuses?per_page=100")
    if checks.get("total_count", 101) > 100 or len(statuses) >= 100:
        raise ValueError("Integration quality evidence is incomplete")
    latest = {}
    for row in checks["check_runs"]:
        key = (row["name"], (row.get("app") or {}).get("id"))
        if row.get("id", 0) > latest.get(key, {}).get("id", -1):
            latest[key] = row
    legacy = {}
    for row in statuses:
        if row.get("id", 0) > legacy.get(row["context"], {}).get("id", -1):
            legacy[row["context"]] = row
    for requirement in required:
        name = requirement["name"]
        rows = [r for (n, _), r in latest.items() if n == name]
        if not any((r.get("app") or {}).get("slug") == requirement["app_slug"] for r in rows):
            raise ValueError("Required CI provider is missing: " + name)
        if name in legacy:
            rows.append(legacy[name])
        if not rows or any(
            (r.get("sha") != head or r.get("state") != "success")
            if "context" in r
            else (
                r.get("head_sha") != head
                or r.get("status") != "completed"
                or r.get("conclusion") != "success"
            )
            for r in rows
        ):
            raise ValueError("Integration requires current green CI: " + name)


def child_checked(body, policy, read):
    action = body["action"]
    if set(action) != {
        "kind",
        "expected_head",
        "target_head",
        "child_key",
        "head",
        "pr",
        "quality",
        "dependencies",
    }:
        raise ValueError("Explicit child integration action required")
    for key in ("expected_head", "target_head", "head"):
        contract.sha(action[key])
    rows = contract.graph_checked(body["graph"], body["children"], policy)
    node = rows[action["child_key"]]
    child = body["children"][action["child_key"]]
    if not isinstance(action["dependencies"], dict) or set(action["dependencies"]) != set(
        node["depends_on"]
    ):
        raise ValueError("Child dependencies need explicit accepted merge receipts")
    for commit in action["dependencies"].values():
        contract.sha(commit)
    prefix = "/repos/" + policy["repository"]
    pr_id = action["pr"]
    if type(pr_id.get("number")) is not int or pr_id["number"] <= 0:
        raise ValueError("Child PR identity required")
    pr = read(prefix + "/pulls/" + str(pr_id["number"]))
    if (
        pr.get("node_id") != pr_id.get("node_id")
        or pr.get("state") != "open"
        or pr.get("draft") is not False
        or pr.get("merged")
        or pr.get("head", {}).get("repo", {}).get("id") != policy["repository_id"]
        or pr.get("base", {}).get("repo", {}).get("id") != policy["repository_id"]
        or pr["head"].get("sha") != action["head"]
        or pr["head"].get("ref") != "collegium/" + child
        or pr["base"].get("ref") != policy["integration_branch"]
        or pr["base"].get("sha") != action["expected_head"]
        or not pr.get("body", "").startswith("<!-- collegium-run:" + child + " -->\n\n")
    ):
        raise ValueError("Child PR leaves its accepted integration revision")
    quality = action["quality"]
    if not isinstance(quality, dict) or set(quality) != {"validation", "review"}:
        raise ValueError("Independent quality receipts required")
    for receipt in quality.values():
        revision = receipt.get("revision", {})
        if (
            receipt.get("verdict") != "pass"
            or not receipt.get("session_id")
            or revision
            != {
                "head": action["head"],
                "base": action["expected_head"],
                "config_digest": body["config_digest"],
                "acceptance_digest": contract.identity(node["task"]),
            }
        ):
            raise ValueError("Child quality is stale or failed")
    if quality["validation"]["session_id"] == quality["review"]["session_id"]:
        raise ValueError("Child review must be independent")
    files = read(prefix + "/pulls/" + str(pr_id["number"]) + "/files?per_page=100")
    if (
        not files
        or len(files) >= 100
        or len(files) != pr.get("changed_files")
        or any(f.get("status") == "renamed" or "previous_filename" in f for f in files)
    ):
        raise ValueError("Child file evidence is incomplete or renames scope")
    contract.paths_checked([f["filename"] for f in files], node["paths"])
    current_checks(read, prefix, action["head"], policy["required_checks"])
    return node


def apply(
    body,
    policy,
    key,
    read,
    *,
    remote=None,
    now=time.time,
    before_effect=lambda: None,
    reconcile=False,
    observation_only=False,
):
    action = body["action"]
    branch = policy["integration_branch"]
    prefix = "/repos/" + policy["repository"]
    if read(prefix)["id"] != policy["repository_id"]:
        raise ValueError("Integration repository identity changed")
    if action.get("kind") not in {"ensure", "merge"}:
        raise ValueError("Unknown integration action")
    if action["kind"] == "ensure":
        if set(action) != {"kind", "expected_head", "target_head", "previous_closed"}:
            raise ValueError("Explicit seed and expected prior ref required")
        if action["expected_head"] is not None:
            contract.sha(action["expected_head"])
        contract.sha(action["target_head"])

    with tempfile.TemporaryDirectory(prefix="collegium-epic-integration-") as directory:

        def git(*args, check=True, input=None):
            return subprocess.run(
                ["git", *args],
                cwd=directory,
                input=input,
                text=True,
                capture_output=True,
                timeout=120,
                check=check,
                env={
                    **os.environ,
                    "GIT_TERMINAL_PROMPT": "0",
                    "GIT_AUTHOR_NAME": "Collegium integration",
                    "GIT_COMMITTER_NAME": "Collegium integration",
                    "GIT_AUTHOR_EMAIL": "collegium@users.noreply.github.com",
                    "GIT_COMMITTER_EMAIL": "collegium@users.noreply.github.com",
                    "GIT_AUTHOR_DATE": str(body["issued_at"]) + " +0000",
                    "GIT_COMMITTER_DATE": str(body["issued_at"]) + " +0000",
                },
            )

        git(
            "clone",
            "--no-checkout",
            remote or "https://github.com/" + policy["repository"] + ".git",
            ".",
        )
        ref = "refs/heads/" + branch
        observed = git("ls-remote", "--heads", "origin", ref).stdout.split()
        current = observed[0] if observed else None
        if action["kind"] == "ensure":
            head = action["target_head"]
            if current == head:
                if (
                    not reconcile
                    and read(prefix + "/git/ref/heads/" + policy["final_branch"])["object"]["sha"]
                    != head
                ):
                    raise ValueError("Seed differs from current final target")
                if not observation_only:
                    before_effect()
                return {"sha": head, "already_observed": True, "ref": branch}
            if observation_only:
                return None
            if current != action["expected_head"]:
                raise ValueError("Integration ref moved before seed")
            if read(prefix + "/git/ref/heads/" + policy["final_branch"])["object"]["sha"] != head:
                raise ValueError("Seed differs from current final target")
            if (
                current
                and git("merge-base", "--is-ancestor", current, head, check=False).returncode
            ):
                raise ValueError("Integration seed cannot rewrite history")
        else:
            # Re-observe a signed accepted merge before any new effect. Its receipt
            # binds parents and tree, so copied markers cannot authorize another tree.
            if current and current != action["expected_head"]:
                log = git(
                    "log", "--first-parent", "-1000", "--format=%H", current
                ).stdout.splitlines()
                for commit in log:
                    message = git("show", "-s", "--format=%B", commit).stdout
                    markers = [
                        line[len(MARKER) :]
                        for line in message.splitlines()
                        if line.startswith(MARKER)
                    ]
                    if len(markers) != 1:
                        continue
                    receipt = json.loads(markers[0])
                    value = receipt.get("body", {})
                    if value.get("action_id") != body["action_id"]:
                        continue
                    if receipt != contract.signed(value, key):
                        raise ValueError("Merge readback signature differs")
                    expected = {
                        "action_id": body["action_id"],
                        "epic_id": body["epic_id"],
                        "graph_digest": body["graph_digest"],
                        "config_digest": body["config_digest"],
                        "ref": branch,
                        "child_key": action["child_key"],
                        "child_id": body["children"][action["child_key"]],
                        "parents": [action["expected_head"], action["head"]],
                        "tree": git("show", "-s", "--format=%T", commit).stdout.strip(),
                    }
                    if (
                        value != expected
                        or git("show", "-s", "--format=%P", commit).stdout.split()
                        != expected["parents"]
                    ):
                        raise ValueError("Merge readback parents or tree differ")
                    return {
                        "sha": commit,
                        "observed_head": current,
                        "already_observed": True,
                        "ref": branch,
                    }
            if observation_only:
                return None
            if current != action["expected_head"]:
                raise ValueError("Integration ref moved before accepted merge")
            child_checked(body, policy, read)
            if git("merge-base", "--is-ancestor", current, action["head"], check=False).returncode:
                raise ValueError("Child must be refreshed against current integration base")
            if git(
                "merge-base", "--is-ancestor", action["target_head"], current, check=False
            ).returncode:
                raise ValueError("Integration left its frozen final target ancestry")
            for dep, commit in action["dependencies"].items():
                if git("merge-base", "--is-ancestor", commit, current, check=False).returncode:
                    raise ValueError("Prerequisite merge is absent from integration ancestry")
                message = git("show", "-s", "--format=%B", commit).stdout
                markers = [
                    line[len(MARKER) :] for line in message.splitlines() if line.startswith(MARKER)
                ]
                if len(markers) != 1:
                    raise ValueError("Prerequisite lacks an accepted integration receipt")
                receipt = json.loads(markers[0])
                value = receipt.get("body", {})
                if (
                    receipt != contract.signed(value, key)
                    or any(
                        value.get(k) != body[k]
                        for k in ("epic_id", "graph_digest", "config_digest")
                    )
                    or value.get("ref") != branch
                    or value.get("child_key") != dep
                    or value.get("child_id") != body["children"][dep]
                    or value.get("parents")
                    != git("show", "-s", "--format=%P", commit).stdout.split()
                    or value.get("tree") != git("show", "-s", "--format=%T", commit).stdout.strip()
                ):
                    raise ValueError("Prerequisite integration receipt differs")
            # Independently inspect actual Git paths, not just provider PR metadata.
            node = next(n for n in body["graph"]["tickets"] if n["key"] == action["child_key"])
            paths = (
                git("diff", "--name-only", "--no-renames", "-z", current, action["head"])
                .stdout.rstrip("\0")
                .split("\0")
            )
            contract.paths_checked(paths, node["paths"])
            merged = git("merge-tree", "--write-tree", current, action["head"])
            tree = contract.sha(merged.stdout.splitlines()[0])
            receipt = contract.signed(
                {
                    "action_id": body["action_id"],
                    "epic_id": body["epic_id"],
                    "graph_digest": body["graph_digest"],
                    "config_digest": body["config_digest"],
                    "ref": branch,
                    "child_key": action["child_key"],
                    "child_id": body["children"][action["child_key"]],
                    "parents": [current, action["head"]],
                    "tree": tree,
                },
                key,
            )
            head = git(
                "commit-tree",
                tree,
                "-p",
                current,
                "-p",
                action["head"],
                input="Integrate accepted epic child\n\n"
                + MARKER
                + json.dumps(receipt, sort_keys=True)
                + "\n",
            ).stdout.strip()
        if not body["issued_at"] - 30 <= now() <= body["expires_at"]:
            raise ValueError("Integration authority expired; no new push")
        # Explicit expected ref is a CAS, with a separate ancestry check above.
        # No arbitrary ref, reset, deletion, default branch or PR-target merge.
        before_effect()
        git("push", "--force-with-lease=" + ref + ":" + (current or ""), "origin", head + ":" + ref)
        observed = git("ls-remote", "--heads", "origin", ref).stdout.split()
        if not observed or observed[0] != head:
            raise ValueError("Integration push outcome requires readback")
        return {"sha": head, "already_observed": False, "ref": branch}


def execute(scope, request):
    policy = contract.policy_checked(json.loads(Path("integration_scope.json").read_text()), scope)
    prefix = "/repos/" + policy["repository"] + "/epic-integration"
    state = Path(os.environ.get("ARANARIUM_STATE_DIR", "/state")) / "epic-integration"
    state.mkdir(parents=True, mode=0o700, exist_ok=True)
    if request["method"] == "GET" and request["path"] == prefix + "/lease":
        if request.get("payload") is not None:
            raise ValueError("Lease observation needs no payload")
        path = state / "lease.json"
        return 200, {"lease": json.loads(path.read_text()) if path.exists() else None}
    observing = request["method"] == "GET" and request["path"] == prefix + "/observe"
    if request["method"] == "GET" and not observing:
        return ordinary_execute(scope, request)
    if (not observing and (request["method"] != "EPIC_ACTION" or request["path"] != prefix)) or set(
        request
    ) != {"method", "path", "payload"}:
        raise ValueError("Only signed integration actions are granted")
    key = os.environ.get("PIPELINE_CONTROL_KEY", "")
    body = contract.verified(request["payload"], policy, key)

    def read(path):
        status, value = native.http_request("GET", path)
        if status != 200:
            raise ValueError("Integration provider read failed")
        return value

    with (state / "lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        # Pre-effect refusal leaves ownership untouched; unknown pushes retain it.
        commit_lease = prepare_lease(body, state)
        if observing and not commit_lease.reconcile:
            return 200, {"observed": False}
        result = apply(
            body,
            policy,
            key,
            read,
            before_effect=commit_lease,
            reconcile=commit_lease.reconcile,
            observation_only=observing,
        )
        return 200, ({"observed": result is not None, **(result or {})} if observing else result)


if __name__ == "__main__":
    native.execute = execute
    native.main()
