# DEV installation sync recovery

2026-11-29. Installation `ins_1e243534272d447dbecb8018b8706c3d` now syncs and the
prepared source76f60707a53a9ff42d8170beb26129a44d2d50d9 is installed.

Observed failure: DEV lap-v0.290.0 returned HTTP500 before storing any plan. Grafana
DEV/Loki (`FhPzT0n4z`, namespace agentic-platform) correlates request
`7fe2f757-b738-958e-9d78-d731ec2506e0` at2026-11-29T16:05:41.506Z with:
`current transaction is aborted, commands ignored until end of transaction block`.
The bundle-source poll logged the same error against this installation repeatedly.
No database connection reset or platform deployment was required.

The new bundle wanted to create two script automations already provisioned in DEV:

| Bundle key | Original resource ID |
|---|---|
| pipeline-native-broker-1474663859-v10 | aut_26639c7287a14e78af95ea8b441580c5 |
| pipeline-epic-service-recovery-v1 | aut_303b09de641543e1b9904e7f90a947c9 |

Both were paused, unclaimed, unused (zero runs), and their code/target digests matched
the service profile. Temporarily moving only these two names out of the way made
sync succeed on the identical source. A finally block restored their canonical
names and verified their exact original binding digests. The pending plan was then
replanned with explicit claims of the original IDs. This is strong isolation of the
name-conflict trigger; no duplicate resources or controller overrides were made.

The deployed platform source at a87591eb334501de88962fb38fe3844dc9fdb8da explains
the secondary error: `installations/plan/outside.rs` catches refusal of a rehearsal
writer and proceeds on the same transaction. A duplicate-name write can abort that
transaction; a later statement reports SQL25P02. Per-write savepoints/rollback in
the platform's rehearsal would preserve the original refusal. That upstream bug
is documented here; the platform's code was not changed or deployed in this task.

The accepted plan SHA256 was
`cc30bfef2d6b7c90baad427926bc4473ab8fb7375e25dfd82e94f5118d228a6c`:
claim2 original helpers, update controller/investigate code, record installation.
All requirements ready, no open choices/refusals. Controller and investigate are v5.
All managed code files exactly match the bundle; original helper pins still match.
A normal sync after adoption succeeds with only an installation bookkeeping operation.

Do not repeat the temporary rename on used or bundle-owned resources. It was a
one-time adoption of these two unused objects; future sync uses their existing rows.
Private operation/plan receipts are under.local/dev-sync-*. No credential values
were read, no automation schedule resumed, no main merge or product pilot started.
