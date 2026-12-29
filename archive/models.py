from typing import Annotated, Literal
from uuid import UUID

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator

Key = Annotated[str, Field(min_length=1, max_length=1024, pattern=r"^[^\x00-\x1f]+$")]
Project = Annotated[str, Field(pattern=r"^[\w.-][\w./-]{0,159}$")]


class Request(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=False)


class Identity(Request):
    actor: Key
    token: str = Field(min_length=32, repr=False)
    projects: list[Project] = []
    personal: bool = False
    permissions: set[Literal["read", "edit", "import", "asr", "migrate"]] = {"read"}


class Filters(Request):
    project: Project | None = None
    source: Key | None = None
    since: AwareDatetime | None = None
    until: AwareDatetime | None = None
    limit: int = Field(default=30, ge=1, le=200)
    offset: int = Field(default=0, ge=0)


class Search(Filters):
    query: str = Field(min_length=1, max_length=2048, pattern=r"\S")
    all_versions: bool = False


class Call(Request):
    key: Key


class Read(Call):
    version: UUID | None = None
    name: Key | None = None
    start_line: int = Field(default=1, ge=1)
    end_line: int | None = Field(default=None, ge=1)
    offset: int = Field(default=0, ge=0)
    length: int = Field(default=64000, ge=1, le=262144)


class Media(Call):
    media_id: UUID


class Artifact(Request):
    name: Key
    role: Literal[
        "transcript", "subtitles", "summary", "metadata", "audio", "video", "preview", "attachment"
    ]
    mime: Key = "text/plain"
    text: str | None = None
    base64_data: str | None = None
    locator: dict | None = None
    # Absent on legacy requests, including in their stored operation fingerprints.
    upload_id: UUID | None = Field(default=None, exclude_if=lambda value: value is None)
    sha256: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    size: int | None = Field(default=None, ge=0)

    @model_validator(mode="after")
    def one_source(self):
        if (
            sum(x is not None for x in (self.text, self.base64_data, self.locator, self.upload_id))
            != 1
        ):
            raise ValueError("Supply exactly one artifact source")
        if self.upload_id is not None and (
            self.role not in {"audio", "video", "preview", "attachment"}
            or not self.sha256
            or not self.size
        ):
            raise ValueError("Uploaded media requires a binary role, checksum and positive size")
        if self.locator is not None and (not self.sha256 or self.size is None):
            raise ValueError("Existing media requires checksum and size")
        return self


class Import(Request):
    operation_id: Key
    authority: Key
    scope: str = Field(default="", max_length=512)
    native_id: Key
    source_key: Key | None = None
    recorded_at: AwareDatetime | None = None
    title: str = Field(default="", max_length=4096)
    projects: list[Project] = []
    metadata: dict = {}
    artifacts: list[Artifact] = Field(min_length=1)
    preferred: Key | None = None


class Status(Request):
    operation_id: Key


class Edit(Call):
    revision: int = Field(ge=1)
    title: str | None = Field(default=None, max_length=120)
    projects: list[Project] | None = None
    participants: list[str] | None = None
    summary: str | None = None
    preferred: UUID | None = None


class Merge(Request):
    calls: dict[UUID, int] = Field(min_length=2, max_length=40)


class Recognize(Media):
    operation_id: Key


TOOLS = {
    "list_calls": (Filters, "read", "Список доступных записей с фильтрами и страницами."),
    "get_call": (Call, "read", "Карточка, варианты текста, встречи и ссылки на медиа."),
    "read_transcript": (
        Read,
        "read",
        "Читать версию по строкам или частями. Для продолжения использовать next_offset и version.",
    ),
    "open_media": (Media, "read", "Получить приватную ссылку на запись."),
    "search_calls": (Search, "read", "Поиск по тексту и смыслу с проверяемыми цитатами."),
    "import_call": (
        Import,
        "import",
        "Загрузить запись по ID источника. Повторять с тем же operation_id.",
    ),
    "get_import_status": (Status, "read", "Проверить операцию импорта или распознавания."),
    "update_call": (
        Edit,
        "edit",
        "Изменить отдельные поля с ожидаемой ревизией. null снимает ручное значение.",
    ),
    "call_history": (Call, "read", "История изменений карточки."),
    "suggest_meetings": (Call, "read", "Предложить записи той же встречи без объединения."),
    "merge_meetings": (
        Merge,
        "edit",
        "Объединить явно подтверждённые группы записей по ID и ревизиям.",
    ),
    "retranscribe": (
        Recognize,
        "asr",
        "Запросить новое распознавание локальной моделью без замены оригинала.",
    ),
}
