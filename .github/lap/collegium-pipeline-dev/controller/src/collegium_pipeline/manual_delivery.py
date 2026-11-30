"""Bounded delivery inside one person-started installed automation run."""

import json
import time

from .domain import PolicyError

TERMINAL = {"ready_for_acceptance", "blocked", "failed", "cancelled", "drained"}


def drive(driver, journal, root, *, pause=time.sleep, clock=time.monotonic):
    # The platform limit leaves additional time for checkpoint/cleanup. Delivery
    # itself enforces the admitted deadline, budgets and worker ownership.
    until = clock() + driver.config.get("max_delivery_seconds", 3600) + 120
    previous = None
    while True:
        from .ticket_cloud import paused, status

        current = status(journal, root, driver.config)
        if current["state"] in TERMINAL or paused(journal, root):
            return current
        if clock() >= until:
            driver.workers.stop_root(root)
            journal.checkpoint({"kind": "tick", "run_id": root})
            raise PolicyError("Manual delivery deadline exceeded; inspect the original run")
        driver.step(root)
        journal.checkpoint({"kind": "tick", "run_id": root})
        current = status(journal, root, driver.config)
        progress = {k: current.get(k) for k in ("run_id", "state", "head", "cycle", "pr")}
        if progress != previous:
            print("COLLEGIUM_DELIVERY_PROGRESS=" + json.dumps(progress), flush=True)
            previous = progress
        if current["state"] in TERMINAL or current["paused"]:
            return current
        pause(10)
