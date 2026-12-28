---
title: "UC-004: Ограничить доступ проектом"
doc_kind: use_case
doc_function: canonical
purpose: "Показывать звонок только участникам его проекта и владельцу архива."
derived_from:
  - ../../README.md
status: active
audience: humans_and_agents
must_not_define: [implementation_sequence, architecture_decision, feature_level_test_matrix, bdd_example_inventory]
---

# UC-004 · Ограничить доступ проектом

## Goal

Показывать звонок только участникам его проекта и владельцу архива.

## Primary Actor

Владелец архива.

## Trigger

Запись отнесена к проекту.

## Preconditions

Есть два проекта с разными участниками. Владелец управляет доступом.

## Main Flow

1. Владелец сохраняет звонок в первом проекте. Его участник открывает карточку.
2. Участник второго проекта не видит звонок в списке, поиске, истории или по прямой ссылке.

## Alternate Flows / Exceptions

- `ALT-01` Владелец переносит звонок во второй проект. Доступ переходит вместе с ним.
- `EX-01` Участник первого проекта не может самостоятельно передать звонок во второй.

## Postconditions

После переноса старый доступ прекращается.

## Business Rules

- `BR-01` Прямая ссылка не даёт дополнительных прав.

## Traceability

[Обзор продукта](../../README.md) · [Проверка `test_uc_004_access`](../../tests/test_use_cases.py)
