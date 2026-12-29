<img src="docs/mark.svg" width="72" alt="Логотип Call Archive">

# Call Archive

[Сайт проекта](https://call-archive.pismenny.ru) · [MIT](LICENSE) · [CI](https://github.com/dapi/call-archive/actions)

Свой архив встреч с поиском по расшифровкам. Например, спросите ассистента, когда команда договорилась о запуске. Через MCP он найдёт фрагмент, откроет нужную версию и покажет строки для проверки.

![Пример поиска по вымышленной встрече](docs/cover.png)

## Семь источников, один архив

<picture>
  <source media="(max-width: 700px)" srcset="docs/flow-mobile.png">
  <img src="docs/flow.png" alt="Записи из Zoom, Krisp, MyMeet, Telegram, Диктофона Apple, выгрузок YouTube и локальных файлов поступают в Call Archive. AI-агенты через MCP задают вопросы и получают цитаты со ссылками на встречи.">
</picture>

## Архитектура

```mermaid
flowchart LR
  A[Импорт] --> B[FastAPI]
  C[MCP-клиент] --> D[stdio] --> B
  B --> E[(PostgreSQL + pgvector)]
  B --> F[(S3 с версиями)]
  B -.-> G[ASR и эмбеддинги]
```

- **PostgreSQL** хранит карточки, версии текста, сводки, индекс, права на уровне проектов через привязки записей и историю правок. Профили доступа задаёт оператор через `IDENTITIES`.
- **S3** хранит аудио, видео и превью. API проверяет доступ к звонку и читает конкретную версию объекта.
- **Поиск** работает по словам сразу. Для семантического поиска нужен совместимый с Jina endpoint `JINA_URL` на 1024 измерения, для распознавания — `ASR_URL`. Эти сервисы получают текст или аудио, подключайте только доверенные адреса.
- **Импорт** принимает текст и вложения через `import_call`. Семь [модулей загрузки](loaders/) используют одну команду и запускаются отдельно от сервера.

<a id="start"></a>
## Запуск

Нужны Docker Compose v2 с поддержкой `--wait`, OpenSSL и Python 3 для проверки. В новом локальном окружении выполните в Bash:

```bash
git clone https://github.com/dapi/call-archive.git
cd call-archive
export DB_PASSWORD=$(openssl rand -hex 32)
export STORAGE_PASSWORD=$(openssl rand -hex 32)
export CALL_ARCHIVE_TOKEN=$(openssl rand -hex 32)
docker compose up --build --wait
python3 compose/smoke.py
```

Проверка добавит одну вымышленную встречу. Повторный запуск с тем же ключом не создаёт дубликат. API слушает `127.0.0.1:8080`. Порт меняется через `ARCHIVE_PORT`. База и S3 доступны только внутри сети Compose.

Для постоянного архива заранее сохраните три значения в менеджере секретов и загружайте их в окружение перед каждым запуском. Повторная генерация пароля не меняет пароль в существующей базе. Команда `docker compose down` сохраняет тома. Для восстановления нужны оба тома и секреты.

С [Dip](https://github.com/bibendi/dip) в том же окружении доступны `dip start`, `dip test`, `dip mcp` и `dip down`.

## CLI и навык для агентов

В корне проекта выполните `uv sync --locked`. В том же окружении передайте `CALL_ARCHIVE_TOKEN` через менеджер секретов. По умолчанию CLI обращается к локальному API Compose. Для удалённого архива укажите `CALL_ARCHIVE_URL` вида `https://archive.example.org`.

```bash
uv run --frozen call-archive list --limit 5
uv run --frozen call-archive search "поставка" --source workshop
uv run --frozen call-archive import zoom --scope team --limit 5
```

Поиск возвращает JSON. Скопируйте значение `uri` из результата и передайте его в кавычках команде `uv run --frozen call-archive read "$URI"`, где `URI` — переменная с этой ссылкой. Список команд доступен через `uv run --frozen call-archive --help`. Импорт без `--apply` только проверяет данные.

Для агента подключите MCP по инструкции ниже и скопируйте каталог [skills/call-archive](skills/call-archive/SKILL.md) в каталог навыков клиента. Например, для Codex используйте `~/.agents/skills/call-archive/`. Если навык уже установлен, сначала сравните настройки. Права определяет токен API.

## Загрузка из источников

Поддерживаются Zoom, Krisp, MyMeet, Telegram, Диктофон Apple, локальные файлы и подготовленные выгрузки YouTube. [Настройка каждого источника и примеры команд](loaders/README.md).

Например, для проверки последних облачных записей Zoom настройте доступ по инструкции выше и запустите в корне проекта с установленным uv.

```bash
uv sync --locked
uv run --frozen python -m loaders zoom --scope team --limit 5
uv run --frozen python -m loaders zoom --scope team --limit 5 --apply
```

Первая команда загрузчика проверит расшифровки. Вторая запишет их в архив и сверит контрольные суммы. Для добавления аудио и видео используйте `--media`. При повторном запуске сохраняйте тот же `--scope` для этого аккаунта.

<a id="example"></a>
## Как добавить запись и найти цитату

В том же терминале запустите пример ниже. Он передаёт готовую расшифровку в локальный API, ищет решение по слову «поставка» и открывает найденную версию по ссылке. Нужен только Python 3.

Чтобы приложить звук, перед запуском укажите путь к небольшому WAV-файлу через `export DEMO_WAV="./meeting.wav"`. Без этой переменной сохранится только текст. Для своей встречи замените текст и идентификаторы, а в поиске укажите слово из её расшифровки.

<!-- example:import-search -->
```bash
python3 - <<'PYTHON'
import base64, json, os, urllib.request
from pathlib import Path

api = "http://127.0.0.1:" + os.getenv("ARCHIVE_PORT", "8080") + "/v1/"
auth = {"Authorization": "Bearer " + os.environ["CALL_ARCHIVE_TOKEN"]}

def call(operation, **data):
    request = urllib.request.Request(
        api + operation, data=json.dumps(data).encode(),
        headers={**auth, "Content-Type": "application/json"},
    )
    with urllib.request.urlopen(request, timeout=30) as response:
        return json.load(response)

files = [{"name": "notes.txt", "role": "transcript", "text": "Поставка во вторник."}]
if os.getenv("DEMO_WAV"):
    audio = Path(os.environ["DEMO_WAV"]).read_bytes()
    files.append({"name": "meeting.wav", "role": "audio", "mime": "audio/wav",
                  "base64_data": base64.b64encode(audio).decode()})

saved = call("import_call", authority="workshop", native_id="meeting-42",
             operation_id="meeting-42-v1", title="План поставки", artifacts=files)
print("Карточка", saved["call_id"])

hits = call("search_calls", query="поставка", source="workshop")["results"]
hit = next(row for row in hits if row["call_id"] == saved["call_id"])
quote = call("read_transcript", key=hit["uri"])
print(hit["uri"])
print(quote["text"])

if os.getenv("DEMO_WAV"):
    card = call("get_call", key=saved["call_id"])
    item = next(a for a in card["artifacts"] if a["role"] == "audio")
    url = api + f"media/{card['id']}/{item['id']}"
    with urllib.request.urlopen(urllib.request.Request(url, headers=auth), timeout=30) as reply:
        assert reply.read() == audio
    print("WAV совпадает с оригиналом")
PYTHON
```

Пример результата

```text
Карточка <идентификатор звонка>
archive://<идентификатор звонка>/<версия>#v2:L1-L1
Поставка во вторник.
```

Ссылку из поиска передавайте целиком в `read_transcript` как `key`. Диапазон `#v2:L…-L…` включает полные строки исходной версии, в том числе если чанк начинается или заканчивается внутри строки. Разделителями считаются LF, CRLF, CR и другие разделители Python `str.splitlines()`; сами символы остаются в тексте. Старые поисковые ссылки `archive://…#L…-L…` читаются с нумерацией по LF. Прежний поиск не записывал число завершающих LF в чанке, поэтому чтение включает всю соседнюю последовательность LF, не захватывая текст следующей строки. Ссылки `legacy://sources/…` и настроенный `repo://`-префикс сохраняют прежнюю нумерацию `splitlines()`.

Текст и история версий попадают в PostgreSQL, звук — в S3. Для повторной отправки того же запроса сохраните `operation_id`. При изменении текста или добавлении файла используйте новый ключ операции, например `meeting-42-v2`. Чтобы исправленный текст стал основным, передайте `preferred="notes.txt"`. Для другой встречи смените также `native_id`. Поиск по словам работает без внешних моделей.

## Подключение ассистента

В настройках MCP укажите рабочий каталог проекта, команду `docker` и аргументы из строки ниже. Процесс должен наследовать переменные запуска. Один локальный профиль имеет доступ ко всему тестовому архиву.

```bash
docker compose exec -T -e CALL_ARCHIVE_URL=http://127.0.0.1:8080 api /app/.venv/bin/python -m archive.mcp
```

Попробуйте запрос «Найди встречу про четверг и покажи исходную цитату». Для поиска используйте `search_calls`, затем `read_transcript` с версией и диапазоном строк. Для новой записи передайте уникальный `operation_id`, источник `authority`, идентификатор `native_id` и массив `artifacts` по [примеру](compose/smoke.py).

<a id="checks"></a>
## Сценарии и проверки

[Шесть сценариев использования](memory-bank/use-cases/README.md) описывают импорт, поиск, версии, доступ, правки и объединение встреч. Для запуска укажите `TEST_DATABASE_URL` одноразовой PostgreSQL с pgvector и именем **archive_test**. Тесты очищают таблицы в этой базе.

```bash
uv sync --locked
uv run pytest -q --junitxml=reports/tests.xml
python3 scripts/check_use_cases.py reports/tests.xml
```

На отдельном тестовом стеке Compose запустите `python3 scripts/check_readme.py`. Он дважды выполнит пример с синтетическим WAV и сверит ссылки, текст и байты скачанного аудио.

## Разработка и выпуск

CI проверяет Ruff, тесты PostgreSQL, соответствие сценариев результатам pytest и пример README на чистом стеке Compose. При отправке тега `v*` после всех проверок CI передаёт протестированный образ API без повторной сборки в задание публикации на `ghcr.io/dapi/call-archive:<тег>`.

Для самостоятельного развёртывания образа нужны `DATABASE_URL`, `IDENTITIES` (JSON-массив [профилей](archive/models.py)), `S3_ENDPOINT`, `S3_BUCKET` с включённым версионированием и учётные данные AWS SDK. В базе предварительно выполните `CREATE EXTENSION IF NOT EXISTS vector`. Используйте отдельную роль с доступом только к выделенному бакету. Пример Compose рассчитан на локальную разработку. Не выставляйте его в интернет.
