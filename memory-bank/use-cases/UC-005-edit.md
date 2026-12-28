---
title: "UC-005: Не потерять правку коллеги"
doc_kind: use_case
doc_function: canonical
purpose: "Сохранить согласованную сводку при одновременной работе."
derived_from:
  - ../../README.md
status: active
audience: humans_and_agents
must_not_define: [implementation_sequence, architecture_decision, feature_level_test_matrix, bdd_example_inventory]
---

# UC-005 · Не потерять правку коллеги

## Goal

Сохранить согласованную сводку при одновременной работе.

## Primary Actor

Редактор.

## Trigger

Два редактора открыли одну редакцию карточки.

## Preconditions

Есть право редактирования. Известна текущая ревизия.

## Main Flow

1. Первый редактор меняет сводку и получает новую ревизию.
2. В истории появляется одна новая запись.

## Alternate Flows / Exceptions

- `ALT-01` Второй редактор заново открывает карточку и видит сохранённую сводку.
- `EX-01` Если он отправляет прежнюю ревизию, архив сообщает о конфликте.

## Postconditions

Первая правка сохранена. Отклонённая правка не попадает в историю.

## Business Rules

- `BR-01` Каждая успешная правка увеличивает ревизию на единицу.

## Traceability

[Обзор продукта](../../README.md) · [Проверка `test_uc_005_edit`](../../tests/test_use_cases.py)
