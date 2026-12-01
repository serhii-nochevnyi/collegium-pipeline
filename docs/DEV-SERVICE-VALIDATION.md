# DEV service validation before independent review

New ticket service runs may explicitly select `--profile service-quality` on the
main DEV or isolated review-gates controller. Historical default/working profiles
remain unchanged and retain their admission and recovery digests.

The installed `controller/service-quality-settings.json` uses the repository's
locked tooling in this order:

1. `uv run --locked ruff check src scripts tests`
2. `uv run --locked ruff format --check src scripts tests`
3. `uv run --locked python -m unittest discover -s tests -v`

Validation does not auto-fix source. Nonzero checks enter the existing bounded
fixer loop before code review. A repaired head requires fresh validation before
independent review and real CI. The legacy deliberate-red-CI `service_test`
contract belongs only to its unchanged historical profile; the new profile tests
local quality gates instead. Token, job, repair, path and broker limits stay pinned.

```sh
python -m collegium_pipeline.operator start --lane ticket \
  --profile service-quality \
  --config .github/lap/collegium-pipeline-dev/controller/service-quality-settings.json \
  --input service-task.json --receipt service-quality-start.json
```

For the isolated review-gates controller, use its bundle folder's generated
`controller/service-quality-settings.json`. It still requires its synthetic
external check; this profile neither invokes nor approves pdf-review. Selection
is ticket-only and only installed DEV profiles for this repository are generated.
Live validation evidence and the delivery PR are recorded separately after the
service run. All automations remain paused; manual commands never resume schedules.


## Working ticket delivery

The main bundle also packages `working-quality` for new working ticket runs.
It inherits the existing working path ceiling, broker, workers and budgets;
only validation commands change. Historical `working` admissions remain registered.
The profile is explicitly selected and ticket-only; graph approval/export and epic
operations retain their existing working profiles.

```sh
python -m collegium_pipeline.operator start --lane ticket \
  --profile working-quality \
  --config .github/lap/collegium-pipeline-dev/controller/working-quality-settings.json \
  --input task.json --receipt working-quality-start.json
```

This addition requires its own reviewed source release before installation. It
is not activated merely by creating a source PR; DEV may continue following main.
