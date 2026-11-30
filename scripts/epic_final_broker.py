"""Service final-PR adapter: two fixed refs and one reviewable PR; no commits/merge."""

import json
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import native_github_broker as native

ordinary = native.check_scope


def checked(scope, request):
    p = json.loads(Path("final_scope.json").read_text())
    prefix = "/repos/" + scope["repository"]
    method, path, payload = request["method"], request["path"], request.get("payload")
    if scope != {k: p[k] for k in ("repository", "base_branch", "allowed_paths")}:
        raise ValueError("Final PR broker scope changed")
    if method == "GET" and urlsplit(path).path == prefix + "/actions/runs":
        q = parse_qs(urlsplit(path).query)
        if (
            set(q) - {"event", "head_sha", "per_page", "page"}
            or q.get("event") != ["pull_request"]
            or q.get("head_sha") != [p["head"]]
        ):
            raise ValueError("Workflow query leaves the final head")
        return
    ordinary(scope, request)
    if method == "GET":
        return
    if method == "POST" and path == prefix + "/git/refs":
        expected = {
            "refs/heads/" + p["base_branch"]: p["target_head"],
            "refs/heads/collegium/" + p["epic_id"]: p["head"],
        }
        if set(payload) != {"ref", "sha"} or expected.get(payload["ref"]) != payload["sha"]:
            raise ValueError("Only fixed final/acceptance refs may be created")
    elif method == "POST" and path == prefix + "/pulls":
        if (
            payload["head"] != "collegium/" + p["epic_id"]
            or payload["base"] != p["base_branch"]
            or payload["draft"] is not False
        ):
            raise ValueError("Final PR head/base changed")
        for branch, sha in [
            (p["source_branch"], p["head"]),
            (p["base_branch"], p["target_head"]),
            (payload["head"], p["head"]),
        ]:
            status, value = native.http_request("GET", prefix + "/git/ref/heads/" + branch)
            if status != 200 or value.get("object", {}).get("sha") != sha:
                raise ValueError("Final publication ref drifted")
    else:
        raise ValueError("Final PR adapter never commits or merges")


if __name__ == "__main__":
    native.check_scope = checked
    native.main()
