# Explicit epic target revision

This DEV capability preserves an admitted epic when its final target advances.
It supports the first target revision of an explicitly registered literal root.
The original admission, template, configuration, children, helper pins and budgets
stay immutable. Its separate sidecar and helper are managed by the bundle; live
acceptance is a separate deployment gate, not implied by source tests.

## Installed authority

`config/dev/target-revisions.json` binds the exact root, admission, graph,
bootstrap, original child identities, original helper code/ownership pins,
separately provisioned target helper and original CI-probe creation identity.
`target-resources.json` retains the exact helper provision receipt for reproducible
bundle claims. Both files are required together. The builder checks the selected
retained profile's App connection and protects every retained owner/helper ID.
All helper files are part of the bundle, with a paused schedule and no MCP tools.

Manual events cannot supply a policy, helper identity or replacement checksum.
The registry checks the literal root and exact event before publishing control
status or handling a stop. The paused DEV controller must be running the exact
person-started event with the current native attempt. Missing capability means
no new target-write authority; historical readback uses its original frozen proof.

## Operator flow

The remote-only client sends requests to the installed controller:

```sh
python -m collegium_pipeline.operator preview-final-target --lane epic \
  --profile epic-template --run-id ROOT --receipt target-preview.json --wait 45
python -m collegium_pipeline.operator refresh-final-target --lane epic \
  --profile epic-template --run-id ROOT --input target-preview.json \
  --receipt target-refresh.json
python -m collegium_pipeline.operator observe --receipt target-refresh.json --wait 45
```

Preview re-observes the live target and persists a paused hold without a model or
Git write. It returns an exact event binding root, hold digest, accepted source
and proposed target. Refresh preflights the independently pinned status/cancel/
drain channel before creating a target intent, then follows one supervised native
request through adoption, fresh combined quality and final publication.

An existing receipt observes its original native handle. A timeout never means
submit another start. A preview already stale before preparation updates the hold
without creating a target intent; its signed read-only checkpoint can restore and
accept a fresh preview. A proven pre-effect refusal after preparation preserves
the original intent and exposes a new-policy decision if the target moved again.
An unverified error or missing provider handle never proves no effect.

## Target write and adoption

The helper independently authenticates the native owner and complete settlement
of original worker turns and known mutating helper runs. Original helpers must be
idle with their frozen code/ownership pins. Unknown original actions hold.

Only one exact target can merge into the exact root integration ref, with ordered
parents and Git compare-and-swap. Complete signed child ancestry is verified.
The raw tree delta against the new target must preserve the original accepted
paths, blob IDs and modes. Conflict or overlapping target changes hold rather
than repair an accepted candidate. No default or child ref is written.

The signed target receipt and frozen intent timestamp independently determine
the canonical Git commit ID. A separate signed adoption record preserves prior
quality/history and budgets while clearing only current combined quality. Old
merge replay cannot overwrite the effective head/base. Cancellation retains a
released physical receipt without restarting work. Public status exposes five
revision identifiers; full signed history stays in the checkpoint.

The adopted execution lane skips old bootstrap/cache/child dispatch. It uses
fresh independent combined validation and review at the accepted head/base and
requires owned PR-workflow CI from pinned providers. Old green evidence cannot
certify the new revision. A later target advance holds for another policy decision.

## Probe closure and readiness

A separate typed capability can only close the literal original draft probe.
It verifies the adopted receipt/head, exact probe ID and metadata, actual final
source/integration/target refs, exact final PR identity and its current provider-
pinned green checks. Current owner and expiry are checked immediately before
PATCH. It cannot merge, retarget, create another probe or mutate another PR.

Fresh completed WriteAhead evidence is consumed for one RPC. The close client
rechecks active finalization after that durable gate; cancel/drain blocks a
prepared dispatch. Closed provider state cannot invent a pipeline intent/attempt.
Positive retry requires exact pinned modern no-effect evidence; monotonic write
issuance avoids reusing the refused RPC while keeping the core and original
observation immutable. Unknown/accepted effects are observation-only.

Synchronization applies an owned close receipt before reading an open probe,
including loss between PATCH and root-state save. Closure alone does not mean
current readiness: the common read-only publication gate rechecks the live target,
actual closed probe and final PR-specific CI before ready can be persisted.
Cancelled roots retain their state. Signed stop checkpoints preserve unknown
original effects without declaring them resolved. Final PR merge remains manual;
schedules remain paused.
