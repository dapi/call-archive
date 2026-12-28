---
title: "UC-002: Найти решение и проверить цитату"
doc_kind: use_case
doc_function: canonical
purpose: "Получить текст решения вместе со ссылкой на первоисточник."
derived_from:
  - ../../README.md
status: active
audience: humans_and_agents
must_not_define: [implementation_sequence, architecture_decision, feature_level_test_matrix, bdd_example_inventory]
---

# UC-002 · Найти решение и проверить цитату

## Goal

Получить текст решения вместе со ссылкой на первоисточник.

## Primary Actor

Участник проекта.

## Trigger

Нужно вспомнить согласованный срок поставки.

## Preconditions

В архиве есть встречи с похожими формулировками из разных источников.

## Main Flow

1. Участник ищет по словам и указывает проект и источник.
2. Открывает ссылку из результата и сверяет версию и текст фрагмента.

## Alternate Flows / Exceptions

- `ALT-01` Если за выбранный период встреч не было, выдача пуста.
- `EX-01` Запрос из одних пробелов отклоняется.

## Postconditions

Цитату можно воспроизвести по ссылке. Поиск не меняет встречу.

## Business Rules

- `BR-01` Результат соответствует фильтрам и ссылается на конкретную версию и строки.

## Traceability

[Обзор продукта](../../README.md) · [Проверка `test_uc_002_search`](../../tests/test_use_cases.py)
