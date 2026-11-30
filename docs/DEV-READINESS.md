# Готовність DEV-конвеєра — 30 листопада 2026

## Наступний пілот: PDF-16316 — перевірено, start не запущено

[Перевірка QA-пілота](DEV-PDF-16316-READINESS.md): залежність від PDF-16315
виконана, GitHub App має read/contributor до `pdffiller/qa-pdffiller-tests`,
визначено шість точних дозволених шляхів. Потрібні npm-доступ DEV-воркерів
до приватного Artifactory та окремі QA-прив’язки контролера/брокера. Поточний
MCP-профіль залишається обмеженим PDF-16315. Усі 22 автоматизації paused;
нових сесій, комітів, PR або merge ця перевірка не створила.

## Automatic recovery update — 30 November 2026

[Automatic recovery](DEV-AUTOMATIC-RECOVERY.md) is now installed and live-verified:
one start survived three controller process crashes and local cache losses, then
reached green PR21 with five sessions, one commit and one PR. Main/MCP controllers
are v28/v7; control v3. All 22 DEV automations remain paused. Physical executor
loss is contract-tested only. Earlier limitations and PR357-open observations
below describe the preceding acceptance snapshot. Final audit observed PR357
merged externally by serhii-nochevnyi at 18:09 Kyiv; this task did not merge it.


## Поточний результат: керування під час довгого start

[Status/cancel/drain наживо](DEV-LIVE-CONTROL.md) працюють через окремі paused
control-автоматизації, без черги довгого контролера. Встановлено основний v27 /
MCP v6 та control v2. Два активні службові воркери: cancel підтверджено фактичним
interrupt, drain — природним завершенням і утриманням ресурсів до цього моменту.
Запити керування повернулися за1,5–1,7с; прийняття запиту відділене від застосування.
Усі18+4 DEV-автоматизації paused; PR357 незмінений і не злитий, обидві main незмінні.
Наведене нижче обмеження черги у первинній версії one-start є історичним.

## Поточний результат: один start → зелений PR

[Живий службовий сценарій](DEV-SINGLE-START.md): один ручний запуск установленого
контролера сам пройшов усі етапи до відкритого зеленого PR20 за 6 хв 56 с, без
зовнішніх tick/resume/finalize. П’ять сесій, незалежні перевірки, лише один тестовий
файл. Фінальні контролери DEV v26 / MCP v5 встановлено; усі 17+3 автоматизації
paused. PR357 відкритий і не змінений, обидві main незмінні.

Поточна реалізація — один довгий native run. Status/cancel/drain тієї самої
автоматизації стають у чергу; прогрес читається з native run. Epic/investigate
start залишаються intake-only; наведені нижче попередні описи ticket start
відображають історичні версії, для постановки без виконання тепер є prepare.

## Оновлення: активні воркери перевірені (v24)

[Чотири живі cancel/drain сценарії](DEV-ACTIVE-SHUTDOWN.md) завершено:
6 унікальних воркерів, фактичне переривання для cancel, природне завершення
для drain, утримання/звільнення ресурсів, паралельні A/B без запуску C.
Повторний start зберігає ID й токени без нових етапів. Базовий DEV-конвеєр
готовий до вибору обмеженого ручного пілота; тут його не вибирали.
14DEV/27PROD paused, effort не тестували. Нижче — попередня історія перевірки.

## Поточне доповнення: cancel/drain (2026-11-30)

[Ручна зупинка тікета й епіка](DEV-CANCEL-DRAIN.md) реалізована в DEV bundle.
Чотири queued службові випадки перевірено 20 native запусками: повторні команди,
status і повторний intake зберігають root/child ID й закритий admission.
Активне переривання та settlement перевірено контрактними тестами; живих
оплачуваних переривань тут немає. Зараз 11 managed code sets,14 DEV і27 PROD
автоматизацій paused; приватні pins і PROD runtime збережені. Нуль нових
платних ходів/задач Jira/delivery PR, effort не тестується, пілот не обраний.
Остаточна версія/докази — reports/dev-cancel-drain-verification.json.

Нижче збережено історію попередніх етапів із їхніми тодішніми лічильниками.

Базові службові сценарії, робочий профіль і ручне керування перевірено.
Встановлені контролер та investigate v21, runtime із
commit 18c0902193a20b43133ccb33e72b1cfb96e811e8.
[CI зелений: 399 тестів й Ruff](https://github.com/serhii-nochevnyi/collegium-pipeline/actions/runs/46412585581).
DEV bundle керує одинадцятьма автоматизаціями; всього у проєкті 14, усі paused.
Документаційні source-оновлення після цього commit не змінюють runtime.

Jira export затвердженого графа перевірено наживо: SNTEST1-250 (Epic), SNTEST1-251 (A), SNTEST1-252 (B), один зв’язок A blocks B. Окремий повтор повернув ті самі ID; Jira підтвердила відсутність дублів. Деталі: [DEV-JIRA-EXPORT.md](DEV-JIRA-EXPORT.md).

Фінальний службовий PR епіка також перевірено: [PR19](https://github.com/serhii-nochevnyi/collegium-pipeline/pull/19), власний CI зелений, `ready_for_acceptance`; PR відкритий без merge. [Доказ](DEV-EPIC-FINAL-PR.md).

| Сценарій | Перевірений результат |
|---|---|
| Одиночне службове завдання | Збережений попередній живий PR9: червоний CI → виправлення → зелений CI, ready_for_acceptance |
| Епік A/B → C | [Working-профіль: PR17/16/18](DEV-WORKING-EPIC.md), A/B паралельно, C після обох прийнятих merge; усі дочірні та інтеграційний CI зелені, ready_for_acceptance; merge лише в ізольовану службову базу |
| Investigate/MCP | Збережений ready_for_decision з Git, AK DEV та Jira SHARED, доказами й незалежною перевіркою |
| Живий тікет working | [PR14](https://github.com/serhii-nochevnyi/collegium-pipeline/pull/14): фактичний червоний CI → один fixer → повна валідація/review → зелений CI, ready_for_acceptance; вісім окремих сесій |
| Робочий профіль | Встановлено окремий working із GitHub-брокером; живий запис документації в наявну гілку PR1 підтверджено |
| Ручні start/status/pause/resume | Одиночний тікет, епік і investigate пройшли через встановлені автоматизації; локальний контролер не виконувався |
| Повторний start | Ті самі ticket/epic root IDs і три дочірні IDs; investigate повернув існуючий результат із тими самими сімома сесіями |
| Jira intake | Живий preview одиночного тікета успішний. Епік прочитано з вісьмома дітьми, зупинено через відсутні вимоги одного тікета; повертається конкретний код валідації |

Ручний start зберігає незмінний snapshot і контрольну точку та повертає queued.
Resume змінює паузу конкретного завдання. Вони не запускають агентів і не вмикають
розклади; оплачуване виконання потребує окремої явної операції та увімкнених
дозволів. Нинішні перемикачі execution/broker залишені false. Нові службові
queued ticket/epic залишені paused; готовий investigate збережено без повторних
модельних ходів. У перевірці ручних команд — нуль нових оплачуваних ходів; окремі службові
сценарії виконання й використання моделей описано у звітах нижче.

Jira mapping: спільний pdffiller.atlassian.net; immutable issue id для ідентичності,
summary для заголовка, description для вимог, parent для дітей. Epic type10000,
Blocks10000 inward, Depends10400 outward; напрямки й пагінація покриті тестами.
Типи/напрямки взято з раніше перевірених метаданих того самого спільного сайту;
DEV-підключення, доступ до cloud, getJiraIssue/search і нормалізацію перевірено
живими читаннями. Читання завершених історичних задач було лише preview.
Jira admission, зміни Jira та виконання продуктової задачі не здійснювались.
Позитивний DAG A/B→C підтверджено службовими даними; повний живий Jira-епік до PR
відкладений разом із пілотом. Приватні Jira вимоги й ключі прикладів у звіт не
включені.

Залишаються явні обмеження:

- Робочий профіль вибирається явно через --profile working для тікета або епіка.
  Дозволені src/collegium_pipeline/, tests/, docs/, README.md, pyproject.toml, uv.lock
  у serhii-nochevnyi/collegium-pipeline. Окремий GitHub App broker має Contributor;
  його leased commit перевірено живим оновленням документації у PR1 (6acae52).
  Main, workflows, config, scripts та .env не входять у дозволені зміни.
  Службовий профіль з tests/test_live_service.py й чотири старі файли налаштувань
  збережені. Робоче виконання вимкнено до явної активації та вибору задачі.
- Поточна перевірка Grafana DEV повертає mcp_authorization_required;
  project pin Langfuse DEV — mcp_connection_not_usable. Для них потрібні робочі
  DEV-підключення та перевірене оновлення прив’язок. Підтверджений каталог
  investigate містить AK DEV і Jira SHARED; джерела PROD не підставлялись.
- Пілот не вибрано. Effort прийнятий як робочий і повторно не тестувався;
  поглиблені крайові сценарії залишаються наступною ітерацією.

Усі 13 автоматизацій DEV і 27 PROD залишаються paused. 18 приватних worker
прив'язок у кожному середовищі збережені; PROD runtime незмінний. Main не змінено,
[PR1](https://github.com/serhii-nochevnyi/collegium-pipeline/pull/1) відкритий.
Пункти5–9 базового roadmap закрито, робочий профіль підготовлено. Вибір пілота
й активацію виконання відкладено до окремої вказівки власника.

[Команди ручного керування](DEV-MANUAL-OPERATOR.md),
[живий епік](DEV-EPIC-BASIC.md), [MCP investigate](DEV-MCP-LIVE.md).
Локальний машинний доказ: reports/dev-manual-readiness-verification.json;
повні приватні native receipts збережено у .local/dev-manual-*.

[Робочий профіль і GitHub-брокер](DEV-WORKING-PROFILE.md),
локальні докази: reports/dev-working-profile-verification.json.

[Живий working-сценарій із доказами](DEV-WORKING-LIVE.md): 2 коміти, 1 PR,
1 виправлення, 848169 спостережених токенів. Обмежений службовий overlay виконує
лише фіксований тікет; звичайні робочі перемикачі залишилися false.

[Живий working-епік A/B→C](DEV-WORKING-EPIC.md): три дочірні PR та коміти,
1.931 с реального перекриття implementation A/B,
C на базі обох merged-залежностей. Три зелені дочірні CI та зелена спільна
інтеграція з незалежним review. Межі validator виправлено без зміни кандидата:
один rejected receipt збережено й враховано, повторено лише validation A.
Окремий підписаний службовий adapter залишає звичайний working broker без merge.
Машинний доказ: reports/dev-working-epic-verification.json.

## Звірка із загальним планом

[Матриця A01–A20 і всіх шести implementation slices](DEV-PLAN-ACCEPTANCE.md)
фіксує межу готовності: **базовий DEV-контур перевірено й залишено paused**.
Повна продуктова специфікація має відкриті вимоги: Jira workflow projection,
продуктова конфігурація фінального PR епіка, публічне cancel/drain, multi-writer database/webhook semantics і частину
операційних політик. Вони не позначені виконаними службовими тестами. Пілот та
активація залишаються окремими рішеннями власника.

У попередній базовій звірці закрито прогалини керування: штатні preflight для робочої
ланки, Jira/епіка й investigate, mcp-preflight та evidence, а також PR/head/CI і
компактні quality verdicts у статусі тікета. CLI розпізнає структуровані native
результати; успішний процес без результату не означає успішної перевірки клієнта.

12 живих read-only native запусків, зокрема перевірки через встановлений v15,
підтвердили контрольний ключ,18 worker pins, App broker, Jira,2 MCP-джерела та9
схем інструментів. Результат investigate з тими самими7 сесіями, proposal і
доказами збережений; source freshness повертається окремо. Службові queued
тікет та епік залишилися paused. У базовій звірці v15:0 нових admissions,0 платних
ходів,0 Jira-записів, без нової effort/аварійної кампанії.

Поточні head і зелені CI PR14/16/17/18 та спільної інтеграції звірено читаннями
GitHub; main незмінний, probe PR15 закритий без merge. Всі10 керованих code sets
відповідають bundle, звичайні working settings/broker pin і18 приватних прив’язок
кожного середовища збережені. Усі13 DEV і27 PROD автоматизацій paused, PROD
runtime незмінний. Машинний доказ: reports/dev-plan-acceptance-verification.json.

## Підтвердження investigate → delivery

[Живий службовий сценарій](DEV-DECISION-HANDOFF.md) завершено на v16: перевірена
пропозиція Git-only investigate отримала явний operator decision, підписаний
receipt передано в normal working delivery. Створено службовий епік
10a4d370-7f01-4072-83a1-519b9e3e87c4 із двома тікетами A→B, queued і paused.
Повторне підтвердження повернуло той самий receipt; повторний import — ті самі
root/child IDs та provenance. Сім початкових сесій і1089849 токенів збережені;
платні етапи, Jira-записи, виконання delivery та пілот не запускалися.

Контролер перевіряє server-owned started_by=person/manual/attempt, точні digest
пропозиції/графа/політики та незалежний review. Це application decision, який не
змінює platform Inbox/access approvals. Звичайні working flags залишаються false,
усі13 DEV/27 PROD автоматизацій paused. Машинний доказ:
reports/dev-decision-handoff-verification.json. Jira export цього затвердженого
графа згодом закрито службовим сценарієм v20: [доказ](DEV-JIRA-EXPORT.md).


## Перший реальний пілот PDF-16315

[Пілот](DEV-MCP-PILOT.md) завершено до відкритого [PR357](https://github.com/pdffiller/pdffiller-mcp/pull/357) із зеленим CI та незалежним рев’ю. Окремий DEV-проєкт `pdffiller-mcp-dev` використовує shared LiteLLM; bundle встановлено. Всі автоматизації paused. Merge, публікація ADR у main, fresh-main перевірка та Jira Done залишаються окремою незавершеною межею прийняття.
