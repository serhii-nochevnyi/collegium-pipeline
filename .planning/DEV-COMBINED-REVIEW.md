# DEV combined basic-flow review

2026-11-29. Inline review of the normal DEV iteration; no fault/effort campaign.

- DEV profiles/output remain separate; historical single-service admission and PROD
  bundle bytes are not rewritten. No secret value is read.
- Fixed epic fixtures retain exact path/graph/HMAC/CI/review gates. Normal DEV
  planners use hold_seconds=0; old archived profiles keep 120. The isolated base
  includes only the deterministic test-clock maintenance fix before admission.
- Runtime integration role mapping is preserved. Delivery verification checks only
  each role's active grants, including fixer variants; investigate-only catalog
  entries cannot require wider delivery worker access. A focused regression passes.
- Unit service expiry depends on its fixture clock, not the wall date. This does
  not change the live authorization deadline or bypass it.
- Source CI 46280282658 passes at 3d803207a5e250a5d19dc997ad3be75aabc57a3d.
  Service-base CI 46280177194 passes at caa83e0005a4cd42b4e108811e0a157ac25beb7e.
- Installation sync returns HTTP500 before a plan exists, including direct DEV API.
  Do not bypass the installation protocol with manual controller code overrides.
  Request IDs and current status are retained in private .local diagnostics.
- Agents Knowledge DEV authenticated discovery requires the owner's OAuth sign-in.
  No backend evidence or DEV/PROD parity is claimed from that refusal.
- A separate installed DEV investigate run uses actual frozen Git evidence only.
  Its terminal review is still pending; no MCP success is inferred from it.

Prepared changes are not equivalent to live acceptance. Epic and authenticated
MCP acceptance remain open until installed execution and its actual receipts pass.
