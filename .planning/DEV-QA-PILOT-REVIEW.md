# Inline review — independently scoped QA pilot

The existing MCP snapshot/allowlist is unchanged. QA policy adds an explicit
repository binding while retaining exact Jira ID and task digest checks. Its
controller has no GitHub repository grant; only its pinned native broker has
contributor access, limited to the QA repo, epic base and six exact paths. Eight
read-only QA workers alone declare project/NPM_TOKEN, restricted in Vault to the
Artifactory authorization header. No secret value was retrieved or copied.

Opt-in pr_draft defaults false; the new QA profile alone requires a draft PR.
The broker creates it as draft, delivery skips ready transitions, exact-head
validation/review/CI and mergeability remain required. Whole delivery test covers
a repair cycle with retained draft status and no merge/ready mutation. Existing
57 delivery tests, 30 bundle tests and scoped pilot tests pass. Source CI is green
at 5111eb184a835ee69045f84a097d2f77f3a7a1f5 (46474157676).

QA full static validation remains mandatory alongside both planned Node checks.
The remote wrapper selects the repository Node version through real nvm (official
v0.40.3 commit pinned if installation is required), installs locked dependencies,
uses an ephemeral registry-scoped npm config outside the checkout, and removes it
on exit. Proxy placeholders, never credential values, are used in that file.
Validation captures exit codes and log hashes; the configurable command deadline
retains the original 120-second default for all existing profiles.

Initial claimed bootstrap definitions were explicitly replaced through a source
adoption plan, then actual agent/recovery pins were sealed and installed. Final
byte-for-byte audit verifies all four automation code sets and eight agent pins,
plus unchanged historical MCP configuration. Main DEV18 + project8 automations
are paused. Runtime source, installation receipts and preflight remain in
.local/pdf-16316/. Native run run_e8089275cbe2476998b588001d95b673 is the sole
manual start; live acceptance is pending and no green PR is claimed yet.
