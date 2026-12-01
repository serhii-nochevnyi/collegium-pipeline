"""Explicit, read-only Git proof for preserving a candidate after disjoint base movement."""

import json
import re
from hashlib import sha1
from urllib.parse import urlencode

from .broker import changes_checked
from .capacity import Capacity
from .config import config_digest
from .credentials import DEV_SERVER
from .domain import PolicyError
from .shutdown import requested

REASON = "Base changed; explicit replan and fresh validation/review required"


def tree(github, head):
    commit = github.read("/git/commits/" + head)
    value = github.read("/git/trees/" + commit["tree"]["sha"] + "?recursive=1")
    if value.get("truncated"):
        raise PolicyError("Base refresh requires complete Git trees")
    return {
        r["path"]: (r["sha"], r["mode"], r["type"]) for r in value["tree"] if r["type"] != "tree"
    }


def ancestry(github, tip, old, candidate):
    todo, seen, found = [tip], set(), False
    while todo:
        head = todo.pop()
        if head == old:
            found = True
            continue
        if head == candidate:
            raise PolicyError("Main already incorporates the candidate; a fresh plan is required")
        if head not in seen:
            if len(seen) >= 64:
                raise PolicyError("Base refresh ancestry exceeds the bounded proof")
            seen.add(head)
            todo.extend(p["sha"] for p in github.read("/git/commits/" + head)["parents"])
    return found


def refresh(driver, root, request, identity):
    journal, config = driver.journal, driver.config
    doc, row = driver._load(root), journal.get(root)
    if (
        set(request) != {"old_base", "head", "new_base"}
        or any(
            not isinstance(v, str) or not re.fullmatch(r"[a-f0-9]{40}", v) for v in request.values()
        )
        or config["server"] != DEV_SERVER
        or row["config_digest"] != config_digest(config)
        or requested(journal, root)
        or not doc
    ):
        raise PolicyError("Base refresh needs an exact paused DEV ticket revision")
    old, head, new = (request[k] for k in ("old_base", "head", "new_base"))
    prior = [e["data"] for e in journal.events(root) if e["kind"] == "manual_base_refresh"]
    if prior and prior[-1]["request"] == request and doc["base"] == new and doc["head"] == head:
        return prior[-1]
    capacity = Capacity(journal, config)
    claim = capacity.get(root)
    if (
        doc["state"] != "blocked"
        or doc.get("reason") != REASON
        or doc["base"] != old
        or doc["head"] != head
        or old == new
        or head == old
        or doc.get("pr")
        or not doc.get("candidate")
        or claim
        and claim["epic"]
    ):
        raise PolicyError("Only a base-blocked pre-PR candidate can be refreshed")
    # No launch is superseded unless its write-ahead record proves it never ran.
    unstarted = []
    for r in journal.connection.execute(
        "SELECT id FROM runs WHERE source_id LIKE ? "
        "AND (pending_intent IS NOT NULL OR state='reconciling')",
        (root + ":%",),
    ).fetchall():
        child = journal.get(r["id"])
        operation = {
            "kind": "session_create",
            "run_id": child["id"],
            "intent": child["pending_intent"],
        }
        if (
            journal.events(child["id"])[0]["data"].get("purpose") != "delivery_worker"
            or not journal.effect_not_started(operation)
            or any(
                e["kind"] in {"session_created", "launched"} for e in journal.events(child["id"])
            )
        ):
            raise PolicyError("Settle all worker launches before refreshing the base")
        unstarted.append(child["id"])
    if capacity.unresolved(root) and not unstarted:
        raise PolicyError("Settle all external actions before refreshing the base")
    # Even with known unstarted workers, unresolved broker effects remain forbidden.
    from .broker import broker_unstarted

    events = journal.events(root)
    done = {e["data"]["key"] for e in events if e["kind"] == "broker_done"}
    if "pr" in done:
        raise PolicyError("A published PR requires its own revision recovery")
    if any(
        e["kind"] == "broker_intent"
        and e["data"]["key"] not in done
        and not broker_unstarted(journal, root, e["data"]["key"], e["data"]["identity"])
        for e in events
    ):
        raise PolicyError("Settle all broker actions before refreshing the base")
    github = driver.github
    github.scope()
    if github.ref(config["base_branch"]) != new or github.ref(doc["branch"]) != head:
        raise PolicyError("Git refs moved before the base refresh")
    if [p["sha"] for p in github.read("/git/commits/" + head)["parents"]] != [old]:
        raise PolicyError("Base refresh is limited to one candidate commit from the old base")
    if not ancestry(github, new, old, head):
        raise PolicyError("Base refresh requires proven fast-forward ancestry")
    prs = github.read(
        "/pulls?"
        + urlencode(
            {
                "state": "all",
                "head": config["repository"].split("/")[0] + ":" + doc["branch"],
                "per_page": 100,
            }
        )
    )
    if not isinstance(prs, list) or prs:
        raise PolicyError("An existing PR must be reconciled before refreshing the base")
    before, base_tree, candidate = tree(github, old), tree(github, new), tree(github, head)
    delta = {p for p in before.keys() | candidate.keys() if before.get(p) != candidate.get(p)}
    changes = changes_checked(doc["candidate"]["payload"]["changes"], config["allowed_paths"])
    if delta != set(changes):
        raise PolicyError("Published candidate differs from its admitted changes")
    for p, text in changes.items():
        expected = None
        if text is not None:
            raw = text.encode()
            blob = sha1(b"blob " + str(len(raw)).encode() + b"\x00" + raw, usedforsecurity=False)
            expected = (blob.hexdigest(), "100644", "blob")
        if candidate.get(p) != expected:
            raise PolicyError("Candidate bytes or file modes differ")
    moved = {p for p in before.keys() | base_tree.keys() if before.get(p) != base_tree.get(p)}
    if any(a == b or a.startswith(b + "/") or b.startswith(a + "/") for a in delta for b in moved):
        raise PolicyError(
            "Base and candidate paths overlap; a fresh implementation plan is required"
        )
    # Recheck both refs immediately before the journal-only transition. Normal
    # delivery checks the base again before dispatch and PR creation.
    if github.ref(config["base_branch"]) != new or github.ref(doc["branch"]) != head:
        raise PolicyError("Git refs moved during the base refresh")
    receipt = {
        "request": request,
        "native_run": identity["run_id"],
        "previous_artifact": driver.artifacts.put(doc),
        "candidate_paths": sorted(delta),
        "base_paths": sorted(moved),
        "superseded_unstarted_jobs": unstarted,
        "comparison": "base...head",
    }
    doc.update(
        branch_base=doc.get("branch_base", old),
        base=new,
        state="validating",
        cycle=doc["cycle"] + 1,
        plan_attempt=0,
        validation=None,
        review=None,
        reason=None,
        ci_started_at=None,
        feedback={"manual_base_refresh": receipt},
        base_refresh=receipt,
    )
    with journal.transaction():
        for child in unstarted:
            journal.connection.execute(
                "UPDATE runs SET state='failed',pending_intent=NULL,version=version+1 WHERE id=?",
                (child,),
            )
            journal._event(child, "base_refresh_superseded_unstarted", {"root": root})
        journal._event(root, "manual_base_refresh", receipt)
        journal._event(
            root,
            "manual_delivery_deadline",
            {
                "deadline": driver.clock() + config.get("max_delivery_seconds", 3600),
                "native_run": identity["run_id"],
                "reason": "Explicit disjoint base refresh",
            },
        )
        journal.connection.execute(
            "UPDATE deliveries SET document=? WHERE run_id=?",
            (json.dumps(doc, sort_keys=True), root),
        )
    return receipt
