# Automatic task PR context

New ticket delivery documents include a deterministic PR description with the task
identity, creation-time candidate head, latest candidate paths and the commands
used by independent validation. Existing profile notes remain included. Raw task
requirements, candidate file contents and worker logs are not copied into GitHub.
No extra model call is made.

The description states that independent validation and review passed the head at
PR creation. PR CI still runs afterward; later repairs and later heads must be
assessed through the current Checks and coordinator evidence. The description
neither certifies those later heads nor grants merge authority.

Before the broker can publish, the controller saves the exact body in the delivery
document. A restart reuses it; the normal broker ownership marker and reconciliation
rules remain authoritative. Before any PR intent exists, a revised candidate or
validation configuration regenerates the unsent description. Once an intent
exists, a changed context requires reconciliation of the original action; the
controller never sends a stale body or silently changes an uncertain payload.
Older delivery documents without the new description
version retain their original payload, including any profile-only description.
This preserves the identity of already completed or uncertain PR actions.

Task fields are bounded and HTML-escaped as code. At most twenty latest candidate
paths and twenty validation commands are listed; full evidence stays with the
coordinator. This is creation-time context rather than a live PR status editor.
Existing PRs are not rewritten.

Validation covers the actual delivery-to-broker flow, legacy descriptions,
reconciliation after a lost PR response, profile notes and bounded path output.
The DEV bundle is rebuilt with the same profiles, workers and permissions. This
increment must pass source CI and owner-authorized merge/install before live
acceptance is claimed. Automations remain paused; no effort calibration or PR895
operation belongs to this change.
