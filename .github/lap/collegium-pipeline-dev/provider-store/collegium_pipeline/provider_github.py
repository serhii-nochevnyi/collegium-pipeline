"""GET-only native GitHub egress with bounded responses and preserved retry hints.

No gh, PAT, environment token or local credential fallback. The executor's single
read repository grant supplies GitHub App authentication at native egress.
"""

import json
import re
import subprocess
import tempfile
import time
from pathlib import Path
from urllib.parse import parse_qsl, urlsplit

from .domain import PolicyError
from .provider_events import RefetchDeferred, policy_checked
from .provider_store_owner import owner_checked
from .transport import RemoteError

MAX_BODY = 1_000_000


class Github:
    def __init__(self, policy, identity, platform, key, *, clock=time.time):
        self.policy, self.identity = policy_checked(policy), identity
        self.platform, self.key, self.clock = platform, key, clock
        self.repository, self.repository_id = policy["repository"], policy["repository_id"]
        self.reader = None
        self.config = {
            "server": policy["server"],
            "project_id": policy["project_id"],
            "github_connection_id": policy["connection_id"],
            "broker_reads": "native_script",
        }

    def scope(self):
        owner_checked(self.policy, self.identity, self.platform, self.key)
        row, _ = self.platform.request("GET", "/api/automations/" + self.policy["owner"])
        expected = [
            {
                "type": "github_repository",
                "url": "https://github.com/" + self.repository,
                "connection": self.policy["connection_id"],
                "access": "read",
            }
        ]
        if row.get("target", {}).get("repositories") != expected:
            raise PolicyError("Provider reader requires exactly its single read repository grant")
        connections, _ = self.platform.request(
            "GET", "/api/projects/" + self.policy["project_id"] + "/github-connections"
        )
        matches = [
            c
            for c in connections.get("connections", [])
            if c.get("id") == self.policy["connection_id"]
        ]
        if len(matches) != 1 or matches[0].get("kind") != "github_app":
            raise PolicyError("Provider reader requires its actual project-visible GitHub App")

    def read(self, path=""):
        if not isinstance(path, str):
            raise PolicyError("Provider reader requires a relative evidence path")
        split = urlsplit(path)
        if (
            split.scheme
            or split.netloc
            or split.fragment
            or not re.fullmatch(
                r"(?:|/pulls/[1-9][0-9]*(?:/reviews)?|/commits/[0-9a-f]{40}/(?:check-runs|statuses)"
                r"|/actions/runs/[1-9][0-9]*|/check-suites/[1-9][0-9]*)",
                split.path,
            )
        ):
            raise PolicyError("Provider reader accepts only scoped evidence GET routes")
        query = parse_qsl(split.query, keep_blank_values=True)
        if len(query) != len(dict(query)) or any(
            key not in {"page", "per_page", "filter"}
            or key == "page"
            and value not in {"1", "2"}
            or key == "per_page"
            and value != "100"
            or key == "filter"
            and value != "all"
            for key, value in query
        ):
            raise PolicyError("Provider reader query leaves the bounded evidence contract")
        url = "https://api.github.com/repos/" + self.repository + path
        with tempfile.TemporaryDirectory(prefix="provider-read-") as folder:
            headers, body = Path(folder) / "headers", Path(folder) / "body"
            try:
                result = subprocess.run(
                    [
                        "curl",
                        "--disable",
                        "--silent",
                        "--show-error",
                        "--max-time",
                        "45",
                        "--max-filesize",
                        str(MAX_BODY),
                        "--request",
                        "GET",
                        "--header",
                        "Accept: application/vnd.github+json",
                        "--header",
                        "X-GitHub-Api-Version: 2026-03-10",
                        "--dump-header",
                        str(headers),
                        "--output",
                        str(body),
                        "--write-out",
                        "%{http_code}",
                        url,
                    ],
                    capture_output=True,
                    text=True,
                    timeout=50,
                    check=False,
                )
            except (OSError, subprocess.SubprocessError) as exc:
                raise RemoteError("Provider GET transport interrupted") from exc
            if result.returncode == 63 or body.exists() and body.stat().st_size > MAX_BODY:
                raise PolicyError("Provider GET response exceeds its bounded evidence window")
            if result.returncode:
                raise RemoteError("Provider GET did not finish")
            try:
                status = int(result.stdout)
                data = json.loads(body.read_text())
            except (ValueError, OSError) as exc:
                raise RemoteError("Provider GET omitted a complete JSON response") from exc
            retry = {}
            for line in headers.read_text().splitlines():
                if line.startswith("HTTP/"):
                    retry = {}
                elif ":" in line:
                    name, value = line.split(":", 1)
                    if name.lower() in {
                        "retry-after",
                        "x-ratelimit-remaining",
                        "x-ratelimit-reset",
                    }:
                        retry[name.lower()] = value.strip()
        if 200 <= status < 300:
            return data
        message = data.get("message", "") if isinstance(data, dict) else ""
        rate_limited = (
            status == 429
            or status == 403
            and (
                "retry-after" in retry
                or retry.get("x-ratelimit-remaining") == "0"
                or isinstance(message, str)
                and "rate limit" in message.lower()
            )
        )
        if rate_limited or status >= 500 and "retry-after" in retry:
            try:
                if "retry-after" in retry:
                    delay = int(retry["retry-after"])
                elif retry.get("x-ratelimit-remaining") == "0":
                    delay = max(0, int(retry["x-ratelimit-reset"]) - self.clock())
                else:
                    delay = 60
            except (ValueError, KeyError) as exc:
                raise PolicyError("Provider retry headers require inspection") from exc
            raise RefetchDeferred(delay)
        if status >= 500:
            raise RemoteError("Provider GET temporarily unavailable", status=status)
        raise PolicyError("Provider GET permission or identity requires inspection")
