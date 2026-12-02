"""Bounded GitHub GET evidence for hints; never a CI/review acceptance verdict."""

import time

from . import epic_integration_contract as contract
from .domain import PolicyError, digest
from .provider_events import policy_checked
from .transport import RemoteError


class Reader:
    def __init__(self, policy, github, *, clock=time.time):
        self.policy, self.github, self.clock = policy_checked(policy), github, clock
        config = github.config
        if (
            github.repository != policy["repository"]
            or github.repository_id != policy["repository_id"]
            or config["github_connection_id"] != policy["connection_id"]
            or config["project_id"] != policy["project_id"]
            or config["server"] != policy["server"]
            or config.get("broker_reads") != "native_script"
            or github.reader is not None
        ):
            raise PolicyError("Provider reads require the exact DEV native App repository")

    def pages(self, path, key=None):
        rows = []
        for page in (1, 2):
            body = self.github.read(
                path + ("&" if "?" in path else "?") + f"per_page=100&page={page}"
            )
            part = body.get(key) if key and isinstance(body, dict) else body
            if (
                not isinstance(part, list)
                or len(part) > 100
                or any(not isinstance(item, dict) for item in part)
            ):
                raise PolicyError("Provider read returned an invalid bounded evidence page")
            rows.extend(part)
            if len(part) < 100:
                return rows
        raise PolicyError("Provider evidence exceeds this bounded refetch window")

    def __call__(self, hint):
        expected = {
            "provider": "github",
            "repository": self.policy["repository"],
            "repository_id": self.policy["repository_id"],
            "connection_id": self.policy["connection_id"],
        }
        if (
            not isinstance(hint, dict)
            or set(hint) != {*expected, "references"}
            or any(hint.get(k) != v for k, v in expected.items())
        ):
            raise PolicyError("Provider refetch scope differs from its admitted hint")
        references = hint["references"]
        if (
            not isinstance(references, dict)
            or not references
            or not set(references) <= {"pull_request", "workflow_run", "check_suite", "head_sha"}
        ):
            raise PolicyError("Provider refetch requires only normalized references")
        for name, value in references.items():
            if name == "head_sha":
                contract.sha(value)
            elif type(value) is not int or value <= 0:
                raise PolicyError("Provider refetch identifiers must be positive integers")
        self.github.scope()
        repository = self.github.read()
        if (
            repository.get("id") != self.policy["repository_id"]
            or repository.get("full_name") != self.policy["repository"]
        ):
            raise PolicyError("Provider repository identity changed before refetch")
        number = references.get("pull_request")
        pr = self.github.read(f"/pulls/{number}") if number else None
        if pr is not None:
            identity = self.pr_identity(pr, number)
            head = identity["head"]
        elif "workflow_run" in references:
            run = self.github.read("/actions/runs/" + str(references["workflow_run"]))
            if run.get("id") != references["workflow_run"]:
                raise PolicyError("Provider run identity changed")
            head = run.get("head_sha")
        elif "check_suite" in references:
            suite = self.github.read("/check-suites/" + str(references["check_suite"]))
            if suite.get("id") != references["check_suite"]:
                raise PolicyError("Provider suite identity changed")
            head = suite.get("head_sha")
        else:
            head = references.get("head_sha")
        contract.sha(head)
        checks = self.pages(f"/commits/{head}/check-runs?filter=all", "check_runs")
        statuses = self.pages(f"/commits/{head}/statuses")
        if any(c.get("head_sha") != head for c in checks):
            raise PolicyError("Provider checks belong to a different commit")
        reviews = self.pages(f"/pulls/{number}/reviews") if number else []
        if number and self.pr_identity(self.github.read(f"/pulls/{number}"), number) != identity:
            raise RemoteError("PR changed during provider refetch; reread current evidence")
        evidence = {
            "checks": [
                {k: c.get(k) for k in ("id", "head_sha", "name", "status", "conclusion")}
                for c in checks
            ],
            "statuses": [{k: s.get(k) for k in ("id", "context", "state")} for s in statuses],
            "reviews": [{k: r.get(k) for k in ("id", "commit_id", "state")} for r in reviews],
        }
        return {
            "schema_version": "provider-refetch/v1",
            "repository_id": self.policy["repository_id"],
            "pull_request": number,
            "head": head,
            "observed_at": self.clock(),
            "evidence_digest": digest(evidence),
            "counts": {k: len(v) for k, v in evidence.items()},
            "delivery_authority": False,
        }

    def pr_identity(self, pr, number):
        if (
            not isinstance(pr, dict)
            or pr.get("number") != number
            or any(
                (pr.get(side) or {}).get("repo", {}).get("id") != self.policy["repository_id"]
                for side in ("head", "base")
            )
        ):
            raise PolicyError("Provider PR belongs to another repository")
        head, base = pr["head"].get("sha"), pr["base"].get("sha")
        contract.sha(head)
        contract.sha(base)
        return {
            "number": number,
            "node_id": pr.get("node_id"),
            "head": head,
            "base": base,
            "state": pr.get("state"),
            "draft": pr.get("draft"),
        }
