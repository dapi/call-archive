# Сценарии Call Archive

Формат основан на [Use Case Flow из dapi/memory-bank](https://github.com/dapi/memory-bank/blob/main/template/memory-bank/flows/use-case.md).
Каждый документ описывает наблюдаемое поведение. Конкретные примеры и проверки находятся в тестах.

| Сценарий | Исполняемая проверка |
| --- | --- |
| [UC-001 · Сохранить звонок без дублей](UC-001-import.md) | [`test_uc_001_import`](../../tests/test_use_cases.py) |
| [UC-002 · Найти решение и проверить цитату](UC-002-search.md) | [`test_uc_002_search`](../../tests/test_use_cases.py) |
| [UC-003 · Исправить расшифровку и сохранить старую ссылку](UC-003-versions.md) | [`test_uc_003_versions`](../../tests/test_use_cases.py) |
| [UC-004 · Ограничить доступ проектом](UC-004-access.md) | [`test_uc_004_access`](../../tests/test_use_cases.py) |
| [UC-005 · Не потерять правку коллеги](UC-005-edit.md) | [`test_uc_005_edit`](../../tests/test_use_cases.py) |
| [UC-006 · Объединить записи одной встречи](UC-006-merge.md) | [`test_uc_006_merge`](../../tests/test_use_cases.py) |

[Как запустить проверки](../../README.md#checks)
