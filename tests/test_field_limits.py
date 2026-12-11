"""Регрессия на ошибку вставки публикации в PostgreSQL.

Реальный отказ:

    psycopg.errors.StringDataRightTruncation: значение не умещается
    в тип character varying(10)
    [SQL: INSERT INTO publication (... edn ...)]

Причина: ``publication.edn`` объявлен как ``varchar(10)``, а парсер при
изменённой разметке клал в EDN весь текст ячейки страницы. PostgreSQL
отклонял вставку целиком, и публикация терялась целиком.

SQLite, на котором идут тесты, длину VARCHAR не проверяет — поэтому здесь
есть явная проверка длин по схеме, имитирующая поведение PostgreSQL.
"""
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.models.db import Base, Publication
from app.parser.publication_parser import PublicationParser, RawPublication, RawAuthor
from app.services.field_limits import (
    COLUMN_LIMITS, clamp, normalize_edn, publication_values,
)
from app.services.publication_service import ParseService


class StaticDriver:
    def __init__(self, html: str):
        self.page_source = html
        self.current_url = "https://www.elibrary.ru/item.asp?id=1"
        self.title = "ИНФОРМАЦИЯ О ПУБЛИКАЦИИ"

    def get(self, url):
        self.current_url = url

    def get_log(self, _):
        return []

    def find_elements(self, *_a, **_k):
        return []

    def execute_script(self, *_a, **_k):
        return []


def _parser(html: str) -> PublicationParser:
    return PublicationParser(StaticDriver(html), min_delay=0, max_delay=0,
                             max_retries=1, resolve_author_ids=False)


def _session(tmp_path, name="limits.db"):
    engine = create_engine(f"sqlite:///{tmp_path / name}")
    Base.metadata.create_all(engine)
    return engine, sessionmaker(bind=engine, expire_on_commit=False)()


def _assert_fits_postgres(publication: Publication) -> None:
    """Имитирует проверку длины, которую делает PostgreSQL."""
    for column, limit in COLUMN_LIMITS.items():
        value = getattr(publication, column, None)
        if value is None:
            continue
        assert len(str(value)) <= limit, (
            f"{column}: {len(str(value))} символов при лимите {limit}"
        )


# ═════════════════════════════════════════════════════════════════════
#  Нормализация EDN
# ═════════════════════════════════════════════════════════════════════

@pytest.mark.parametrize("source,expected", [
    ("IFAFPC", "IFAFPC"),
    ("KYHTVP", "KYHTVP"),
    ("EDN: ABC123", "ABC123"),
    ("EDN: ABC123.", "ABC123"),
    ("ABC-123 (смотрите также)", "ABC123"),
    ("  abc123  ", "ABC123"),
])
def test_edn_is_normalized(source, expected):
    assert normalize_edn(source) == expected


@pytest.mark.parametrize("source", [
    "текст ячейки без кода",
    "слишком длинное значение для varchar",
    "12345678901234567890",
    "",
])
def test_edn_garbage_becomes_empty(source):
    """Лучше пустой EDN, чем отказ вставки всей публикации."""
    result = normalize_edn(source)
    assert len(result) <= COLUMN_LIMITS["edn"]


def test_long_edn_cell_does_not_break_parsing():
    """Ячейка EDN без ссылки и с лишним текстом — самый вероятный источник."""
    html = """
    <html><body>
      <table><tbody>
        <tr><td>eLIBRARY ID: <a>32690135</a></td>
            <td>EDN: ABCDEFGHIJKLMNOP (полное описание выпуска)</td></tr>
      </tbody></table>
      <p class="bigtext">Название статьи</p>
    </body></html>
    """
    raw = _parser(html).parse_publication(32690135)
    assert raw is not None
    assert len(raw.edn) <= COLUMN_LIMITS["edn"]
    # Коды EDN не длиннее 10 символов. Обрезать 16-символьную строку значит
    # выдумать неверный код, поэтому мусор отбрасывается целиком.
    assert raw.edn == ""


def test_edn_from_link_is_kept():
    html = """
    <html><body>
      <table><tbody><tr><td>EDN: <a>KYHTVP</a></td></tr></tbody></table>
      <p class="bigtext">Название</p>
    </body></html>
    """
    raw = _parser(html).parse_publication(2)
    assert raw.edn == "KYHTVP"


# ═════════════════════════════════════════════════════════════════════
#  Значения колонок укладываются в схему
# ═════════════════════════════════════════════════════════════════════

def test_publication_values_respect_all_limits():
    raw = RawPublication(
        elibrary_id=32690135,
        edn="X" * 40,
        doi="10.1234/" + "a" * 400,
        title="Название " * 100,
        pub_type="journal_article",
        language="русский " * 40,
        year=2024,
        annotation_ru="аннотация " * 2000,
        journal_name="Журнал " * 100,
        volume="1" * 80,
        issue="2" * 80,
        pages="3" * 80,
    )
    values = publication_values(raw)
    for column, limit in COLUMN_LIMITS.items():
        value = values.get(column)
        if value is not None:
            assert len(str(value)) <= limit, column


def test_publication_values_drop_implausible_year():
    raw = RawPublication(elibrary_id=1, title="Т", pub_type="journal_article", year=12024)
    assert publication_values(raw)["year"] is None


def test_clamp_turns_empty_into_none():
    assert clamp("", "edn") is None
    assert clamp("   ", "name") is None
    assert clamp(None, "edn") is None


# ═════════════════════════════════════════════════════════════════════
#  Сквозной сценарий: сохранение не падает
# ═════════════════════════════════════════════════════════════════════

def test_publication_with_long_edn_is_saved(tmp_path):
    """Главный сценарий ошибки: длинный EDN не должен терять публикацию."""
    engine, db = _session(tmp_path)
    long_edn_html = """
    <html><body>
      <table><tbody>
        <tr><td>EDN: ОЧЕНЬ ДЛИННОЕ ЗНАЧЕНИЕ БЕЗ КОДА</td></tr>
      </tbody></table>
      <div style="display: inline-block; white-space: nowrap">
        <span class="help pointer"><font color="#00008f">ИВАНОВ&nbsp;И.И.</font></span>
      </div>
      <p class="bigtext">Публикация с длинным EDN</p>
      <table width="580"><tbody>
        <tr><td>Тип:&nbsp;<font color="#00008f">Статья в журнале</font></td></tr>
        <tr><td>Год:&nbsp;<font color="#00008f">2024</font></td></tr>
      </tbody></table>
    </body></html>
    """

    class Parser:
        author_id_cache: dict = {}

        def __init__(self):
            self.parser = _parser(long_edn_html)

        def get_publication_ids(self, author_id):
            return [32690135]

        def parse_publication(self, pub_id):
            raw = self.parser.parse_publication(pub_id)
            raw.author_records = [RawAuthor("Иванов Иван Иванович", 111)]
            raw.authors = ["Иванов Иван Иванович"]
            return raw

    result = ParseService(db, Parser()).run(111, author_name="Иванов Иван Иванович")
    assert result["parsed_articles"] == 1
    assert result["failed_articles"] == 0

    publication = db.query(Publication).one()
    assert publication.elibrary_id == 32690135
    assert publication.name == "Публикация с длинным EDN"
    _assert_fits_postgres(publication)

    db.close()
    engine.dispose()


def test_update_does_not_break_on_long_edn(tmp_path):
    """Повторный парсинг с длинным EDN тоже не должен падать."""
    engine, db = _session(tmp_path, "update.db")
    db.add(Publication(elibrary_id=32690135, name="Старое имя",
                       type="journal_article", edn="ABC123"))
    db.commit()

    class Parser:
        author_id_cache: dict = {}

        def get_publication_ids(self, author_id):
            return [32690135]

        def parse_publication(self, pub_id):
            raw = RawPublication(
                elibrary_id=pub_id,
                edn="ОЧЕНЬ ДЛИННЫЙ ТЕКСТ ВМЕСТО КОДА EDN",
                title="Новое имя",
                pub_type="journal_article",
                year=2024,
            )
            raw.author_records = [RawAuthor("Иванов Иван Иванович", 111)]
            return raw

    result = ParseService(db, Parser()).run(111, author_name="Иванов Иван Иванович")
    assert result["failed_articles"] == 0

    publication = db.query(Publication).one()
    _assert_fits_postgres(publication)
    # Мусорный EDN отброшен, прежний корректный остался.
    assert publication.edn == "ABC123"
    assert publication.name == "Новое имя"

    db.close()
    engine.dispose()


def test_edn_column_can_hold_more_than_ten_chars():
    """Схема расширена: 10 символов больше не предел."""
    from sqlalchemy import String
    column = Publication.__table__.columns["edn"]
    assert isinstance(column.type, String)
    assert column.type.length >= 50


def test_migration_widens_edn_column():
    """Миграция должна расширять колонку, а не только менять модель."""
    import importlib.util
    from pathlib import Path

    path = Path(__file__).parent.parent / "alembic" / "versions" / \
        "0002_widen_publication_edn.py"
    assert path.exists(), "нет миграции для расширения publication.edn"
    spec = importlib.util.spec_from_file_location("migration_0002", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    assert module.down_revision == "0001_initial_schema"
    assert module.NEW_LENGTH >= 50
    assert module.NEW_LENGTH > module.OLD_LENGTH
