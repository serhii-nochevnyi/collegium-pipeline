"""Source-only exact target merge backend; no CLI, helper grant or controller route.

The future installed adapter must supply an authenticated owner/settled-writer
check. This module cannot select that authority or discover an alternative pin.
"""

import json
import subprocess

import epic_integration_broker as integration

from collegium_pipeline import epic_integration_contract as contract
from collegium_pipeline import target_revision as target

MARKER = "Collegium-Epic-Target: "


class TargetOutcomeUnknown(RuntimeError):
    """Retain the original intent and observe it before any further mutation."""


def candidate_commit(git, core, policy, key, tree):
    receipt = target.receipt(core, policy, key, tree=tree)
    head = contract.sha(
        git(
            "commit-tree",
            tree,
            "-p",
            core["expected_head"],
            "-p",
            core["target_head"],
            input="Refresh accepted epic final target\n\n"
            + MARKER
            + json.dumps(receipt, sort_keys=True)
            + "\n",
        ).stdout.strip()
    )
    if head != target.commit_identity(core, policy, key, tree=tree):
        raise ValueError("Git target object differs from its fixed canonical identity")
    return head, receipt


def children_checked(git, core, policy, children, key):
    if (
        not isinstance(children, list)
        or len(children) != len(policy["children"])
        or contract.identity(children) != core["child_receipts_digest"]
        or any(not isinstance(c, dict) or set(c) != {"key", "commit", "head"} for c in children)
        or [c["key"] for c in children] != sorted(policy["children"])
    ):
        raise ValueError("Target revision needs the complete bound child history")
    if core["expected_head"] not in {child["commit"] for child in children}:
        raise ValueError("First target revision must begin at an accepted child merge")
    for child in children:
        commit, head = contract.sha(child["commit"]), contract.sha(child["head"])
        lines = [
            line[len(integration.MARKER) :]
            for line in git("show", "-s", "--format=%B", commit).stdout.splitlines()
            if line.startswith(integration.MARKER)
        ]
        if len(lines) != 1:
            raise ValueError("Accepted child lacks its original signed merge")
        proof = json.loads(lines[0])
        body = proof.get("body", {})
        parents = git("show", "-s", "--format=%P", commit).stdout.split()
        if (
            proof != contract.signed(body, key)
            or len(parents) != 2
            or parents[1] != head
            or body
            != {
                "action_id": body.get("action_id"),
                "epic_id": policy["root_id"],
                "graph_digest": policy["graph_digest"],
                "config_digest": policy["config_digest"],
                "ref": policy["integration_branch"],
                "child_key": child["key"],
                "child_id": policy["children"][child["key"]],
                "parents": parents,
                "tree": git("show", "-s", "--format=%T", commit).stdout.strip(),
            }
        ):
            raise ValueError("Accepted child merge signature or exact Git evidence differs")
        contract.sha(body["action_id"], 64)
        for ancestor, descendant in (
            (policy["admission_target"], commit),
            (commit, core["expected_head"]),
            (head, core["expected_head"]),
        ):
            if git("merge-base", "--is-ancestor", ancestor, descendant, check=False).returncode:
                raise ValueError("Target revision would lose accepted child ancestry")


def apply(proof, policy, key, read, *, children, authorize, now, remote=None, authorize_final=None):
    """Merge only the accepted target into the exact owned root ref with Git CAS.

    `authorize` must authenticate the stored native person operation and original
    hold, and prove no previous writer/effect remains active or uncertain. A
    signature alone is not that proof. Observation never invokes a Git write.
    """
    target.verified(proof, policy, key)
    body, core = proof["body"], proof["body"]["core"]
    authorize(body, policy)
    prefix = "/repos/" + policy["repository"]

    def api_head(branch):
        value = read(prefix + "/git/ref/heads/" + branch)
        if (
            not isinstance(value, dict)
            or value.get("ref") != "refs/heads/" + branch
            or value.get("object", {}).get("type") != "commit"
        ):
            return None
        return contract.sha(value["object"]["sha"])

    repository = read(prefix)
    if not isinstance(repository, dict) or repository.get("id") != policy["repository_id"]:
        raise ValueError("Target revision repository identity changed")
    # Git object identity belongs to the durable intent, not the current short
    # authorization/observation envelope that can be renewed after expiry.
    git_body = {**body, "issued_at": core["intent_timestamp"]}
    with integration.repository(policy, git_body, remote) as git:
        branch, final = policy["integration_branch"], policy["final_branch"]
        ref = "refs/heads/" + branch

        def git_head(name):
            result = git("ls-remote", "--heads", "origin", "refs/heads/" + name).stdout.split()
            return result[0] if len(result) == 2 and result[1] == "refs/heads/" + name else None

        current = git_head(branch)
        if not current or api_head(branch) != current:
            raise TargetOutcomeUnknown("Target revision integration ref views differ")
        children_checked(git, core, policy, children, key)
        # Exact signed readback is valid even if the default target moved after
        # this effect. That newer precondition must not erase the released receipt.
        if current != core["expected_head"]:
            lines = [
                line[len(MARKER) :]
                for line in git("show", "-s", "--format=%B", current).stdout.splitlines()
                if line.startswith(MARKER)
            ]
            tree = git("show", "-s", "--format=%T", current).stdout.strip()
            if (
                len(lines) == 1
                and json.loads(lines[0]) == target.receipt(core, policy, key, tree=tree)
                and git("show", "-s", "--format=%P", current).stdout.split()
                == [core["expected_head"], core["target_head"]]
            ):
                canonical, _ = candidate_commit(git, core, policy, key, tree)
                if current != canonical:
                    raise TargetOutcomeUnknown("Target receipt was copied to another Git object")
                observed = api_head(final)
                return {
                    "sha": current,
                    "ref": branch,
                    "receipt": json.loads(lines[0]),
                    "already_observed": True,
                    "observed_target": observed,
                    "target_current": observed == core["target_head"] == git_head(final),
                }
            raise TargetOutcomeUnknown("Target revision needs original effect reconciliation")
        if body["purpose"] == "observe":
            return None  # Absence never authorizes a retry or declares no prior effect.
        if api_head(final) != core["target_head"] or git_head(final) != core["target_head"]:
            raise ValueError("Proposed target is no longer current")
        for descendant in (current, core["target_head"]):
            if git(
                "merge-base", "--is-ancestor", policy["admission_target"], descendant, check=False
            ).returncode:
                raise ValueError("Target revision left the original target ancestry")
        tree = contract.sha(
            git("merge-tree", "--write-tree", current, core["target_head"]).stdout.splitlines()[0]
        )
        args = ("diff-tree", "--raw", "--no-commit-id", "--no-abbrev", "--no-renames", "-r", "-z")
        old_delta = git(*args, policy["admission_target"], current).stdout
        new_delta = git(*args, core["target_head"], tree).stdout
        if not old_delta or new_delta != old_delta:
            raise ValueError("Target merge would change accepted modeled content")
        tokens = old_delta.rstrip("\0").split("\0")
        if len(tokens) % 2:
            raise ValueError("Incomplete target merge tree evidence")
        contract.paths_checked(tokens[1::2], policy["allowed_paths"])
        head, receipt = candidate_commit(git, core, policy, key, tree)
        if (
            git_head(final) != core["target_head"]
            or api_head(final) != core["target_head"]
            or git_head(branch) != current
            or api_head(branch) != current
        ):
            raise ValueError("Target revision authority or refs changed before CAS")
        (authorize_final or authorize)(body, policy)
        # Provider/owner checks above can be slow. Expiry is a final pre-effect
        # fence, never a condition evaluated before those network reads.
        if not body["issued_at"] - 30 <= now() <= body["expires_at"]:
            raise ValueError("Target revision authority expired before CAS")
        # The ordered first parent is the exact current ref. This CAS can only
        # append that proven descendant; neither default target nor child refs
        # are ever written, deleted, reset or selected from a request payload.
        try:
            git("push", "--force-with-lease=" + ref + ":" + current, "origin", head + ":" + ref)
        except (subprocess.SubprocessError, OSError) as exc:
            raise TargetOutcomeUnknown("Target revision push requires observation") from exc
        try:
            if git_head(branch) != head or api_head(branch) != head:
                raise TargetOutcomeUnknown("Target revision push requires aligned readback")
            observed = api_head(final)
            target_current = observed == core["target_head"] == git_head(final)
        except Exception as exc:
            raise TargetOutcomeUnknown(
                "Target revision post-push evidence requires observation"
            ) from exc
        return {
            "sha": head,
            "ref": branch,
            "receipt": receipt,
            "already_observed": False,
            "observed_target": observed,
            "target_current": target_current,
        }
