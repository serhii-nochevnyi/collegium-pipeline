"""Run only inside a pinned Collegium script executor with repository credentials at egress."""

import base64
import hashlib
import json
import os
import re
import subprocess
import tempfile
import zlib
from pathlib import Path
from urllib.parse import unquote, urlsplit

MARKER = "COLLEGIUM_BROKER_RESPONSE="


def identity(value):
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


def decode_request(value):
    if not isinstance(value, dict):
        raise ValueError("RPC data must be an object")
    if "encoding" not in value:
        return value
    if set(value) != {"encoding", "data", "request_digest"} or value["encoding"] not in {
        "zlib-base64",
        "git-text-zlib-base64",
    }:
        raise ValueError("Unknown RPC encoding")
    data = value["data"]
    if not isinstance(data, str) or len(data) > 256_000:
        raise ValueError("Compressed RPC exceeds the input limit")
    try:
        decoder = zlib.decompressobj()
        raw = decoder.decompress(base64.b64decode(data, validate=True), 2_000_001)
        if (
            len(raw) > 2_000_000
            or not decoder.eof
            or decoder.unused_data
            or decoder.unconsumed_tail
        ):
            raise ValueError("RPC exceeds its expansion limit or has trailing data")
        request = json.loads(raw)
    except (zlib.error, UnicodeError) as exc:
        raise ValueError("Invalid compressed RPC") from exc
    if isinstance(request, dict) and value["encoding"] == "git-text-zlib-base64":
        if request.get("method") != "GIT_COMMIT":
            raise ValueError("Text transport is only for Git commits")
        changes = (request.get("payload") or {}).get("fileChanges", {})
        for row in changes.get("additions", []):
            text = row.pop("text")
            if not isinstance(text, str) or "contents" in row:
                raise ValueError("Text transport contains an invalid file")
            row["contents"] = base64.b64encode(text.encode("utf-8")).decode()
    if not isinstance(request, dict) or identity(request) != value["request_digest"]:
        raise ValueError("RPC digest differs after decompression")
    return request


def branch_name(value):
    if not isinstance(value, str) or not re.fullmatch(r"collegium/[a-f0-9-]{36}", value):
        raise ValueError("Only a run-owned task branch is permitted")
    return value


def commit_sha(value):
    if not isinstance(value, str) or not re.fullmatch(r"[0-9a-f]{40}", value):
        raise ValueError("An exact commit SHA is required")
    return value


def check_scope(scope, request):
    method, path, payload = request["method"], request["path"], request.get("payload")
    prefix = "/repos/" + scope["repository"]
    split = urlsplit(path)
    decoded = unquote(split.path)
    if (
        not path.startswith(prefix)
        or split.scheme
        or split.netloc
        or split.fragment
        or "\\" in decoded
        or any(x in {".", ".."} for x in decoded.split("/"))
    ):
        raise ValueError("Request leaves the pinned repository")
    suffix = decoded[len(prefix) :]
    if method == "GET":
        if not re.fullmatch(
            r"(?:|/git/(?:ref/heads/.+|commits/[0-9a-f]{40}|trees/[0-9a-f]{40})|/pulls(?:/\d+)?|/commits/[0-9a-f]{40}/(?:check-runs|statuses)|/check-runs/\d+/annotations|/actions/(?:runs/\d+|jobs/\d+(?:/logs)?))",
            suffix,
        ):
            raise ValueError("Read endpoint is not permitted")
    elif method == "POST" and suffix == "/git/refs":
        branch_name(payload.get("ref", "").removeprefix("refs/heads/"))
        commit_sha(payload.get("sha"))
    elif method == "POST" and suffix == "/pulls":
        branch = branch_name(payload.get("head"))
        draft = scope.get("pr_draft", False)
        if payload.get("base") != scope["base_branch"] or payload.get("draft") is not draft:
            raise ValueError("PR must target the pinned base as a reviewable PR")
        if f"<!-- collegium-run:{branch.split('/')[1]} -->" not in payload.get("body", ""):
            raise ValueError("PR run marker is absent")
    elif method == "GIT_COMMIT" and suffix == "/git/commit-on-branch":
        branch = payload.get("branch", {})
        if branch.get("repositoryNameWithOwner") != scope["repository"]:
            raise ValueError("Commit repository changed")
        branch_name(branch.get("branchName"))
        commit_sha(payload.get("expectedHeadOid"))
    elif method == "PR_MODE" and suffix == "/pull-mode":
        if scope.get("pr_mode_changes") is not True or not isinstance(payload, dict):
            raise ValueError("PR mode changes are not in the pinned scope")
        if (
            set(payload) != {"pullRequestId", "number", "branchName", "expectedHeadOid", "draft"}
            or type(payload["number"]) is not int
            or payload["number"] <= 0
            or not isinstance(payload["pullRequestId"], str)
            or not re.fullmatch(r"[A-Za-z0-9_=-]{1,256}", payload["pullRequestId"])
            or type(payload["draft"]) is not bool
        ):
            raise ValueError("PR mode identity is invalid")
        branch_name(payload["branchName"])
        commit_sha(payload["expectedHeadOid"])
    else:
        raise ValueError("Only scoped reads, branch/PR creation and leased commits are permitted")


def http_request(method, path, payload=None):
    command = [
        "curl",
        "--silent",
        "--show-error",
        "--max-time",
        "45",
        "--request",
        method,
        "--header",
        "Accept: application/vnd.github+json",
        "--header",
        "X-GitHub-Api-Version: 2026-03-10",
        "--write-out",
        "\n%{http_code}",
    ]
    if payload is not None:
        command += ["--header", "Content-Type: application/json", "--data-binary", "@-"]
    command += ["https://api.github.com" + path]
    result = subprocess.run(
        command,
        input=json.dumps(payload) if payload is not None else None,
        capture_output=True,
        text=True,
        timeout=50,
        check=True,
    )
    body, status = result.stdout.rsplit("\n", 1)
    return int(status), json.loads(body) if body else {}


def job_logs(path):
    # curl never forwards credentials on redirects; the native egress proxy owns auth.
    # Only this fixed Actions endpoint may return text instead of JSON.
    with tempfile.TemporaryDirectory(prefix="collegium-logs-") as folder:
        target = Path(folder) / "logs"
        result = subprocess.run(
            [
                "curl",
                "--silent",
                "--show-error",
                "--location",
                "--max-redirs",
                "3",
                "--proto",
                "=https",
                "--proto-redir",
                "=https",
                "--max-time",
                "45",
                "--max-filesize",
                "2000000",
                "--output",
                str(target),
                "--write-out",
                "%{http_code}",
                "https://api.github.com" + path,
            ],
            capture_output=True,
            text=True,
            timeout=50,
            check=True,
        )
        status = int(result.stdout)
        if status != 200:
            return status, {"code": "actions_logs_unavailable"}
        raw = target.read_bytes()
        if len(raw) > 2_000_000:
            raise ValueError("Actions logs exceed the diagnostic limit")
        packed = base64.b64encode(zlib.compress(raw, 9)).decode()
        if len(packed) > 50_000:
            raise ValueError("Compressed Actions logs exceed the response limit")
        return 200, {
            "encoding": "zlib-base64",
            "data": packed,
            "sha256": hashlib.sha256(raw).hexdigest(),
        }


def decode_changes(scope, payload):
    changes = {}
    for row in payload.get("fileChanges", {}).get("additions", []):
        path = row["path"]
        if path in changes:
            raise ValueError("Duplicate changed path")
        raw = base64.b64decode(row["contents"], validate=True)
        if len(raw) > 500000 or b"\x00" in raw:
            raise ValueError("Changed file exceeds the text limit")
        changes[path] = raw.decode("utf-8")
    for row in payload.get("fileChanges", {}).get("deletions", []):
        if row["path"] in changes:
            raise ValueError("Duplicate changed path")
        changes[row["path"]] = None
    if not 1 <= len(changes) <= 100:
        raise ValueError("Expected 1–100 changed text files")
    for path in changes:
        if (
            not isinstance(path, str)
            or "\\" in path
            or path.startswith("/")
            or any(p in {"", ".", "..", ".git"} for p in path.split("/"))
            or any(ord(c) < 32 for c in path)
            or not any(
                path == a or a.endswith("/") and path.startswith(a) for a in scope["allowed_paths"]
            )
        ):
            raise ValueError("Changed path is outside the pinned scope")
    if sum(len(v.encode()) for v in changes.values() if v is not None) > 1000000:
        raise ValueError("Candidate exceeds the text limit")
    return changes


class RefPublicationUnresolved(RuntimeError):
    """The object may exist while the provider ref has not confirmed publication."""


class PreEffectRefused(ValueError):
    """A pinned executor proved rejection before any external write boundary."""


def confirm_published_ref(
    repository, branch, parent, head, expected, git_ref, *, authorize=lambda: None
):
    """Confirm one already-leased Git write; never expose a generic ref writer."""
    if not re.fullmatch(r"collegium(?:-integration)?/[a-f0-9-]{36}", branch):
        raise ValueError("Publication confirmation requires an owned pipeline ref")
    if parent is not None:
        commit_sha(parent)
    commit_sha(head)
    prefix = "/repos/" + repository
    read_path = prefix + "/git/ref/heads/" + branch

    def api_ref():
        status, value = http_request("GET", read_path)
        if status != 200 or not isinstance(value, dict):
            raise RefPublicationUnresolved("Provider ref is missing or unreadable")
        ref = value.get("object") or {}
        if value.get("ref") != "refs/heads/" + branch or ref.get("type") != "commit":
            raise RefPublicationUnresolved("Provider ref identity differs")
        try:
            return commit_sha(ref.get("sha"))
        except ValueError as exc:
            raise RefPublicationUnresolved("Provider ref has no exact commit") from exc

    if git_ref() != head:
        raise RefPublicationUnresolved("Git did not confirm the exact leased candidate")
    status, commit = http_request("GET", prefix + "/git/commits/" + head)
    if (
        status != 200
        or not isinstance(commit, dict)
        or commit.get("sha") != head
        or [x.get("sha") for x in commit.get("parents", [])] != expected["parents"]
        or (commit.get("tree") or {}).get("sha") != expected["tree"]
        or (commit.get("message") or "").rstrip("\n") != expected["message"].rstrip("\n")
    ):
        raise RefPublicationUnresolved("API object differs from the sealed candidate")
    current = api_ref()
    if current != head:
        if current != parent:
            raise RefPublicationUnresolved("Provider ref has a third head")
        # Git CAS supplied the initial expected-old condition. This phase only
        # publishes its exact accepted object; force:false preserves newer history.
        if git_ref() != head or api_ref() != parent:
            raise RefPublicationUnresolved("Provider views changed before confirmation")
        authorize()  # Final native authority check, after network reads, immediately before PATCH.
        status, _ = http_request(
            "PATCH", prefix + "/git/refs/heads/" + branch, {"sha": head, "force": False}
        )
        if status != 200:
            raise RefPublicationUnresolved("Provider ref confirmation requires reconciliation")
    if git_ref() != head or api_ref() != head:
        raise RefPublicationUnresolved("Git and API publication views remain unresolved")


def publish_commit(scope, payload, *, before_effect=lambda: None):
    changes = decode_changes(scope, payload)
    branch = branch_name(payload["branch"]["branchName"])
    parent = commit_sha(payload["expectedHeadOid"])
    message = payload.get("message", {})
    if not re.fullmatch(r"Collegium-Action: [0-9a-f]{64}", message.get("body", "")):
        raise ValueError("Commit action marker is absent")
    with tempfile.TemporaryDirectory(prefix="collegium-broker-") as folder:

        def git(*argv):
            result = subprocess.run(
                ["git", *argv],
                cwd=folder,
                capture_output=True,
                text=True,
                timeout=90,
                check=True,
                env={**os.environ, "GIT_TERMINAL_PROMPT": "0"},
            )
            return result.stdout.strip()

        git("clone", "--no-checkout", "https://github.com/" + scope["repository"] + ".git", ".")
        line = git("ls-remote", "--heads", "origin", "refs/heads/" + branch)
        if line.split() != [parent, "refs/heads/" + branch]:
            raise ValueError("Task branch head changed before candidate publication")
        git("checkout", "--detach", parent)
        for path, content in changes.items():
            file = Path(folder) / path
            for ancestor in [file, *file.parents]:
                if ancestor == Path(folder):
                    break
                if ancestor.is_symlink():
                    raise ValueError("Symlink paths are unsupported")
            if file.exists() and (not file.is_file() or file.stat().st_mode & 0o111):
                raise ValueError("Only regular non-executable files are supported")
            if content is None:
                file.unlink()
            else:
                file.parent.mkdir(parents=True, exist_ok=True)
                file.write_text(content)
        git("add", "--all", "--", ".")
        changed = set(git("diff", "--cached", "--name-only").splitlines())
        if changed != set(changes):
            raise ValueError("Staged changes differ from the admitted candidate")
        git(
            "-c",
            "user.name=Collegium Pipeline",
            "-c",
            "user.email=collegium-pipeline@users.noreply.github.com",
            "-c",
            "core.hooksPath=/dev/null",
            "-c",
            "commit.gpgsign=false",
            "commit",
            "-m",
            message.get("headline", "Pipeline candidate"),
            "-m",
            message["body"],
        )
        head = commit_sha(git("rev-parse", "HEAD"))
        if git("rev-list", "--parents", "-n", "1", head).split() != [head, parent]:
            raise ValueError("Candidate is not a direct child of the expected head")
        # This lease is the Git protocol's atomic expected-head precondition.
        # The candidate is proven a direct child, so no history rewrite is permitted.
        expected = {
            "parents": [parent],
            "tree": git("rev-parse", head + "^{tree}"),
            "message": git("show", "-s", "--format=%B", head),
        }
        before_effect()
        try:
            git(
                "push",
                "--force-with-lease=refs/heads/" + branch + ":" + parent,
                "origin",
                head + ":refs/heads/" + branch,
            )
        except subprocess.CalledProcessError:
            # Never repeat a push. Confirm only this exact locally-sealed commit.
            pass

        def observed_git_ref():
            tokens = git("ls-remote", "--heads", "origin", "refs/heads/" + branch).split()
            return tokens[0] if len(tokens) == 2 and tokens[1] == "refs/heads/" + branch else None

        def reauthorize_published():
            try:
                before_effect()
            except Exception as exc:
                # Git has already been attempted. Refusal here is uncertain,
                # never proof that the original external effect did not start.
                raise RefPublicationUnresolved(
                    "Publication authority requires reconciliation"
                ) from exc

        confirm_published_ref(
            scope["repository"],
            branch,
            parent,
            head,
            expected,
            observed_git_ref,
            authorize=reauthorize_published,
        )
        return 200, {"commit": {"oid": head}}


def change_pr_mode(scope, payload, *, before_effect):
    """Fixed GraphQL operation after repository/run/head ownership readback."""
    status, pr = http_request(
        "GET", "/repos/" + scope["repository"] + "/pulls/" + str(payload["number"])
    )
    branch = payload["branchName"]
    if (
        status != 200
        or pr.get("number") != payload["number"]
        or pr.get("node_id") != payload["pullRequestId"]
        or pr.get("state") != "open"
        or pr.get("head", {}).get("ref") != branch
        or pr.get("head", {}).get("sha") != payload["expectedHeadOid"]
        or pr.get("head", {}).get("repo", {}).get("full_name") != scope["repository"]
        or pr.get("base", {}).get("ref") != scope["base_branch"]
        or pr.get("base", {}).get("repo", {}).get("full_name") != scope["repository"]
        or f"<!-- collegium-run:{branch.split('/')[1]} -->" not in pr.get("body", "")
    ):
        raise PreEffectRefused("PR mode target differs from the owned repository/run/head")
    draft = payload["draft"]
    name = "convertPullRequestToDraft" if draft else "markPullRequestReadyForReview"
    input_type = "ConvertPullRequestToDraftInput" if draft else "MarkPullRequestReadyForReviewInput"
    query = f"mutation($input:{input_type}!){{{name}(input:$input){{pullRequest{{id isDraft}}}}}}"
    before_effect()
    status, body = http_request(
        "POST",
        "/graphql",
        {"query": query, "variables": {"input": {"pullRequestId": pr["node_id"]}}},
    )
    result = body.get("data", {}).get(name) or {}
    returned = result.get("pullRequest") or {}
    if (
        status != 200
        or body.get("errors")
        or returned.get("id") != pr["node_id"]
        or returned.get("isDraft") is not draft
    ):
        # A partial GraphQL result may have changed the PR; never retry it here.
        return 500, {"code": "broker_pr_mode_unresolved"}
    return 200, {"pullRequest": {"id": pr["node_id"], "isDraft": draft}}


def execute(scope, request, *, before_effect=lambda: None):
    check_scope(scope, request)
    if request["method"] == "GET" and re.fullmatch(
        re.escape("/repos/" + scope["repository"]) + r"/actions/jobs/\d+/logs", request["path"]
    ):
        return job_logs(request["path"])
    if request["method"] == "GIT_COMMIT":
        return publish_commit(scope, request["payload"], before_effect=before_effect)
    if request["method"] == "PR_MODE":
        return change_pr_mode(scope, request["payload"], before_effect=before_effect)
    if request["method"] != "GET":
        before_effect()
    return http_request(request["method"], request["path"], request.get("payload"))


def main():
    scope = json.loads(Path("broker_scope.json").read_text())
    event = json.loads(Path("/job/event.json").read_text())
    request = None
    try:
        request = decode_request(event["data"])
        status, body = execute(scope, request)
    except PreEffectRefused as exc:
        status, body = (
            400,
            {
                "code": "broker_pre_effect_refused",
                "message": str(exc),
                "effect_not_started": True,
            },
        )
    except ValueError as exc:
        status, body = 400, {"code": "broker_scope_refused", "message": str(exc)}
    except (OSError, subprocess.SubprocessError, KeyError, TypeError, RefPublicationUnresolved):
        # Never print raw subprocess output, credentials, environment or headers.
        status, body = 500, {"code": "broker_operation_unresolved"}
    print(
        MARKER + json.dumps({"request_digest": identity(request), "status": status, "body": body})
    )


if __name__ == "__main__":
    main()
