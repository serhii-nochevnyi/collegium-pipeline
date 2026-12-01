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
