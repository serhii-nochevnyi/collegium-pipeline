# DEV development and basic acceptance

Development now targets Collegium DEV. Effort is accepted from the existing live
REST and platform MCP proofs. Do not run another effort calibration campaign.
Prioritize normal service delivery, epic A/B→C and investigate in combined tests;
leave interruption/busy/boundary-case expansion for the next iteration.

DEV project: `prj_9b04bbed49c94de99377ca21d628799f` (`collegium-pipeline-dev`).
Profiles: `config/dev/`; bundle source: `.github/lap/collegium-pipeline-dev`.
The DEV platform GitHub App already reaches serhii-nochevnyi/collegium-pipeline
with Contributor access. Claude workers use the owner's DEV project/claude-subscription connection with
Sonnet/Opus aliases. LiteLLM remains available for explicit diagnostics. PROD bindings and installed bundle
remain unchanged. No product pilot is selected.

```sh
uv run --locked python scripts/provision_workers.py \
  --config config/dev/claude-service.json --readiness --broker-workers --version 1
uv run --locked python scripts/build_bundle.py \
  --config config/dev/claude-service.json --integrations config/dev/integrations.json \
  --runtime-cutover --release
lap --dev bundle validate .github/lap/collegium-pipeline-dev
```

Provisioners, native adapters and doctor select the server from the validated
profile. DEV and PROD API/MCP origins must match as a pair. A key belonging to
another origin is refused. A DEV build defaults to its own output folder and reads
its own adjacent epic/investigation profiles. It does not import PROD lane IDs.

Before a live installed controller can run, create a separate DEV control key with
the required project access and store it in the DEV project's Vault as
`PIPELINE_CONTROL_KEY`. Do not copy the PROD key or store a developer's local lap
login key as the controller credential. The pipeline only checks secret metadata.

Then provision the paused recovery service with its actual DEV controller owner:

```sh
uv run --locked python scripts/provision_recovery_store.py \
  --config config/dev/claude-service.json \
  --owner aut_cd5c949c35584609b8b286ef01da9946 --apply
```

The DEV control key is now present as a project env secret. Eighteen workers,
the controller/App broker, investigation and two checkpoint services are prepared
with paused automations. Show the concrete installation plan, bind the DEV model
and secret, apply and refresh the verified post-install bindings. Execution and
broker switches remain disabled at rest. The next live acceptance is the existing
fixed service PR → checks → correction → green scenario, without new crash drills.
Investigate and epic profiles are added from DEV prerequisites, without reading or
claiming PROD lane objects. The DEV integration catalog initially grants no MCPs;
this is visible staging, not a claim that Jira/MCP acceptance has passed.

## Verified baseline

DEV installation and private model/control bindings now pass native verification.
The basic service delivery reached ready_for_acceptance in PR9 after real red CI,
one correction, full validation/independent final review and green CI. Schedules
remain paused; see [DEV baseline evidence](../reports/DEV-BASELINE.md).
Next normal acceptance is epic A/B→C and investigate/Jira/MCP composition.

## Current combined service acceptance

The DEV epic service profile is `config/dev/epic-service.json`. It keeps A and B
independent, C dependent on both, and signed fixture merges confined to its isolated
service branch. Normal service planners use no artificial hold. The final probe PR
to main is never merged. Its baseline includes the deterministic unit-fixture clock
fix so the existing frozen historical authorization dates do not break service CI.

MCP connections may be available to investigate without being granted to delivery
workers. The runtime retains explicit role grants; fixer variants share their base
role's grants. A failed OAuth read is a connection prerequisite, never evidence.
The project-owned `pipeline-ak-dev` requires sign-in through the DEV console.

Installation changes require a concrete server plan and its exact digest. The DEV
update is now installed (controller/investigate v6). Its earlier sync500 was caused
by two prepared but unclaimed script helpers colliding with the new bundle names.
Both original IDs were adopted through explicit claims; no duplicates or manual
controller overrides were needed. Normal sync now succeeds. See
[DEV sync recovery](DEV-SYNC-RECOVERY.md) for the diagnosis and plan receipt.

Validation checkouts of a Python repository carrying `uv.lock` now prepare its
locked dependencies with `uv sync --locked` and execute the declared validation argv
with `.venv/bin` on PATH. This keeps dependencies such as Ruff available to tests
that invoke their current Python interpreter, without changing validation commands.
A service-only dependency correction retains the original admitted children,
commits and packets, records the failed missing-Ruff checks, and schedules fresh
validation of those same heads. Historical results and token usage stay visible.


## Verified normal epic

The original DEV A/B→C service is ready_for_acceptance after actual parallel work,
dependent C and final integration validation, independent review and green CI.
See [DEV epic evidence](DEV-EPIC-BASIC.md). All automation schedules remain paused;
authenticated MCP acceptance remains separate pending work.

Current consolidated status: [DEV readiness](DEV-READINESS.md) and
[manual start/status/resume](DEV-MANUAL-OPERATOR.md).

[Explicit DEV working profile and scoped App broker](DEV-WORKING-PROFILE.md)
is installed and verified without a product pilot.

[Live working-profile ticket/PR/CI acceptance](DEV-WORKING-LIVE.md) is verified
without enabling schedules or selecting a product pilot.

[Live working-profile epic A/B→C acceptance](DEV-WORKING-EPIC.md) is now verified
in installed v14: actual parallel A/B implementation, C after both isolated merges,
green child/integration CI and independent reviews. Ordinary working settings stay
disabled at rest; all13 DEV schedules paused. No pilot or new effort campaign.
