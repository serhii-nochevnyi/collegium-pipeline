"""Bounded delivery inside one person-started installed automation run."""

import json
import time

from .domain import PolicyError

TERMINAL = {"ready_for_acceptance", "blocked", "failed", "cancelled", "drained"}


def drive(driver, journal, root, *, control=None, pause=time.sleep, clock=time.monotonic):
    # The platform limit leaves additional time for checkpoint/cleanup. Delivery
    # itself enforces the admitted deadline, budgets and worker ownership.
    until = clock() + driver.config.get("max_delivery_seconds", 3600) + 120
    previous = None
    from .automatic_service import install

    after_step = install(driver, journal, root, control)
    while True:
        from .ticket_cloud import paused, status

        current = status(journal, root, driver.config)
        if previous is None and (current.get("ci") or {}).get("external_actions"):
            driver.retry_external_checks(root)
            current = status(journal, root, driver.config)
        from .shutdown import requested
        from .shutdown import run as shutdown

        local = requested(journal, root)
        # Existing terminal admissions are never re-registered by a later start.
        if previous is None and current["state"] in TERMINAL:
            return current
        if clock() >= until:
            driver.workers.stop_root(root)
            journal.checkpoint({"kind": "tick", "run_id": root})
            raise PolicyError("Manual delivery deadline exceeded; inspect the original run")
        if control:
            journal.checkpoint({"kind": "tick", "run_id": root})
        mode = control.exchange(journal, root) if control else None
        if mode or local:
            shutdown(
                journal,
                driver.config,
                driver.workers.http,
                driver.artifacts.directory,
                root,
                "cancel" if mode == "cancel" or local and local["mode"] == "cancel" else "drain",
            )
            current = status(journal, root, driver.config)
            if control:
                control.exchange(journal, root)
            if current["state"] in TERMINAL:
                return current
            pause(5)
            continue
        if current["state"] in TERMINAL or paused(journal, root):
            return current
        driver.step(root)
        after_step()
        journal.checkpoint({"kind": "tick", "run_id": root})
        current = status(journal, root, driver.config)
        progress = {k: current.get(k) for k in ("run_id", "state", "head", "cycle", "pr")}
        if progress != previous:
            print("COLLEGIUM_DELIVERY_PROGRESS=" + json.dumps(progress), flush=True)
            previous = progress
        if not control and (current["state"] in TERMINAL or current["paused"]):
            return current
        # Re-enter the mailbox before another step, including final acceptance.
        pause(5 if control else 10)
