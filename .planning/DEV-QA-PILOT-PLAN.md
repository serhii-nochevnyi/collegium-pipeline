# PDF-16316: independently scoped DEV delivery

Research: the accepted plan routes six files to QA, depends on merged MCP PR357,
requires draft PR and full QA static gate. App contributor access passes. NPM_TOKEN
exists but proxy host binding requires the owner in the console; no API workaround.

Implement: preserve the PDF-16315 profile and add an independently owned QA bundle
in the existing DEV project. Pin QA workers, broker and recovery/control stores;
only workers receive the npm declaration. Shared platform/litellm, paused starts,
no merge, exact task digest, six paths, QA epic branch. Add opt-in draft acceptance
with default existing behavior unchanged. Supply hashed historical source context.

Verify: whole delivery draft-policy test and existing pilot/bundle/quality tests;
source CI before install; reviewed installation plan then pinned post-install audit.
One manual start only after usable npm proxy binding; observe remotely to green
exact-head draft PR. Record honestly if blocked. No effort campaign.
