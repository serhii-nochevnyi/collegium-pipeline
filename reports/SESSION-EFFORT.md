# Session-owned effort: DEV verification

DEV LAP 0.290.0 / Aranarium 0.90 advertises session-owned effort; PROD currently
retains its existing private Claude worker variants. No PROD connection was copied
to DEV. The diagnostic used the existing DEV platform/litellm connection and
anthropic/claude-sonnet-5-5, with no repository, MCP or credential access.

One session `ses_77a2204f30d34420b10e64ea93127e4b` completed three turns:

| Turn | Requested / native pin / runtime echo / process | Process PID |
| --- | --- | --- |
| 1 | low / low / low / low | 7 |
| 2 | high / high / high / high | 50 |
| 3 | low / low / low / low | 87 |

Both later prompts recalled a random marker from the first turn without including
it in their messages. The agent's configuration digest and default low effort
remained unchanged. Historical high-effort proof still verifies after the session
returns to low. Replaying the third controller operation returned its original
turn receipt with zero HTTP calls; the session still has exactly three turns.

The opt-in adapter persists continuation intent before PATCH/message submission,
uses one idempotency key for an uncertain message response, pins project, agent,
harness and environment, and correlates proof by turn trace and runtime execution.
Existing fresh-session stage validation is unchanged. Reusing a conversation is
for same-role continuations; independent reviews should keep independent contexts.

Live-tested: REST create-session effort, PATCH effort, and prompt_async in the
same session. The equivalent run_sub_agent and send_platform_session_message tool
parameters are documented but have not been live-tested here. Cumulative DEV
usage counters are explicitly interpreted as session totals in this diagnostic;
other transports must establish their accounting semantics before billing admission.

Evidence: [session-effort-verification.json](session-effort-verification.json).
Primary contract: [sessions interface](https://github.com/airslate-common/litellm-acp-platform/blob/main/docs/interfaces/sessions.md)
and [ADR0077](https://github.com/airslate-common/litellm-acp-platform/blob/main/docs/decisions/0077-a-session-has-its-own-effort.md).
