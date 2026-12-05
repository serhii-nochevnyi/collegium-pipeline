# Ручні cancel/drain на DEV

## Оновлення: активні воркери перевірені (v24)

[Чотири живі cancel/drain сценарії](DEV-ACTIVE-SHUTDOWN.md) завершено:
6 унікальних воркерів, фактичне переривання для cancel, природне завершення
для drain, утримання/звільнення ресурсів, паралельні A/B без запуску C.
Повторний start зберігає ID й токени без нових етапів. Базовий DEV-конвеєр
готовий до вибору обмеженого ручного пілота; тут його не вибирали.
14DEV/27PROD paused, effort не тестували. Нижче — попередня історія перевірки.

Реалізовано штатні команди для тікета та епіка через встановлений bundle.
`cancel` назавжди закриває нові етапи й просить перервати підтверджений власний
активний хід. `drain` закриває нові етапи й чекає завершення поточних ходів.
Обидві команди охоплюють усіх дітей епіка. Resume після них відхиляється.

Підтвердження interrupt не вважається завершенням роботи: ресурс залишається
зайнятим до підтвердженого terminal turn. Невизначені зовнішні дії теж утримують
ресурси. Пізні результати не приймаються; витрати зберігаються без повторного
нарахування. Облік дитини й епіка записується разом перед наступним зовнішнім
перериванням. Зведений статус враховує незавершені роботи всіх дітей.

## Жива службова перевірка

У встановленому контролері v22 виконано 20 успішних ручних native запусків:
start, команда зупинки, повтор команди, status і повторне подання початкових
даних для кожного випадку. Останнє повертає завершений canonical run, не створює
нове завдання. Епік зберігає залежності A/B → C й початкові ID всіх дітей.

| Сценарій | Canonical root | Стан |
|---|---|---|
| Тікет cancel | 6afd12f9-8e3c-4e8e-b7d8-1afeb95c8e91 | cancelled |
| Тікет drain | 0de520fa-1d40-4d7b-8f1c-c8cefd62b2fe | drained |
| Епік cancel | 411cdd66-cf2d-4d9c-abe2-7675b081d95a | cancelled, усі діти cancelled |
| Епік drain | 27811894-f673-4a4c-a172-686a8cd3529e | drained, усі діти drained |

Це перевірка черги: нові оплачувані ходи, Jira-задачі й delivery PR не запускалися.
Активні ходи, interrupt, утримання ресурсів до terminal observation, discard пізніх
результатів і одноразовий облік перевірено детермінованими контрактними тестами;
живе переривання оплачуваного ходу тут не сертифіковано. Поглиблену аварійну
кампанію відкладено. Базові public controls закрито, повний SPEC — ні.

Фінальне уточнення обліку та агрегування встановлено як v23. Чотири додаткові
успішні повтори з v23 зберегли ті самі результати й ID (загалом24 native runs).
Runtime source86425b0e335e243176b7f8f67b5aaa29eb59aa5f,
CI46423106624 GREEN404/Ruff. План установки
7aa287c30af6cd58c0bc8cad630eaad2631262963df62a4b2be2652d60787109.
Остаточні встановлені прив’язки й повтори наведені в локальному машинному звіті
reports/dev-cancel-drain-verification.json та .local/dev-cancel-drain-final-*.
Код перевірено 404 тестами й Ruff. Автоматизації: 14 DEV / 27 PROD paused;
18 приватних worker pins кожного середовища збережені. PROD runtime, main і
раніше прийняті службові результати не змінюються. Effort не тестується, пілот
не вибирається. Команди: [manual operator](DEV-MANUAL-OPERATOR.md).

### Created session with no first prompt

Shutdown verifies the original worker request with GET-only recovery and retains
its actual session/turn identity before interruption or settlement. An existing
session with a positively recorded prompt refusal can be drained without a new
prompt. Empty runtime history alone does not release an aggregate claim. A session
with no first prompt attempt uses the authenticated shutdown fence and an immutable
permanent-absence barrier. Authority independently rejects any first-prompt claim
or uncertain attempt; the local pending intent clears only after the actual absence
ACK. Zero prompt tokens never imply a billed-cost assertion. Frozen profile registries are forwarded by
ticket and epic controls for historical jobs.

### Recovering an interrupted shutdown

Each shutdown checkpoints its current owner, phase and earlier owner results.
An epic uses its own checkpoint scope even while interrupting a child worker.
Recovery resumes from that phase, retaining completed child accounting. A
continuation's usage must belong to its own correlated execution; a prior turn's
idle event cannot settle it.

Warm recovery verifies committed prefixes of settlement on disposable databases
and artifacts, using GET-only native observations and a full-journal comparison.
It handles process loss before/during the final checkpoint and after an atomic
worker settlement without requiring a Python exception marker. The live journal
is not normalized or reset. Recovered launch timestamps are incidental only after
the exact original intent, session and turn have been independently verified.

The local signed-source fixture checks these process cuts, a lost turn together
with checkpoint failure, and epic child interruption together with final failure.
Readonly repeats preserve state; normal retries do not add session/prompt calls
or worker settlement events. Modified run state is refused. These are local SDK
and native-metadata fixtures, not installed DEV or shared-ledger acceptance.

### Shared reservation settlement

Manual shutdown progresses accounting while workers are still locally pending.
Once every submitted job is settled, it sends the original root-close command and
waits for its native ACK. Status reports `root_closed` only for that acknowledged
close; ordinary green-PR accounting retains its reservation for authorized repair.
Direct cancel/drain commands take one bounded accounting step per invocation.
A prepared job without a submission still reports `prepared_job_requires_reconciliation`;
this separate pre-dispatch retirement path remains to be implemented.

A local real-SDK service fixture verifies one manual shutdown from a created session
with no prompt-attempt event through absence ACK and root-close ACK. The committed
authority snapshot contains an absent job with zero prompt tokens and a closed root.
Repeating it sends no new authority command, session or prompt. A final-checkpoint
cut after absence ACK is recognized by read-only prefix replay and then resumed
without duplicate settlement. This proves local protocol behavior, not installed
DEV acceptance or every possible interruption boundary.
