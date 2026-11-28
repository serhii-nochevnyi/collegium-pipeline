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
