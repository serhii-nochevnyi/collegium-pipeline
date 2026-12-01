# Live DEV review gates and single-start acceptance

Use a separate paused three-automation bundle in the existing DEV service project,
with the existing approved worker pins. Create an isolated GitHub service base from
the published pipeline source and a deterministic external `service-review` Actions
workflow. This is a synthetic review-provider fixture; independent model plan/code
review and repository quality remain real and mandatory. No pdf-review is invoked.

The first bounded task intentionally declares the service gate withheld. Its PR
must have green quality/red review, blocked delivery, zero repair workers and no
extra publication. The second independent task declares the service gate ready.
One manual start must reach reviewed green PR using only native worker results,
without candidate imports, operator fixes, resumes or ticks. Missing/pending external
checks must wait within the existing CI deadline; completed failures block without
code repair. Missing checks never become success. Keep historical profiles frozen.

Package/source tests and CI precede installation; show and apply the exact DEV plan.
Record each root/native run, workers, revision-bound reviews, commit/PR counts and
Actions evidence. Leave the green PR open, close the red service probe after evidence,
perform no merge/Jira writes/effort tests, and keep every automation paused.
