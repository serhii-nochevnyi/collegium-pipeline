# DEV baseline review

Reviewed normal provisioning/build/dispatch paths inline. API/MCP origin pair is
verified; all local_platform callers now use their selected profile server. CLI
identity/project/connection lookup also includes server. DEV build uses separate
output and adjacent profiles, retaining the original PROD configuration files and
installed source. Explicit model bindings retain logical role policy while using
DEV gateway IDs; served-model telemetry accepts the matching provider-qualified ID.

Eighteen workers and five bundle scripts were prepared on DEV without paid turns.
The existing platform App passed Contributor access and pinned broker scope reads.
The owner supplied a separate DEV project env control secret. Checkpoint
services were then provisioned; installation and native key verification follow.
No PROD or local-personal credential is copied. Basic DEV build/pairing, native model evidence mapping, original bundle and
config tests pass. No new effort/boundary-case campaign, pilot, Jira write, merge,
PROD platform change or automation resume. Source CI is checked separately.
