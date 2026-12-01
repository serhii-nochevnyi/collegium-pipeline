# Opt-in working artifact transfer

With PR31 directory path support merged and PR30 recovery merged, extend the
existing pinned producer artifact contract to a new DEV working-artifacts ticket
profile. Preserve all historical profile bytes/digests and recovery registries.
Add an explicit typed config opt-in, require Claude Bash/Read harness, package
candidate_transfer and candidate_artifacts only with the new profile marker, and
keep frozen producer packets on recovery. Use the existing authenticated exporter,
manifest/part checks and precommit validation, then normal independent validation,
review and actual PR CI. Do not copy artifact bytes through model output or
weaken broker scope/budget/authority. Initial export is regular UTF-8 files only;
no deletion support is claimed. Verify focused core and builder/entry tests and
code.files budget; independent review and CI before publication readiness. New
source PR stays unmerged and uninstalled. DEV stays on merged main e4ea2f6, all44
schedules paused. No pilot/Jira/PROD/PR895/effort tests or model changes.
