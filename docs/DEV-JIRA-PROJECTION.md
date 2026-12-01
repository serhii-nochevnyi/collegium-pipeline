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
The DEV default has an empty `projects` map: no real workflow target is selected.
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

Future apply must have a separately authorized write adapter, durable intent and
readback/reconciliation. Preview does not provide an atomic Jira compare-and-set
or guarantee that metadata is still current later. A projection failure must never
rerun implementation, validation or review. Product workflow mappings and any live
status changes remain explicit; this slice changes no Jira issues.
