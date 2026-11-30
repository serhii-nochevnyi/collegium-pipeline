# DEV manual cancel/drain

Implement manual ticket/epic shutdown in the installed bundle, without enabling schedules,
selecting product work, or retesting effort. Preserve existing PR/commit/evidence history.

1. Research actual interrupt/turn APIs; use graceful interrupt rather than forced bookkeeping abort.
2. Persist irreversible admission fences for root and descendants before external stop.
   Cancel interrupts only confirmed current owned turns. Drain only observes running turns.
   Discard late results, account usage once, retain claims while effects are unresolved.
3. Expose canonical person/manual cancel/drain and status through the existing operator;
   block resume and downstream export/dispatch after shutdown.
4. Verify queued controls and active settlement with deterministic contract fixtures.
5. Publish via existing DEV App source broker to PR1; source CI, concrete install plan/apply.
6. Live installed-bundle service: queued ticket and A/B -> C epic, both controls, status/repeat,
   no duplicate admission or workers. Active interrupt is contract-tested, not live-certified here.
7. Audit installed bytes/private worker pins, DEV/PROD paused isolation, readiness/report.
