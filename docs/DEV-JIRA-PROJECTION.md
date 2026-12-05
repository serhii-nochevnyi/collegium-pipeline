# Read-only Jira workflow projection preview

`projection-preview` inspects an existing admitted ticket; it does not start or
resume delivery, transition Jira, or mark a green PR as Jira Done.

```sh
uv run --locked python -m collegium_pipeline.operator projection-preview \
  --lane ticket --profile working --run-id EXISTING_ROOT \
  --receipt .local/projection-preview.json
uv run --locked python -m collegium_pipeline.operator observe \
  --receipt .local/projection-preview.json --wait 45
```

Use the same profile that admitted the root. Read the full receipt's
`result.jira_projection`; the compact delivery summary is not the projection plan.
Reuse this receipt to observe the same request; a fresh preview requires a distinct
receipt and a deliberate new read request. No worker or tracker write is started.

The packaged `jira-projection.json` is separate from historical delivery settings.
It pins cloud/repository and maps immutable project IDs and pipeline states to
allowed starting status IDs, target status IDs and an explicit transition ID.
The DEV service mapping permits only project16981 queued→Plan (status13055, transition2) from Backlog10500. The separate write allowlist contains only service issue798330/SNTEST1-254; no product issue is writable.
The policy is a preview policy, not write permission.

For Jira tasks the controller reads only project, status, update metadata and
expanded available transitions using only `getJiraIssue` on its existing Atlassian connection. Existing export
write permissions are not used by this preview.
The preview binds issue ID/key, current update/status, canonical task acceptance
and policy digests, run/state/head and a possible transition. It omits requirements,
comments and raw connector output. A transition ID is distinct from its target
status ID. Required or undiscovered transition-screen fields need a reviewed
policy/discovery step; this slice does not manufacture field values.

Results include `ready`, `already_at_target`, `needs_mapping`,
`needs_transition_discovery`, `needs_transition_fields`, or a blocked reason.
A manually completed issue is not reopened. A text task is `not_applicable`; an
preview-capable bundle/profile without the policy reports `needs_configuration` for Jira.
Every preview reports `writes: false`. `ready` means the snapshot has a permitted
configured transition, not that it was performed or approved for execution.

## Explicit apply and read-only reconciliation

Use `projection-preview` first, then save an input file containing exactly
`{"plan_digest":"THE_PREVIEW_DIGEST"}`. Run `projection-apply --lane ticket
--profile working --run-id EXISTING_ROOT --input INPUT_FILE --receipt NEW_RECEIPT`
with the same operator CLI. Only a person-authenticated manual invocation of the
paused DEV controller in its owning project can authorize this action. It never
runs planning, implementation, review or CI. The normal missing write policy is
deny; `jira-projection-write/v1` must explicitly enable immutable issue IDs.
The packaged service exception applies only to SNTEST1-254. Preview-only
SNTEST1-253 remains unchanged and is excluded from writes.

Apply re-reads acceptance, current status/update, available transition, policy and
root/head state before matching the exact plan digest. Required fields, changed
requirements, human completion and unavailable transitions hold the write. A Done
category additionally requires the configured reviewed-PR target with independent
current-revision validation/review and fresh green GitHub checks; a mapping alone
cannot declare Done. Product terminal workflow policy remains unconfigured.

Before transport, an immutable intent/action ID is stored in the signed write-ahead
checkpoint. The MCP transition uses immutable IDs and history metadata, without
editing requirements, comments, assignment or sprint. Readback stores the observed
target. Repeating the original plan reconciles by GET only, even after write-policy
revocation. `projection-reconcile` with the same input provides an explicit read-only
operation for an existing intent. Unknown effects prevent replacement transitions,
worker dispatch and early claim release. A timeout is never a reason to resend;
absence of the target remains reconciling for operator resolution. An observed
target confirms desired state, not who caused it. These are conservative recovery
semantics, not an atomic Jira compare-and-set guarantee.

### Warm recovery after a completed checkpoint (2026-12-05)

Warm snapshot comparison now gathers original completed broker evidence even
when the broker completion precedes the native checkpoint. This also covers a
projection's final marker and an export's final epic document saved after that
checkpoint. Historical provider responses, exact operations and recorded readback
remain mandatory; current Jira status alone does not grant causal completion.
The ordinary snapshot-observation collector is shared with checked_snapshot and
tested against actual SDK/checkpoint cuts, not supplied ready-made broker proofs.
Projection and final export regressions pass without journal writes or additional
provider mutations. These fixtures do not establish native installation acceptance.

### Legacy noncausal marker after another Jira edit (2026-12-05)

Legacy `observed_target_not_causality` markers retain their saved observation
when an unrelated Jira edit advances `updated`. Recovery still verifies the
original pending operation, issue/project and current target status. Saved
update metadata must be timezone aware and fall between the original plan's
metadata and the fresh read. This is a consistency bound on incidental metadata,
not authentication of the historical timestamp or proof of a causal transition.
The stored marker is never rewritten. Metered response/readback proof rules
remain unchanged; a changed current target or malformed marker stays refused.
