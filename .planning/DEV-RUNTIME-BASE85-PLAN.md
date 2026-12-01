# DEV runtime transport size prerequisite for reusable epics

Baseline mainf60f31f (PR37), controller/investigatev38/controlv13. All44paused.
Controllercode.files253697/256000 leaves2303bytes, insufficient for reusable epic
configuration plus durable external events. The full port goal remains unchanged.

## Scope

Use canonical Python Base85 text for the same bounded XZ/ZIP runtime bytes. Keep
historical runtime.b64 transport path for existing bundle file/copy contracts, but
add an explicit text-codec pin so the filename never determines decoding. Source
archive, modules, ZIP metadata, compressed-byte hash, activation memory limits,
source mirrors, workers, grants, profiles and checkpoint formats remain unchanged.
Decode legacy Base64 by default; reject unknown text codecs and noncanonical
Base85 before hash/ZIP validation. No downloads or runtime package installation.

Update QA build-only archive rewriting to decode/re-encode the pinned text codec;
legacy Base64 QA bundles remain supported. Existing loader, actual isolated
activation/tamper rejection and QA builder checks cover the relevant normal flows.
Do not add an unrelated fault campaign or change model/effort policy.

Build from clean main with an exact owned map. Preserve historical unused broker/
store mirrors; overlay only new runtime text, entry, independent-control pin and
changed build-only mirrors. Assert decoded compressed runtime is byte-identical to
main, archive members/hashes unchanged, all pins consistent, all schedules paused,
all controller manifests/grants identical and code.files lower at all consumers.

Review and exact-head source CI before own-source merge; show the DEV installation
plan before applying; verify actual installed files against main and one native
read-only working preflight. Existing checkpoint/journal/task identities must not
change. Then resume the master plan's reusable product epic profile/integration
work. This packaging prerequisite does not complete that epic configuration slice.
