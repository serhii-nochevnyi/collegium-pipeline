# DEV baseline iteration

Owner direction: effort accepted; develop on DEV, prioritize normal combined user
flows and a useful finished conveyor. Keep automations paused and pilot deferred.
No new effort calibration campaign or crash/busy/other boundary-case campaign.

This iteration removes PROD-only configuration/provisioning assumptions, builds a
separate DEV bundle/profile and prepares its normal single-task delivery path.
Preserve the installed PROD source and all historical profiles/receipts. DEV uses
its own credential, project, App connection, Vault and model binding; never copy
PROD secrets or IDs. User model preference is pending asynchronously while portable
code and the installation prerequisites are prepared.

Sequence: DEV prerequisites + origin-aware helpers → configurable bundle profiles
and model bindings → DEV workers/broker/controllers paused → validate/show install
plan/apply when required bindings exist → normal manual service PR/check/fix/green.
Then use normal investigate and A/B→C flows in combined acceptance, fixing actual
flow failures. Focus tests on these paths and basic origin isolation only.

Current discovery: existing DEV project/environment and LiteLLM are working.
DEV platform GitHub App already confirms contributor access to the source repo.
DEV project Vault has no PIPELINE_CONTROL_KEY; this remains an installation/run
prerequisite, not permission to reuse a personal or PROD credential.

Owner supplied DEV PIPELINE_CONTROL_KEY and chose a separate private Claude
connection (project/claude-subscription). Prepared workers are explicitly rebound
to it before installation; no new paid calibration. MCP catalog may be an explicit
subset/empty for Git-only investigate while DEV integrations are still connected.
