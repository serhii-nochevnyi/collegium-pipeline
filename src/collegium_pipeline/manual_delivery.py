import json
import time

from .domain import PolicyError

TERMINAL = {"ready_for_acceptance", "blocked", "failed", "cancelled", "drained"}


def drive(
    driver, journal, root, *, control=None, pause=time.sleep, clock=time.monotonic, profiles=None
):
    # The platform limit leaves additional time for checkpoint/cleanup. Delivery
    # itself enforces the admitted deadline, budgets and worker ownership.
    until = clock() + driver.config.get("max_delivery_seconds", 3600) + 120
    previous = None
    from .automatic_service import install

    after_step = install(driver, journal, root, control)
    from .shutdown import poll

    resource_result = None

    def accounted():
        nonlocal resource_result
        from .ticket_cloud import flush_resources

        if resource_result is None:
            resource_result = flush_resources(driver.workers, journal, root)
        result = resource_result
        if result.get("configured") is False:
            return True
        if result["state"] == "denied":
            raise PolicyError("Final resource settlement denied; inspect the original request")
        return result["state"] == "ready"

    def publish_final():
        from .shutdown import requested, snapshot

        # Publish accounting status and retain any newly returned command.
        poll(control, journal, root)
        stop, applied = requested(journal, root), snapshot(journal, root)
        return not stop or bool(
            applied
            and applied["mode"] == stop["mode"]
            and applied["state"] in {"cancelled", "drained"}
        )

    while True:
        from .ticket_cloud import paused, status

        resource_result = None
        current = status(journal, root, driver.config)
        if previous is None and (current.get("ci") or {}).get("external_actions"):
            driver.retry_external_checks(root)
            current = status(journal, root, driver.config)
        from .shutdown import requested
        from .shutdown import run as shutdown

        local = requested(journal, root)
        # Preserve the no-op legacy replay path. Aggregate-backed tickets still
        # reconcile their accounting, without rerunning delivery stages.
        if (
            previous is None
            and not control
            and current["state"] in TERMINAL
            and (
                not callable(getattr(driver.workers, "flush_resources", None))
                or getattr(driver.workers, "resource_accounting_enabled", None) is False
            )
        ):
            return current
        if clock() >= until:
            driver.workers.stop_root(root)
            journal.checkpoint({"kind": "tick", "run_id": root})
            raise PolicyError("Manual delivery deadline exceeded; inspect the original run")
        if control:
            journal.checkpoint({"kind": "tick", "run_id": root})
        mode = poll(control, journal, root)
        if mode or local:
            shutdown(
                journal,
                driver.config,
                driver.workers.http,
                driver.artifacts.directory,
                root,
                "cancel" if mode == "cancel" or local and local["mode"] == "cancel" else "drain",
                profiles=profiles,
            )
            current = status(journal, root, driver.config)
            resources_ready = accounted()
            if current["state"] in TERMINAL and resources_ready:
                if publish_final():
                    return status(journal, root, driver.config)
            else:
                poll(control, journal, root)
            pause(5)
            continue
        if current["state"] in TERMINAL or paused(journal, root):
            if (current["state"] not in TERMINAL or accounted()) and publish_final():
                return status(journal, root, driver.config)
            pause(5)
            continue
        driver.step(root)
        after_step()
        journal.checkpoint({"kind": "tick", "run_id": root})
        current = status(journal, root, driver.config)
        progress = {k: current.get(k) for k in ("run_id", "state", "head", "cycle", "pr")}
        if progress != previous:
            print("COLLEGIUM_DELIVERY_PROGRESS=" + json.dumps(progress), flush=True)
            previous = progress
        if not control and (current["state"] in TERMINAL or current["paused"]):
            if current["state"] not in TERMINAL or accounted():
                return status(journal, root, driver.config)
        # Re-enter the mailbox before another step, including final acceptance.
        pause(5 if control else 10)
