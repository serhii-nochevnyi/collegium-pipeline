# Repository review gates

For new admissions, required checks include both code checks and repository review
gates. Permission-bound gates can be declared separately:

```json
{
  "required_checks": ["build", "pdf-review"],
  "external_action_checks": ["pdf-review"]
}
```

External-action checks must be unique members of `required_checks`. Missing,
pending, failed or stale review evidence blocks acceptance. A failed build still
uses the bounded code-repair loop; an external review alone never launches a fixer
or invokes a reviewer. Per-run review permissions remain the owner's decision.
Missing/pending external checks stay waiting within the CI deadline, so an ordinary
automatic provider can complete during the original manual start. Completed failed
or stale external evidence blocks without a fixer. Ticket status includes the external
check names. Epic integration and final PR
acceptance use the same classification; the final PR still requires its own CI.

After the external action, repeating a manual ticket start rechecks the same
reviewed head and PR without repeating workers or publication. The pilot `resume`
path supports this re-observation too. Cancelled or drained runs remain stopped.
Changed code/base/configuration still fails the existing revision checks.

Existing pilot profiles and admission digests are unchanged. This option is for
new reviewed profiles; it does not retroactively repair PDF-16316's acceptance
record or grant another pdf-review run. The native one-start real-task criterion
remains unconfirmed. Automations stay paused; merge remains an owner action.


## Live service acceptance — 2026-12-01

Installed source `1f718b4b78547bce7b08c69c2a66f0d7852b6f19` passed
444 CI tests. A separate DEV bundle reuses the approved service workers and owns
three paused automations with a one-file broker scope. Historical profiles remain
unchanged. Its provider is a deterministic synthetic review contract in real
GitHub Actions, not a human or pdf-review approval. Independent model plan/code
reviews and repository quality remain mandatory.

Negative PR22 has green quality/red service-review. Native root
`c2ce8549-c535-4a97-9ee4-99aae3cee3cb` stopped with the exact external-action
reason and started no fixer after PR creation. Before PR creation, independent
code review caught an extra EOF newline and the native repair loop corrected it;
that automatic correction and both commits are retained in the evidence. PR22
was closed without merge after verification.

Positive [PR23](https://github.com/serhii-nochevnyi/collegium-pipeline/pull/23)
reached `ready_for_acceptance` from one manual start
`run_9b4a5e9de1994dbcb0f0c0f29fd4c887`, root
`9abdbddf-29d5-4364-a0de-4c4ad68ca9f9`. Five real role sessions, one commit
`d11738a3c8a24134a716dae125019799a57a18c8`, one PR, zero repair cycles and
exact-head green quality/service-review were verified. No operator candidate
repair, import, tick, resume or finalize occurred. It remains open/unmerged.

All30 DEV automations are paused with no running native jobs. The service
one-start criterion is accepted; a fresh real Jira task remains unconfirmed.
Evidence: `reports/dev-review-gates-live.json` and `.local/review-gates-live/`.


## Owner-selected external review repairs

A person can hand selected findings to the existing native repair loop after an
external review blocks a ticket. This is separate from permission to run that
review. It never invokes pdf-review or publishes a review result.

The `review-findings` ticket operation requires `run_id`, the exact reviewed
`head`, an allowed external `check`, the complete non-degraded `report`, and
nonempty `accepted_ids`. Report size is at most128 KiB and at most50 findings;
each selected finding must target `allowed_paths`. The admission digest,
current open PR/base and passing native validation/review must still match.
This initial operation requires the configured `repair_pr_mode: keep_ready`.

The operator accepts those four payload fields through `--input`:

```sh
python -m collegium_pipeline.operator review-findings --lane ticket \
  --config config/dev/review-gates-service.json \
  --run-id ROOT --input selected-review.json --receipt review-repair.json
```

The installed controller verifies the person-started manual run on DEV and a
paused automation. It records the report digest/selection before workers start,
then drives fixer, fresh validation, independent review and real CI on the same
root/branch/PR. Repeating the exact report and selection does not admit a second
repair or extend its deadline. Cumulative job/token/repair budgets remain intact.
The handoff records one bounded manual deadline; original `started_at` is retained.
Long repairs use the same independent status/cancel/drain channel and bounded
supervisor recovery as start. Unselected findings are not repair instructions.

Local routing/state tests are implemented. Installed service acceptance is recorded
separately in `docs/evidence/dev-external-review-handoff.json`; do not infer a live pass
from the local tests. No real pilot changes or additional pdf-review run are
implied by installing this capability.

An explicit `--config` selects the paused DEV project/controller and verifies its
installed settings digest before submission. The receipt retains that controller.
Default commands without `--config` keep their original main-project routing.
If only external checks remain missing/pending at CI timeout, the task retains
its external-action reason and may re-observe late success within the admitted
overall delivery deadline, or accept selected
findings on that same reviewed PR. A pending build remains a normal CI timeout.
