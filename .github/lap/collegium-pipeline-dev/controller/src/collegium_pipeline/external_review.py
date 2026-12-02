"""Owner-selected external review findings enter the existing native repair loop."""

from .broker import changes_checked
from .config import config_digest
from .domain import PolicyError, digest
from .recovery import canonical
from .shutdown import requested


def accept(driver, root, *, head, check, report, accepted_ids):
    journal, config = driver.journal, driver.config
    if (
        check not in config.get("external_action_checks", [])
        or not isinstance(report, dict)
        or len(canonical(report)) > 131072
        or not isinstance(accepted_ids, list)
        or not accepted_ids
        or any(not isinstance(x, str) or not x for x in accepted_ids)
        or len(set(accepted_ids)) != len(accepted_ids)
        or config.get("repair_pr_mode") != "keep_ready"
        or requested(journal, root)
        or journal.get(root)["config_digest"] != config_digest(config)
    ):
        raise PolicyError("External review requires the pinned owner-selected repair scope")
    sources, findings = report.get("sources", {}), report.get("findings")
    if (
        not isinstance(sources, dict)
        or sources.get("degraded") != []
        or type(sources.get("expected")) is not int
        or sources["expected"] < 1
        or sources.get("reported") != sources["expected"]
        or not isinstance(findings, list)
        or not 1 <= len(findings) <= 50
    ):
        raise PolicyError("Incomplete external review cannot authorize repairs")
    by_id = {}
    for finding in findings:
        if (
            not isinstance(finding, dict)
            or not isinstance(finding.get("id"), str)
            or finding["id"] in by_id
        ):
            raise PolicyError("External findings need distinct identities")
        by_id[finding["id"]] = finding
    if set(accepted_ids) - set(by_id):
        raise PolicyError("Selected external finding is absent from the report")
    selected = [by_id[key] for key in sorted(accepted_ids)]
    for finding in selected:
        path = finding.get("file")
        if not isinstance(path, str) or any(
            not isinstance(finding.get(key), str) or not 1 <= len(finding[key]) <= 16000
            for key in ("title", "body", "fix")
        ):
            raise PolicyError("Selected external finding has no bounded repair description")
        changes_checked({path: "review target"}, config["allowed_paths"])
    identity = {
        "check": check,
        "head": head,
        "report_digest": digest(report),
        "accepted_ids": sorted(accepted_ids),
    }
    for event in journal.events(root):
        if (
            event["kind"] == "external_review_accepted"
            and event["data"]["report_digest"] == identity["report_digest"]
        ):
            if event["data"] != identity:
                raise PolicyError("Accepted external review selection changed")
            return False
    doc = driver._load(root)
    if (
        not doc
        or doc["head"] != head
        or not doc.get("pr")
        or doc["state"] != "blocked"
        or not (doc.get("reason") or "").startswith("External CI action required: ")
        or check not in (doc.get("feedback") or {}).get("external_actions", [])
        or journal.get(root)["pending_intent"]
        or any(
            not doc.get(stage)
            or doc[stage]["verdict"] != "pass"
            or doc[stage]["revision"]["head"] != head
            for stage in ("validation", "review")
        )
    ):
        raise PolicyError("External review does not match the blocked reviewed PR head")
    pr, _, _ = driver.github.pr_evidence(doc["pr"]["number"])
    if pr["head"]["sha"] != head or pr["base"]["sha"] != doc["base"] or pr["state"] != "open":
        raise PolicyError("External PR revision changed before review handoff")
    feedback = {
        "kind": "external_review",
        **identity,
        "findings": selected,
        "instructions": "Apply only these owner-selected findings within allowed_paths. "
        "Preserve the original ticket acceptance and repository contracts. "
        "The revised candidate still needs validation, independent review and real CI. "
        "Do not invoke pdf-review or publish its result yourself.",
    }
    with journal.transaction():
        driver._repair(root, doc, feedback, digest(identity))
        if doc["state"] != "fixing":
            raise PolicyError("External review repair budget is unavailable")
        doc["reason"] = None
        journal._event(root, "external_review_accepted", identity)
        journal._event(
            root,
            "manual_delivery_deadline",
            {
                "deadline": driver.clock() + config.get("max_delivery_seconds", 3600),
                "reason": "owner-selected external review repair",
                "report_digest": identity["report_digest"],
            },
        )
        driver._save(root, doc)
    return True
