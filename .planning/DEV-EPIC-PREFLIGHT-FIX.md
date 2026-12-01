# Respect the installed Jira reader ceiling in epic preflight

Baseline PR39/maina8ebe0b, installed controller/investigatev40/controlv15.
Native configured epic preflight run7bf7a0a5 failed before any dispatch because
getAccessibleAtlassianResources is not granted by the pinned jira-export connection.
Do not expand the grant or bypass its filter. The declared searchJiraIssuesUsingJql
read is already available. Use a configured-cloud, one-result issue-type query
with only issuetype fields. For no Jira mapping, report no Jira read verification
and require no connection. Keep existing broker and final-PR workflow-route checks.

Native graph admission runcca8da8b and repeatf571d2dc onv40 already succeeded for
root82b460d8-79bb-44fc-ab7f-500922b1d207, same catalogue/guide/smoke children and
frozen targeta8ebe0b,0tokens/agents. Cancel closes this admission-only service proof;
do not repurpose its explicit no-execution requirements for a delivery test.

Only epic_cloud preflight branch, its focused tests, documentation and derived
runtime/control/source pins change. Preserve configuration digests, broker scope,
all46paused schedules and no product/PR895/PROD/effort activity. Source CI+review,
own-source merge, reviewed DEV plan/apply and native preflight are required.
This does not complete the generic long-start/integration work.
