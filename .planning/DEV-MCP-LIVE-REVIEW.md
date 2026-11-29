# DEV MCP preparation review

- Exact project connection IDs and explicit read-only ceilings; no platform writes
  or PROD credential reuse. OAuth decisions remain with the owner in the console.
- DEV Grafana environment names added to the reviewed allowlist; the existing
  invalid-name fixture now stays invalid. MCP21 and bundle30 tests/Ruff pass.
- Pending OAuth sources carry no active tools or capture authority. No fake
  success or personal-key fallback. Runtime source/schema/attempt pin gates intact.
- Manual native-only operator uses separate new service history; evidence output
  cannot overwrite its last full status. Old completed Git/epic roots preserved.
- No model/effort/default/budget changes or extra worker MCP grants. No paid turns.
- Actual backend capture, installed authenticated catalog, live reviewed result
  remain unverified until owner OAuth is complete. No pilot or schedule resume.
