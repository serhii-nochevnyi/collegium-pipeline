# DEV working profile

This profile prepares real changes in serhii-nochevnyi/collegium-pipeline through
an independent, pinned GitHub App script broker. It is explicitly selected with
`--profile working` for ticket/epic operations. The historical service profiles,
source publisher and their admitted settings remain unchanged.

Allowed changed paths:

- src/collegium_pipeline/
- tests/
- docs/
- README.md
- pyproject.toml
- uv.lock

The broker permits reads of approved repository endpoints, run-owned
collegium/<run UUID> branches, leased commits on those branches and reviewable
PRs targeting main. It cannot merge, write main, force-push, delete branches or
change .github/workflows/, config/, scripts/ or root .env. Repository credentials
are provided by the platform's GitHub connection at egress; no PAT is placed in
Vault or exported to the controller/workers. Workers retain their existing read
repository bindings and private model connection.

The profile is generated from config/dev/working-policy.json into the bundle's
controller/working-settings.json. Its source file can change only the broker
identity and paths within the fixed working ceiling. It cannot select another
repository, worker, model, effort or execution authority. It omits service_test
and uses the existing normal validation commands, quality check and PR review
requirements. Recovery accepts only the installed, pinned profile registry;
existing service roots retain their original admission digests.

Example after the owner selects work:

```sh
uv run --locked python -m collegium_pipeline.operator start --lane ticket \
  --profile working --input /absolute/path/task.json \
  --receipt .local/working-start.json --wait 45
uv run --locked python -m collegium_pipeline.operator status --lane ticket \
  --profile working --run-id ROOT --receipt .local/working-status.json --wait 45
```

Use the same profile flag on pause/resume and Jira preview/import, or lane epic
for a graph. Keep the profile flag on every operation for that admission.
Equivalent console Run-now data for a read-only scope check:

```json
{"action":"working-preflight"}
```

An epic scope/Jira check is:

```json
{"action":"epic","operation":"preflight","profile":"working"}
```

Manual admission/control does not turn on paid execution. The installed profile
keeps execution_enabled=false and broker_enabled=false; schedules remain paused.
Actual work still requires explicit execution authorization/activation and a task
chosen by the owner. Preparing this profile selects no pilot or Jira issue.

Installation and native verification receipts are recorded in the readiness
report and reports/dev-working-profile-verification.json. GitHub read access and code/scope pins can be checked without a commit,
PR or model session. Source updates use the existing authorized App publisher;
no new product branch or task is needed for this preparation.

Installed verification (2026-11-30): controller/investigate v11, native scope and
private worker-binding preflight pass, historical four profile files unchanged.
Independent DEV broker aut_9d57e0e498fd496488680586ce190f05 is claimed by the bundle
under its original ID. Native repository read returns the expected repository ID
1474663859 and main base. This documentation path is inside its working ceiling;
source publication remains on the existing PR1 branch, leaving main unchanged.

Write verification succeeded through this new broker: documentation-only source
commit6acae52eb919f7a55f9db56caaa5926c99e012eb on the existing PR1 branch. GitHub
confirms only docs/DEV-WORKING-PROFILE.md changed, parent788681a3...; no new PR,
product admission or model session. This exercises the actual leased-commit path
and the configured GitHub connection; repository GET permission booleans are not
used as proof of push capability. Main remains unchanged. All11 DEV/27 PROD
schedules paused and18 private worker pins in each environment unchanged.

Live delivery acceptance now passes in installed controllerv12: [service PR14](https://github.com/serhii-nochevnyi/collegium-pipeline/pull/14),
actual red Actions → one repair → full working validation/independent review →
green Actions. Eight unique sessions, same root/PR, no merge or product pilot.
The deterministic fixed service overlay leaves ordinary switches false.
See [native working service evidence](DEV-WORKING-LIVE.md).

Working-epic acceptance also passes under installed v14: A/B run concurrently,
then C starts on their merged isolated base. All three child PRs and combined
integration are green after validation/independent review. An exact-fixture signed
service adapter and separate checkpoint store support this test; the ordinary
main-target working broker remains unable to merge. Its settings and pin are
unchanged, all13 DEV schedules paused. See [working epic evidence](DEV-WORKING-EPIC.md).
