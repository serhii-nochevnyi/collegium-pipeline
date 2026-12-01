# Main DEV checkpoint compression rollout

Evidence: .local/export-scopes/store-code.json and signed store-run receipts;
original one-start failed state_budget_exceeded before validation worker launch.
Do not overwrite that receipt or claim a successful native task. Preserve its root.
Use existing XZ codec, exact main-store old/new digest mapping, focused binding /
codec tests, staged bundle copying only runtime/pin/store files, and independent
review plus CI. Budget remains4500000; no state purge or scope expansion. Publish
as a fresh source PR, leave unmerged/uninstalled. Then owner may authorize merge /
install before recovery of the original root. Main installation remains aaa9646.

Independent review corrections: isolate main store files under main-recovery/;
keep both epic stores byte-for-byte unchanged. Indexed get must verify old zlib
head bytes, followed by XZ put with the old parent; regression test now covers it.
Do not claim generic ticket resume drives delivery; continuation deferred.
