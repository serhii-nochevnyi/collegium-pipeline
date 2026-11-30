# DEV final epic PR

Reuse the accepted isolated A/B→C service root and original combined head; do not
replay paid stages or select a pilot. Publish one final run-owned branch at that
head, targeting a separate service acceptance branch pinned to the original seed.
Never target/merge main in the service test. Recheck child merge containment,
independent combined validation/review, exact diff scope and unchanged refs before
publication. Use the durable PR broker/outbox and a new paused contributor-only
App adapter with no commit/merge authority. Final PR CI must belong to that PR's
new pull_request workflow and exact head, not a previous child's green check.

Expose a manual installed final-pr control and configure automatic finalization
after integration where an explicit final-PR policy is installed. Keep original
working and service admission digests/settings unchanged; add separate policy and
broker pin. Final ready_for_acceptance still means unmerged and delivered=false.
Verify normal publication, repeated stable identity and CI selection locally,
then source CI, concrete install plan/apply and native service final PR → green.
All schedules paused; no effort campaign. Record final code, PR/head/base/CI and
read-only DEV/PROD isolation. Preserve prior receipts and Jira test issues.

Runtime packaging may need more space: compress the whole deterministic stored
ZIP with bounded zlib, preserving exact module bytes and zipimport. Keep the
256000 byte code.files limit and existing archive integrity/member/size checks.

Service acceptance complete on installed v21: final PR19, own exact-head CI green,
ready_for_acceptance and delivered=false; original child workers retained. New
product configuration and final merge are not authorized by this service test.
