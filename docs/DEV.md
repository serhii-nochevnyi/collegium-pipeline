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
  --config config/dev/claude-service.json --integrations config/dev/integrations.json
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
