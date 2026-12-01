# Main DEV checkpoint codec update

The directory-export source task stopped at CheckpointError before launching its
validation worker. Its original root156457a7-3110-4522-a809-9433c933ae0e and candidate
commit0a65375383c99b889f148c1bcecd3872f6c893cd are retained; there is no task PR yet.
The signed store refused both incremental and full uploads with state_budget_exceeded.
The readable zlib head was1952935bytes; the proposed full checkpoint was2039197bytes.
The task has NOT passed native acceptance or a single-start recovery test.

Main's paused independent store still contains the legacy codec0bce41c6, although
its controller already packages the XZ-capable4f6b00d9 codec. This increment updates
only that store to separate main-recovery/ files with the existing reviewed XZ
codec. Both epic recovery stores retain their exact top-level files and bindings. A precise old→new
binding mapping preserves frozen admission configurations. Owner, target, grants,
trigger, scope and all other bytes must match the new digest exactly; it is not a
general permission to upgrade a store. Other stores retain their current bindings.
The4500000byte storage budget, CAS and old-head retention safeguards are unchanged.
Indexed restore checks reconstructed bytes against either the current XZ or legacy
zlib encoding, preserving the original head size and SHA. Subsequent checkpoints
use XZ. A signed-handler test verifies old zlib head → indexed get → XZ put with
the original head as parent.
No stored history, checkpoint ID, task receipt or branch is erased or rewritten.

The main controller runtime and independent-control runtime are repackaged for the
new exact upgrade mapping. The independent-control pin and source index are refreshed.
Only the main store manifest entry changes its file paths and command; profiles,
broker grants, workers, models, effort and both epic-store entries stay unchanged. Focused tests verify the exact binding, XZ selection, rejection of drift,
and the existing codec's lossless legacy/XZ behavior and quota protection.

This source increment is not installed. DEV continues to follow approved main.
After explicit merge/install authorization, apply the reviewed main-controller /
store update together while no writer is active, then inspect the retained journal and select a supported continuation for the
existing root; generic ticket resume only clears a manual pause, it does not drive
validation by itself. Audit session/commit/PR identities and retain the original
receipt. Do not select a new task/source or count this as an uninterrupted one-start pass.
All automations remain paused. No PR895, PROD, Jira or effort-test actions.

For this main DEV owner, raw bundle builds preserve the checked-in historical
top-level codec only after verifying its frozen legacy SHA. The main-recovery
alias takes the current source codec. The builder test checks both outputs, so
a rebuild cannot silently roll the two epic stores forward with the main store.
