# Investigation recovery cut review

Inline review of investigation_cloud.py, investigations.py, recovery.py and their
callers/tests against the task baseline saved under .local/inv-recovery-before.
No additional agent delegation. Existing unrelated workspace changes preserved.

No blocking finding in the scoped change. Explicit live=true and disabled-at-rest
config are required; source identity, research stage, assessment, pause and absence
of earlier research jobs guard the fixed diagnostic. Normal ticks have no wrapper.
The wrapper makes exactly the original native calls and withholds only the second
successful prompt response. It neither retries nor suppresses a failed request.
WriteAhead still signs the original pending prompt before its external effect.
Expired hold fails with unknown outcome; cancellation discards the attempt snapshot.
Normal restore validates closed first-attempt origin and checkpoint/config digests,
then joins the exact stored request, named session and native trace/turn. A repeated
cut cannot pass after restoration. Receipt metadata contains no source bodies/key.

47 investigation and 23 recovery tests passed. Native validation, real interval
overlap, restoration and final CI/install are pending; no live success claimed yet.
# Storage retention follow-up

Live store chunk14 failed state_not_saved: the upload endpoint returned413
state_too_large (5 MB), despite automation state_bytes=52428800. Controller18 failed
its final checkpoint before starting review; six paid sessions remain known. No reset.

Fix prunes only unreadable generations at begin, retaining confirmed head and incoming
upload. Head, partial upload, abandonment, digest validation, owner and HMAC semantics
are unchanged. A scaled byte-quota test now covers four generations and fails the old
three-generation peak. An interrupted upload preserves the last readable head.

To resume frozen admissions, compatibility accepts only exact reviewed source914619ee…
under old sourceb05eae08… after reconstructing the exact legacy body/hash. Every other
binding byte remains pinned. Tests reject code additions, changed owners, permissions,
targets, triggers and statuses. Explicit current pins also remain supported. This is
a narrowly reviewed code compatibility rule, not arbitrary drift acceptance or a
configuration digest rewrite. Installed exact-file audit remains mandatory.

26 recovery tests pass. Full bundle checks, publication, plan/apply and native same-run
resumption remain pending. Transport quota beyond this service remains a visible bound;
do not claim support for the configured maximum snapshot size on the live endpoint.
