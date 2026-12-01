# Explicit pre-PR base refresh on DEV

Use refresh-base only for a base-blocked single ticket before its PR exists.
Provide the exact root, old_base, candidate head and new_base via --input. The
person-started operation proves both refs, bounded fast-forward ancestry, complete
Git trees, exact candidate payload bytes/modes and disjoint base/candidate paths.
Unknown worker or broker actions, epics, shutdowns, scope drift and overlapping
paths refuse. A launch is superseded only with a write-ahead not-started witness.

No Git write occurs: candidate head, branch, root, source/task and configuration
remain unchanged. The prior document is retained as a content-addressed artifact.
An audit receipt invalidates old validation/review, advances the worker cycle and
sets a bounded new delivery deadline. Repeating the same successful refresh does
not reset the cycle or deadline. Then submit the SAME original task/start event
with a separate continuation receipt; keep the original failed receipt intact.

New validation checks the exact candidate head; independent review uses the
three-dot base...head diff, excluding base-only changes. GitHub CI remains a
required gate for the actual PR against the refreshed base. No old quality result
becomes current by rewriting its envelope. A new base movement blocks again.
This supports a disjoint main advance; overlaps still need a new implementation
plan. It does not rebase or force-push Git, merge PRs, change authority or resume
scheduled automations. PR895, PROD and effort tests remain outside this work.

The initial supported case is a single candidate commit whose sole parent is the
old base. A complete bounded main ancestry walk proves that candidate is absent
from main and old base is present, establishing the unique three-dot merge base.
Completed PR receipts or any all-state branch PR prevent this pre-PR operation.
Original branch-creation base provenance is retained for any later fixer commit.
