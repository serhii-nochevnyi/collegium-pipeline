# Automatic long-start recovery

A small stdlib supervisor within the same native run launches the controller child
and retries only temporary failure/process-loss exit codes, at most3 times. No
schedule is resumed, no new controller API run is submitted, and a native/manual
cancel or a policy/budget failure does not trigger delivery retry. A signed local
witness proves the preceding child exited. Restore the independent signed
write-ahead checkpoint before reconciliation; never regenerate an admitted task.

Support LAP's existing second attempt only when attempt1 failed executor_lost,
attempt2 is the current running attempt, and the original person/manual start is
unchanged. Keep all other approval-origin checks strict. Current-run restore is an
explicitly authenticated path, leaving the historical closed-origin path intact.
Reconcile worker launches and GitHub mutations before any new step; retain IDs,
config, budgets, independent reviews, cancel/drain mailbox and external lease scope.

Basic live acceptance: one pinned service task to a green open PR, with intentional
child loss after a launched worker and after successful commit/PR replies withheld
before local acknowledgement. Remove only its local journal/artifact cache on
restart to exercise independent restore. A durable signed one-shot marker per
fault prevents repeat injection. The supervisor alone retries; local client GETs
only. Verify one root/admission,5 role sessions,1 commit,1 PR, no merge or Jira write.
All22 DEV automations stay paused, PR357/main refs unchanged. No effort campaign.
