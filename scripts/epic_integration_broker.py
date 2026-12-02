"""Signed generic epic ref/merge actions; no ordinary writes or default-branch merge."""

import contextlib
import fcntl
import json
import os
import subprocess
import tempfile
import time
from pathlib import Path
from urllib.parse import quote

import native_github_broker as native

from collegium_pipeline import epic_integration_contract as contract
from collegium_pipeline.transport import JsonHttp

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
    native = body["schema_version"] == "epic-integration-action/v2"
    action = body["bootstrap"] if native else body["action"]
    same_owner = prior and {k: prior.get(k) for k in binding} == binding
    if same_owner:
        if (native or action.get("kind") == "ensure") and prior[
            "bootstrap_digest"
        ] != contract.identity(action):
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
    if prior is None and closed is not None and not native:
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


def parent_checked(body, policy, key, *, http=None):
    """A new effect belongs to the currently running manual DEV controller."""
    if policy["schema_version"] != "epic-integration-policy/v2":
        return
    http = http or JsonHttp(policy["server"], {"X-Api-Key": key}, timeout=30)
    caller = body["native_identity"]
    path = "/api/automations/" + policy["owner"]
    owner, _ = http.request("GET", path)
    current, _ = http.request("GET", path + "/runs/" + caller["run_id"])
    attempts = current.get("attempts") or []
    item = current.get("item") or {}
    event = item.get("event") or {}
    data = event.get("data") or {}
    if (
        owner.get("project_id") != policy["project_id"]
        or owner.get("status") != "paused"
        or owner.get("running_run_id") != caller["run_id"]
        or current.get("id") != caller["run_id"]
        or current.get("automation_id") != policy["owner"]
        or current.get("status") != "running"
        or current.get("started_by", {}).get("kind") != "person"
        or not 1 <= len(attempts) <= 2
        or attempts[-1].get("status") != "running"
        or caller["attempt_id"] != attempts[-1].get("id")
        or attempts[0].get("n") != 1
        or item.get("source") != "manual"
        or event.get("type") != "lap.automation.manual"
        or data.get("action") != "epic"
        or data.get("profile") != "epic-native"
        or data.get("operation") not in {"start", "start-jira", "resume"}
        or data["operation"] == "resume"
        and data.get("run_id") != body["epic_id"]
        or data["operation"] == "start"
        and contract.normalized_graph(data.get("graph"), policy["allowed_paths"]) != body["graph"]
    ):
        raise ValueError("Integration effect lacks its current person-started native owner")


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


def probe(body, policy, read, *, before_effect, observation_only, write):
    """Only create/close this graph's draft probe; never merge or retarget a PR."""
    action = body["action"]
    fields = {"kind", "operation", "head", "target_head"}
    closing = action.get("operation") == "close"
    if closing:
        fields |= {"pr", "final_pr"}
    if (
        policy["schema_version"] != "epic-integration-policy/v2"
        or not policy["ci_probe"]
        or set(action) != fields
        or action.get("operation") not in {"ensure", "close"}
    ):
        raise ValueError("Explicit graph CI-probe capability required")
    contract.sha(action["head"])
    contract.sha(action["target_head"])
    prefix = "/repos/" + policy["repository"]
    branch, target = policy["integration_branch"], policy["final_branch"]
    marker = "<!-- collegium-epic-ci:" + body["epic_id"] + " -->\n\n"

    def checked(pr, *, final=False):
        expected = "collegium/" + body["epic_id"] if final else branch
        tag = "<!-- collegium-run:" + body["epic_id"] + " -->" if final else marker
        if (
            type(pr.get("number")) is not int
            or not pr.get("node_id")
            or pr.get("merged") is not False
            or pr.get("draft") is not (not final)
            or tag not in (pr.get("body") or "")
            or pr["head"].get("ref") != expected
            or pr["base"].get("ref") != target
            or any(
                pr[side].get("repo", {}).get("id") != policy["repository_id"]
                for side in ("head", "base")
            )
        ):
            raise ValueError("CI probe/final PR identity differs from its graph")
        contract.sha(pr["head"]["sha"])
        if final and (
            pr.get("state") != "open"
            or pr["head"]["sha"] != action["head"]
            or pr["base"]["sha"] != action["target_head"]
            or pr.get("mergeable") is not True
        ):
            raise ValueError("Final PR is not the accepted current integration")
        return pr

    def refs_checked():
        if (
            read(prefix + "/git/ref/heads/" + quote(branch, safe=""))["object"]["sha"]
            != action["head"]
            or read(prefix + "/git/ref/heads/" + quote(target, safe=""))["object"]["sha"]
            != action["target_head"]
        ):
            raise ValueError("CI probe refs changed before the effect")

    rows = read(
        prefix
        + "/pulls?state=all&head="
        + quote(policy["repository"].split("/")[0] + ":" + branch, safe="")
        + "&base="
        + quote(target, safe="")
        + "&per_page=100"
    )
    if not isinstance(rows, list) or len(rows) >= 100:
        raise ValueError("CI probe search is incomplete")
    matches = [r for r in rows if marker in (r.get("body") or "")]
    if len(matches) > 1:
        raise ValueError("Multiple graph CI probes require reconciliation")
    pr = checked(read(prefix + "/pulls/" + str(matches[0]["number"]))) if matches else None
    if closing:
        if not pr or action["pr"] != {k: pr[k] for k in ("number", "node_id")}:
            raise ValueError("Only the graph's exact CI probe may close")
        if pr["state"] != "closed":
            if observation_only:
                return None
            final_id = action["final_pr"]
            if set(final_id) != {"number", "node_id"} or type(final_id["number"]) is not int:
                raise ValueError("Explicit final PR identity required")
            final = checked(read(prefix + "/pulls/" + str(final_id["number"])), final=True)
            if final_id["node_id"] != final["node_id"]:
                raise ValueError("Final PR identity changed")
            runs, checks, statuses = contract.workflow_evidence(
                read, prefix, action["head"], final["number"]
            )

            def selected(path):
                return (
                    {"total_count": len(checks), "check_runs": checks}
                    if "/check-runs?" in path
                    else statuses
                )

            current_checks(selected, prefix, action["head"], policy["required_checks"])
            refs_checked()
            checked(read(prefix + "/pulls/" + str(final_id["number"])), final=True)
            before_effect()
            write("PATCH", prefix + "/pulls/" + str(pr["number"]), {"state": "closed"})
            pr = checked(read(prefix + "/pulls/" + str(pr["number"])))
            if pr["state"] != "closed":
                raise ValueError("CI probe closure not observed")
    elif pr is None:
        if observation_only:
            return None
        if action["head"] == action["target_head"]:
            raise ValueError("CI probe needs an actual integrated diff")
        refs_checked()
        before_effect()
        write(
            "POST",
            prefix + "/pulls",
            {
                "title": "[Collegium CI probe] " + body["graph"]["epic"]["title"][:120],
                "head": branch,
                "base": target,
                "draft": True,
                "body": marker
                + (
                    "Temporary integration CI. The controller closes this "
                    "after the final PR is green. "
                    "Do not merge."
                ),
            },
        )
        # Re-read by stable identity, including after an unknown POST reply on retry.
        return probe(
            body, policy, read, before_effect=before_effect, observation_only=True, write=write
        )
    elif pr["state"] != "open":
        raise ValueError("CI probe was closed before final acceptance")
    return {
        "sha": pr["head"]["sha"],
        "ref": branch,
        "state": pr["state"],
        "pr": {k: pr[k] for k in ("number", "node_id")},
    }


def child_checked(body, policy, read, *, refresh=False):
    action = body["action"]
    fields = {"kind", "target_head", "child_key", "head", "pr", "quality", "dependencies"}
    fields |= {"old_base", "integration_head"} if refresh else {"expected_head"}
    if set(action) != fields:
        raise ValueError("Explicit child integration action required")
    for key in (
        ("old_base", "integration_head", "target_head", "head")
        if refresh
        else ("expected_head", "target_head", "head")
    ):
        contract.sha(action[key])
    accepted_base = action["old_base"] if refresh else action["expected_head"]
    provider_base = action["integration_head"] if refresh else action["expected_head"]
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
        or not pr.get("body", "").startswith("<!-- collegium-run:" + child + " -->\n\n")
    ):
        raise ValueError("Child PR leaves its accepted integration revision")
    # PR metadata may retain its creation-time base SHA after the branch advances.
    # The exact live ref and the later Git ancestry/CAS checks supply authority;
    # the PR's repository, branch identity, head and quality remain mandatory.
    current = read(prefix + "/git/ref/heads/" + policy["integration_branch"])
    if (
        current.get("ref") != "refs/heads/" + policy["integration_branch"]
        or (current.get("object") or {}).get("type") != "commit"
        or current["object"].get("sha") != provider_base
    ):
        raise ValueError("Child integration ref differs from the accepted current revision")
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
                "base": accepted_base,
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


@contextlib.contextmanager
def repository(policy, body, remote=None):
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
        yield git


def api_aligned(read, policy, branch, git_head):
    value = read("/repos/" + policy["repository"] + "/git/ref/heads/" + branch)
    return (
        value.get("ref") == "refs/heads/" + branch
        and (value.get("object") or {}).get("type") == "commit"
        and value["object"].get("sha") == git_head
    )


def confirm_ref(git, policy, branch, parent, head, before_effect):
    if policy["schema_version"] != "epic-integration-policy/v2":
        return

    def observed():
        tokens = git("ls-remote", "--heads", "origin", "refs/heads/" + branch).stdout.split()
        return tokens[0] if len(tokens) == 2 and tokens[1] == "refs/heads/" + branch else None

    native.confirm_published_ref(
        policy["repository"],
        branch,
        parent,
        head,
        {
            "parents": git("show", "-s", "--format=%P", head).stdout.split(),
            "tree": git("show", "-s", "--format=%T", head).stdout.strip(),
            "message": git("show", "-s", "--format=%B", head).stdout,
        },
        observed,
        authorize=before_effect,
    )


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
    write=None,
):
    action = body["action"]
    branch = policy["integration_branch"]
    prefix = "/repos/" + policy["repository"]
    if read(prefix)["id"] != policy["repository_id"]:
        raise ValueError("Integration repository identity changed")
    if action.get("kind") == "probe":
        return probe(
            body,
            policy,
            read,
            before_effect=before_effect,
            observation_only=observation_only,
            write=write,
        )
    if action.get("kind") == "refresh":
        if policy["schema_version"] != "epic-integration-policy/v2" or not policy["child_refresh"]:
            raise ValueError("Child refresh requires its explicit native policy grant")
        return refresh_child(
            body,
            policy,
            key,
            read,
            remote=remote,
            now=now,
            before_effect=before_effect,
            observation_only=observation_only,
        )
    if action.get("kind") not in {"ensure", "merge"}:
        raise ValueError("Unknown integration action")
    if action["kind"] == "ensure":
        if set(action) != {"kind", "expected_head", "target_head", "previous_closed"}:
            raise ValueError("Explicit seed and expected prior ref required")
        if action["expected_head"] is not None:
            contract.sha(action["expected_head"])
        contract.sha(action["target_head"])

    with repository(policy, body, remote) as git:
        ref = "refs/heads/" + branch
        observed = git("ls-remote", "--heads", "origin", ref).stdout.split()
        current = observed[0] if observed else None
        if action["kind"] == "ensure":
            head = action["target_head"]
            if current == head:
                if (
                    not reconcile
                    and not observation_only
                    and read(prefix + "/git/ref/heads/" + policy["final_branch"])["object"]["sha"]
                    != head
                ):
                    raise ValueError("Seed differs from current final target")
                if policy["schema_version"] == "epic-integration-policy/v2" and not api_aligned(
                    read, policy, branch, current
                ):
                    if observation_only:
                        return None
                    raise native.RefPublicationUnresolved(
                        "Existing seed lacks aligned provider refs"
                    )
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
                    if policy["schema_version"] == "epic-integration-policy/v2" and not api_aligned(
                        read, policy, branch, current
                    ):
                        return None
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
        try:
            git(
                "push",
                "--force-with-lease=" + ref + ":" + (current or ""),
                "origin",
                head + ":" + ref,
            )
        except subprocess.CalledProcessError:
            if policy["schema_version"] != "epic-integration-policy/v2":
                raise
        confirm_ref(git, policy, branch, current, head, before_effect)
        observed = git("ls-remote", "--heads", "origin", ref).stdout.split()
        if not observed or observed[0] != head:
            raise ValueError("Integration push outcome requires readback")
        return {"sha": head, "already_observed": False, "ref": branch}


def refresh_child(body, policy, key, read, *, remote, now, before_effect, observation_only):
    action = body["action"]
    child = body["children"][action["child_key"]]
    branch = "collegium/" + child
    parents = [action["head"], action["integration_head"]]
    with repository(policy, body, remote) as git:
        ref = "refs/heads/" + branch
        observed = git("ls-remote", "--heads", "origin", ref).stdout.split()
        current = observed[0] if observed else None
        if current and current != parents[0]:
            for commit in git(
                "log", "--first-parent", "-1000", "--format=%H", current
            ).stdout.splitlines():
                lines = [
                    line[len(MARKER) :]
                    for line in git("show", "-s", "--format=%B", commit).stdout.splitlines()
                    if line.startswith(MARKER)
                ]
                if len(lines) != 1:
                    continue
                receipt = json.loads(lines[0])
                value = receipt.get("body", {})
                if value.get("action_id") != body["action_id"]:
                    continue
                expected = {
                    "action_id": body["action_id"],
                    "epic_id": body["epic_id"],
                    "graph_digest": body["graph_digest"],
                    "config_digest": body["config_digest"],
                    "ref": branch,
                    "child_key": action["child_key"],
                    "child_id": child,
                    "parents": parents,
                    "tree": git("show", "-s", "--format=%T", commit).stdout.strip(),
                }
                if (
                    receipt != contract.signed(expected, key)
                    or value != expected
                    or git("show", "-s", "--format=%P", commit).stdout.split() != parents
                ):
                    raise ValueError("Child refresh receipt parents or tree differ")
                if not api_aligned(read, policy, branch, current):
                    return None
                return {
                    "sha": commit,
                    "ref": branch,
                    "observed_head": current,
                    "already_observed": True,
                }
        if observation_only:
            return None
        if current != action["head"]:
            raise ValueError("Child branch moved before graph-authorized refresh")
        try:
            node = child_checked(body, policy, read, refresh=True)
        except ValueError as exc:
            # No before_effect, push, API write or lease acquisition was reached.
            raise native.PreEffectRefused(str(exc)) from exc
        integration_ref = "refs/heads/" + policy["integration_branch"]

        def current_base():
            row = git("ls-remote", "--heads", "origin", integration_ref).stdout.split()
            return row[0] if row else None

        if (
            current_base() != action["integration_head"]
            or action["old_base"] == action["integration_head"]
        ):
            raise ValueError("Child refresh requires the current changed integration base")
        for ancestor, descendant in [
            (action["old_base"], action["head"]),
            (action["old_base"], action["integration_head"]),
            (action["target_head"], action["old_base"]),
        ]:
            if git("merge-base", "--is-ancestor", ancestor, descendant, check=False).returncode:
                raise ValueError("Child refresh left its accepted ancestry")
        if (
            git(
                "merge-base",
                "--is-ancestor",
                action["head"],
                action["integration_head"],
                check=False,
            ).returncode
            == 0
        ):
            raise ValueError("Child is already integrated; reconcile its accepted merge")
        old_paths = (
            git("diff", "--name-only", "--no-renames", "-z", action["old_base"], action["head"])
            .stdout.rstrip("\0")
            .split("\0")
        )
        contract.paths_checked(old_paths, node["paths"])
        tree = contract.sha(
            git("merge-tree", "--write-tree", parents[0], parents[1]).stdout.splitlines()[0]
        )
        new_paths = (
            git("diff", "--name-only", "--no-renames", "-z", action["integration_head"], tree)
            .stdout.rstrip("\0")
            .split("\0")
        )
        if (
            set(new_paths) != set(old_paths)
            or git("ls-tree", "-z", action["head"], "--", *sorted(old_paths)).stdout
            != git("ls-tree", "-z", tree, "--", *sorted(old_paths)).stdout
        ):
            raise ValueError("Refresh would replace the accepted candidate bytes or modes")
        contract.paths_checked(new_paths, node["paths"])
        receipt = contract.signed(
            {
                "action_id": body["action_id"],
                "epic_id": body["epic_id"],
                "graph_digest": body["graph_digest"],
                "config_digest": body["config_digest"],
                "ref": branch,
                "child_key": action["child_key"],
                "child_id": child,
                "parents": parents,
                "tree": tree,
            },
            key,
        )
        head = git(
            "commit-tree",
            tree,
            "-p",
            parents[0],
            "-p",
            parents[1],
            input="Refresh accepted epic child\n\n"
            + MARKER
            + json.dumps(receipt, sort_keys=True)
            + "\n",
        ).stdout.strip()
        if (
            not body["issued_at"] - 30 <= now() <= body["expires_at"]
            or current_base() != action["integration_head"]
        ):
            raise ValueError("Child refresh authority or integration head changed")
        before_effect()
        try:
            git("push", "--force-with-lease=" + ref + ":" + current, "origin", head + ":" + ref)
        except subprocess.CalledProcessError:
            if policy["schema_version"] != "epic-integration-policy/v2":
                raise
        confirm_ref(git, policy, branch, current, head, before_effect)
        observed = git("ls-remote", "--heads", "origin", ref).stdout.split()
        if not observed or observed[0] != head:
            raise ValueError("Child refresh push requires readback")
        return {"sha": head, "ref": branch, "already_observed": False}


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
    if policy["schema_version"] == "epic-integration-policy/v2" and body["purpose"] != (
        "observe" if observing else "write"
    ):
        raise ValueError("Read authority cannot be promoted to an integration write")

    def read(path):
        status, value = native.http_request("GET", path)
        if status != 200:
            raise ValueError("Integration provider read failed")
        return value

    def write(method, path, payload):
        status, value = native.http_request(method, path, payload)
        if status not in {200, 201}:
            raise ValueError("CI probe effect outcome requires reconciliation")
        return value

    with (state / "lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        # Pre-effect refusal leaves ownership untouched; unknown pushes retain it.
        commit_lease = prepare_lease(body, state)
        if (
            observing
            and not commit_lease.reconcile
            and (
                policy["schema_version"] != "epic-integration-policy/v2"
                or body["action"]["kind"] == "ensure"
            )
        ):
            return 200, {"observed": False}

        def before_effect():
            parent_checked(body, policy, key)
            if not body["issued_at"] - 30 <= time.time() <= body["expires_at"]:
                raise ValueError("Native integration authority expired before effect")
            commit_lease()

        result = apply(
            body,
            policy,
            key,
            read,
            before_effect=before_effect,
            reconcile=commit_lease.reconcile,
            observation_only=observing,
            write=write,
        )
        # Observation never acquires/transfers the lease. A later typed write
        # checkpoints the canonical bootstrap before acquiring any missing cache.
        return 200, ({"observed": result is not None, **(result or {})} if observing else result)


if __name__ == "__main__":
    native.execute = execute
    native.main()
