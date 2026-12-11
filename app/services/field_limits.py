"""Ограничения длины строковых колонок и безопасная запись значений.

Зачем это нужно
---------------
`publication.edn` объявлен как ``varchar(10)``. Если парсер по ошибке
положит в EDN произвольный текст из ячейки страницы, PostgreSQL отклоняет
всю вставку:

    psycopg.errors.StringDataRightTruncation: значение не умещается
    в тип character varying(10)

Из-за этого терялась целая публикация, хотя все остальные поля были
корректны. Здесь собраны длины колонок и функции приведения значений к ним:
запись не должна падать из-за одного длинного поля.

SQLite (используется в тестах) длину не проверяет, поэтому ошибка
проявлялась только на PostgreSQL — отсюда отдельный слой проверки.
"""
from __future__ import annotations

import re

#: Длины строковых колонок. Должны совпадать с app/models/db.py.
COLUMN_LIMITS: dict[str, int] = {
    "edn": 10,
    "doi": 255,
    "name": 255,
    "type": 255,
    "language": 100,
    "journal_name": 255,
    "volume": 50,
    "issue": 50,
    "pages": 50,
    "annotation": 5000,
}

#: EDN — короткий код eLIBRARY: латинские буквы и цифры, обычно 4-10 знаков.
EDN_VALUE_RE = re.compile(r"\b([A-Z][A-Z0-9]{3,9})\b")

#: Хвосты, которые прилипают к значению при разборе ячейки.
_EDN_NOISE_RE = re.compile(
    r"^(?:.*?\bEDN\b\s*:?\s*)|(?:\s*\(.*?\)\s*$)|[.,;]+$",
    re.I,
)


def clamp(value: str | None, column: str) -> str | None:
    """Обрезает значение до длины колонки.

    Пустая строка превращается в ``None``: в БД должно быть либо значение,
    либо NULL, но не «пусто».
    """
    if value is None:
        return None
    text = str(value)
    limit = COLUMN_LIMITS.get(column)
    if limit is not None:
        text = text[:limit]
    text = text.strip()
    return text or None


def normalize_edn(value: str | None) -> str:
    """Приводит значение EDN к виду ``ABC123`` или к пустой строке.

    eLIBRARY выводит EDN ссылкой (``<a>IFAFPC</a>``), но если разметка
    изменилась, в значение попадает весь текст ячейки вместе со скобками и
    пояснениями. Такой текст нельзя писать в ``varchar(10)``.
    """
    if not value:
        return ""
    text = str(value).replace("\xa0", " ").strip()
    # Убираем ведущую подпись «EDN:», хвостовые скобки и знаки препинания.
    text = _EDN_NOISE_RE.sub("", text).strip()
    text = text.upper()

    match = EDN_VALUE_RE.search(text)
    if match:
        return match.group(1)[:COLUMN_LIMITS["edn"]]
    # Резерв: одиночный короткий токен без цифр (например, «АБВ»).
    token = re.match(r"^[A-Z0-9\-]{2,10}$", text)
    if token:
        return token.group(0).replace("-", "")[:COLUMN_LIMITS["edn"]]
    return ""


def publication_values(raw) -> dict:
    """Готовит значения колонок ``publication`` с учётом ограничений длины.

    Используется и при создании, и при обновлении публикации, чтобы
    поведение было одинаковым.
    """
    from app.parser.publication_parser import RawPublication

    assert isinstance(raw, RawPublication)
    is_journal = (raw.pub_type or "") == "journal_article"
    title = (raw.title or "").strip() or f"Публикация {raw.elibrary_id}"

    values = {
        "elibrary_id": int(raw.elibrary_id),
        "edn": clamp(normalize_edn(raw.edn), "edn"),
        "doi": clamp((raw.doi or "").strip(), "doi"),
        "name": clamp(title, "name") or f"Публикация {raw.elibrary_id}",
        "type": clamp(raw.pub_type or "unknown", "type") or "unknown",
        "language": clamp(raw.language, "language"),
        "year": raw.year if raw.year and 1800 <= int(raw.year) <= 2100 else None,
        "annotation": clamp(raw.annotation_ru, "annotation"),
        "citations_rinc": max(0, int(raw.citations_rinc or 0)),
        "citations_core": max(0, int(raw.citations_core or 0)),
    }
    # journal_name/volume/issue/pages относятся только к журнальным статьям.
    values["journal_name"] = clamp(raw.journal_name, "journal_name") if is_journal else None
    values["volume"] = clamp(raw.volume, "volume") if is_journal else None
    values["issue"] = clamp(raw.issue, "issue") if is_journal else None
    values["pages"] = clamp(raw.pages, "pages") if is_journal else None
    return values
