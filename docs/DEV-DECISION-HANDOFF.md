# Reviewed investigate decision → delivery graph

The DEV bundle supports an explicit application-level operator decision and a
separate paused delivery import. It does not accept an agent's approved flag or
exercise Collegium Inbox approval/access/filter APIs. Existing project/run
permissions apply; the server-owned native run must identify a person and a
manual event. A person-owned CLI credential is an operator credential, not proof
of a physical console click. Agents' session-origin run calls cannot approve.

1. Preview a completed independently reviewed investigation:

```sh
uv run --locked python -m collegium_pipeline.operator decision-preview \
  --lane investigate --run-id INVESTIGATION_ROOT \
  --receipt .local/decision-preview.json --wait 45
```

The result contains subject_digest, graph_digest, target.config_digest and the
exact epic/v1 graph. It preserves ticket acceptance, commands, paths and edges.
Paths and commands must fit the installed working policy. Review that concrete
proposal/graph, then create a local request JSON with exactly:

```json
{
  "subject_digest": "SHA256_FROM_PREVIEW",
  "graph_digest": "SHA256_FROM_PREVIEW",
  "target_config_digest": "TARGET_CONFIG_DIGEST_FROM_PREVIEW",
  "reason": "Why this exact decision and graph are approved"
}
```

2. Approve that exact proposal and policy using the authenticated operator:

```sh
uv run --locked python -m collegium_pipeline.operator approve-decision \
  --lane investigate --run-id INVESTIGATION_ROOT \
  --input .local/decision-request.json \
  --receipt .local/decision-approved.json --wait 45
```

The coordinator checks native person/manual/attempt metadata, the passing
independent review, source freshness and exact preview digests. It stores an
immutable HMAC-sealed approval in its artifacts and signed checkpoint. The record
binds source root/head/revision, synthesis/review, actor/native run, graph and
intended working policy. Investigation becomes decision_approved; proposal and
model sessions are retained, delivered remains false. Repeating the same request
returns the original approval. A different decision needs an explicit new review.
No Vault value is returned or supplied by the client.

3. Import the signed approval into the working delivery lane:

```sh
uv run --locked python -m collegium_pipeline.operator handoff \
  --lane epic --profile working --input .local/decision-approved.json \
  --receipt .local/decision-delivery.json --wait 45
```

The succeeded approval receipt or bare sealed envelope is accepted. Delivery
verifies the seal, exact target policy, pinned source controller and the completed
person-started approval run. It atomically admits the canonical graph/children,
records investigation_handoff provenance and starts the epic paused/queued.
Repeat import returns the same IDs and does not reset a later operator pause
choice. Existing admissions with conflicting provenance are refused.

Inspect the returned delivery root with normal `status --lane epic --profile
working`. The delivery receipt links both roots and approval ID; this is not a
claim of a distributed transaction across the two lane stores. A source approval
whose native attempt is uncertain/failed is not imported as successful: reconcile
the original receipt rather than inventing a replacement or bypassing its gate.

Approval/import never launch delivery workers, resume schedules, write Jira or
GitHub, or grant merge authority. Delivery still plans against its current base
and enforces its ordinary validation/review/CI gates. Captured research remains
bound to its original source head; expiring observations must still be fresh at
first import. Jira issue export, revocation/replanning and product activation are
separate future policies. Keep raw requests/receipts private in ignored .local.

## Service verification

The existing reviewed Git-only service investigation032fbe84-a081-43f4-9f72-0b9eaf5fb6c9
is the selected diagnostic source. Its paid research is not rerun; the MCP service
investigation remains unchanged. Native installation/service receipts and final
acceptance are recorded after the reviewed DEV update in
reports/dev-decision-handoff-verification.json. No product pilot is selected.
