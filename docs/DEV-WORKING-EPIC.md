# DEV working: живий епік A/B → C — 30 листопада 2026

Службовий епік завершено у встановленому bundle Collegium DEV:
`ready_for_acceptance`, `delivered=false`. Контролер виконувався віддалено;
локальний supervisor лише запускав/спостерігав нативні операції та передавав
підписані запити інтеграції. Root: `8049688e-6092-4335-89fa-b9caa657d3ad`.

| Тікет | PR | Перевірений head | Actions |
|---|---|---|---|
| A | [PR №17](https://github.com/serhii-nochevnyi/collegium-pipeline/pull/17) | `f8953df55ffe320ef86d74bd37afb34caea10b31` | [зелений CI](https://github.com/serhii-nochevnyi/collegium-pipeline/actions/runs/46385928726/job/141736116274) |
| B | [PR №16](https://github.com/serhii-nochevnyi/collegium-pipeline/pull/16) | `58e73cf1bddbd04bc968f3f89c9f6ece15fec511` | [зелений CI](https://github.com/serhii-nochevnyi/collegium-pipeline/actions/runs/46385639730/job/141735155105) |
| C | [PR №18](https://github.com/serhii-nochevnyi/collegium-pipeline/pull/18) | `f3c5fb7638a7ac037c04891fbdb8e08067f494e2` | [зелений CI](https://github.com/serhii-nochevnyi/collegium-pipeline/actions/runs/46389351751/job/141747620290) |

A та B працювали незалежно. Фактичне перекриття початкових модельних ходів —
**33.598 с**, а implementation-ходів —
**1.931 с**, без штучного hold. Обидва PR отримали
валідацію, незалежний review і зелений CI до першого merge. Після цього вони
інтегровані в ізольовану службову базу; C запущено лише після обох завершених merge.
База C: `65c4fa1c406606fb1050f5d6d9a4cf5f9921deb4`. Це перевірено за часом нативних merge-операцій
і запуску C, а також за вмістом його бази.

Кожен із трьох дочірніх PR пройшов перевірки й інтеграцію в службову базу.
Спільний результат: `008aa0061aa01cd3595001b55c8542571ad108f1`,
[зелений інтеграційний CI](https://github.com/serhii-nochevnyi/collegium-pipeline/actions/runs/46389628443/job/141748526293), окрема валідація й незалежний
review. Три очікувані fixture-файли звірені з деревом Git. У журналі рівно
три receipts створення комітів і три receipts створення дочірніх PR.

Використано worker bindings, команди валідації та дозволені шляхи звичайного
working-профілю: `src/collegium_pipeline/`, `tests/`, `docs/`, `README.md`,
`pyproject.toml`, `uv.lock`. Для цього фіксованого службового графа застосовано
окремий підписаний adapter і checkpoint store. Він дозволяє лише точні fixture
зміни та прийняті merge в `collegium/a54c10dd-7747-4f77-a736-9223edeaa17f`. Звичайний main-target working broker
не отримав merge-повноважень; його налаштування та pin збережені.

Під час основного сценарію виправлено межі валідаційного етапу. Перший validator A
виконав 379 налаштованих тестів з exit0, але повернув fail, вимагаючи майбутній
PR CI та інші команди з загального плану. Контролер відхилив суперечливий результат.
У packet явно визначено: validator оцінює налаштовані команди; review, PR і Actions
залишаються окремими обов’язковими воротами. Після встановлення v14 повторено
лише валідацію того самого head A; вимоги, команди, кандидат і GitHub-об’єкти
збережені. Початковий відхилений receipt і його 73571 токен збережено та враховано.

Разом 18 різних worker-сесій: 17 прийнятих,
один відхилений validator. Спостережене сумарне використання —
1950673 токенів, включно з відхиленим результатом та фінальною
інтеграцією. Окремих effort/аварійних кампаній або повтору всього епіка не було.
Runtime source: `4db24519e3f4482c7476518378f5e12d57d1d1f6`, controller/investigate v14;
[CI коду контролера: 382 тести та Ruff](https://github.com/serhii-nochevnyi/collegium-pipeline/actions/runs/46384959299).

Усі 13 DEV і 27 PROD автоматизацій залишаються **paused**. 18 приватних worker
прив’язок кожного середовища збережені; PROD runtime не змінено. `main` лишився
`dbe5e20955dee07fab2a7bc9ab93aa0bcd1b0451`. Службовий [probe PR №15](https://github.com/serhii-nochevnyi/collegium-pipeline/pull/15) закрито без merge.
Звичайні execution/broker перемикачі working-профілю залишаються false.
Пілот, Jira writes і продуктовий merge не виконувались.

Машинний доказ: `reports/dev-working-epic-verification.json`. Приватні нативні
журнали, початковий rejected receipt і acknowledgments — `.local/dev-working-epic-*`.
[Загальна готовність DEV](DEV-READINESS.md),
[профіль і дозволені шляхи](DEV-WORKING-PROFILE.md).
