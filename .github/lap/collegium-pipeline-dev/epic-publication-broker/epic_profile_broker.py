"""Final epic publication: bounded PR workflow reads, branch/PR creation; no commits."""

import re
from urllib.parse import parse_qs, urlsplit

import native_github_broker as native

ordinary = native.check_scope


def checked(scope, request):
    method, path = request["method"], request["path"]
    parsed = urlsplit(path)
    if method == "GET" and parsed.path == "/repos/" + scope["repository"] + "/actions/runs":
        query = parse_qs(parsed.query, keep_blank_values=True)
        if (
            parsed.scheme
            or parsed.netloc
            or parsed.fragment
            or set(query) - {"event", "head_sha", "per_page", "page"}
            or query.get("event") != ["pull_request"]
            or len(query.get("head_sha", [])) != 1
            or not re.fullmatch(r"[a-f0-9]{40}", query["head_sha"][0])
            or any(
                len(query[k]) != 1 or not query[k][0].isdigit() or not 1 <= int(query[k][0]) <= 100
                for k in ("page", "per_page")
                if k in query
            )
        ):
            raise ValueError("Final workflow read needs a bounded PR/head query")
        return
    ordinary(scope, request)
    if method not in {"GET", "POST"}:
        raise ValueError("Final publication broker never commits or merges")


if __name__ == "__main__":
    native.check_scope = checked
    native.main()
