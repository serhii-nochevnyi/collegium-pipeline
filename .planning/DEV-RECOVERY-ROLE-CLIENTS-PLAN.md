# Recovery clients follow the frozen operation and role

Baseline source593659b, PR45 unmerged; installed DEV v46 is running the service
graph. Work only in a separate clean archive .local/recovery-role-clients/checkout.
Do not change its installed runtime or broaden PR45. Publication/install waits
for graph acceptance and checked PR45 merge; retain all source/policy guards.

Static architecture review found concrete shared-client reuse: _reconcile_effects
resolves each pending operation's frozen profile but passes one supplied GitHub
client to every reconciliation. Final publication computes final-role settings
while still using the child/origin client. Integration recovery unwraps raw HTTP
from that supplied client's transport rather than using its explicit API input.
This violates operation/role provenance and would break strict namespace roles.

Introduce one native observation-client factory from already resolved frozen
settings, explicit raw platform HTTP, canonical operation root and journal. Never
recover native HTTP by falling back through another broker client. Preserve the
explicit non-native prototype adapter; no new role, grants, template or writes.
Ticket recovery selects its actual child profile; final recovery selects its
actual final profile; typed integration recovery uses the explicit raw HTTP and
its existing separately pinned integration transport. Unknown effects remain
observation-only; this change does not replay or classify any action differently.

Verify mixed frozen ticket profiles route to distinct clients, final publication
selects the final broker/base, integration receives raw HTTP, and a missing native
transport cannot fall back to a supplied broader client. Run relevant existing
recovery/epic tests and lint. Then review/package an exact clean source map after
current main advances, source CI, DEV install and a basic existing-status or
read-only recovery proof. This is v3 prerequisite work, not per-root refs delivered.
