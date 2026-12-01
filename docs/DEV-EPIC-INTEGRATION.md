# Generic epic integration broker

The foundation is implemented in `scripts/epic_integration_broker.py` and the
standalone `collegium_pipeline.epic_integration_contract` module. This code is not
an installed write grant. The existing DEV epic-execution profile still uses
external_reviewed child merges; controller/profile wiring and native evidence are
required before claiming a one-start green final epic PR.

The broker accepts signed EPIC_ACTION envelopes for one configured repository and
literal UUID integration ref. Policy pins repository ID, final ref, controller
owner, allowed paths and required check names with their provider App slugs. The
signature binds policy, accepted DAG, child mapping, configuration, action identity
and bounded authorization times. It grants no ordinary task writes, default-ref
push, product merge or final PR merge.

An ensure action creates/adopts/fast-forwards the integration ref from an explicit
expected old head to the frozen final seed. A durable lease binds graph, children,
configuration, policy, seed and the exact bootstrap action. Another graph can take
it only with an explicit signed prior-owner cancelled/drained receipt. Ref/provider
refusals do not claim the lease; ownership commits immediately before an accepted
push or adoption. Unknown pushes retain their owner. An active graph cannot refresh
its frozen seed. Same-owner readback can observe the frozen seed after main advances.

A merge requires current independent validation/review for the accepted task/head/
base/configuration, current required CI from the configured App, same-repository
owned child PR and actual scoped Git paths. The current base must be an ancestor
of the refreshed child. Each dependency needs its signed merge receipt contained
in the actual integration ancestry. `git merge-tree --write-tree` computes the
combined tree; `git commit-tree` preserves the exact two parents. An explicit
expected-ref lease protects the push; a separate ancestry check forbids rewriting
history. Signed Git commit receipts bind action, graph, parents and tree.

Unknown effects use GET `/epic-integration/observe`, which cannot perform a new
push even if the old expected head is unchanged. Normal EPIC_ACTION is not a
substitute for this observation-only path. Repeating an observed signed merge
returns its existing SHA. GET `/epic-integration/lease` observes the broker owner.
The ordinary repository GET reader remains available; ordinary mutations do not.

Offline verification uses temporary bare Git repositories: native seed/merge and
readback without duplicate commits; arbitrary parallel siblings with stale-base
refusal and explicit refresh; dependent ancestry; scope/quality/retarget refusal;
closed-owner handoff, frozen-target recovery and strict observation-only behavior.
Git semantics were checked against the Git project's current documentation:
https://github.com/git/htmldocs/blob/gh-pages/git-push.adoc
https://github.com/git/htmldocs/blob/gh-pages/git-merge-tree.html

Next: wire the separately pinned App role, native ref lifecycle, controller actions,
sibling refresh, combined CI probe and final publication under
`.planning/DEV-GENERIC-INTEGRATION-PLAN.md`. Keep schedules paused and preserve the
legacy profiles/receipts. Full port acceptance remains open.
