"""Тесты определения eLIBRARY ID автора по всплывающей подсказке.

Сценарий из отчёта: в одной статье Михаил Павлович Мошкин выводится дважды —
как автор и как научный руководитель. У обеих плашек один и тот же профиль
eLIBRARY ID, поэтому в БД должен появиться один автор, а не два.
"""
import re
from pathlib import Path
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.models.db import Base, Author, PublicationAuthor
from app.parser.author_resolver import (
    AuthorLinkResolver,
    extract_full_name,
    name_matches_container,
    static_author_ids,
)
from app.parser.publication_parser import PublicationParser
from app.services.publication_service import ParseService

FIXTURES = Path(__file__).parent / "fixtures"


# ─────────────────────────────────────────────────────────────────────
#  Поддельный драйвер, эмулирующий наведение курсора
# ─────────────────────────────────────────────────────────────────────
class HoverDriver:
    """Отдаёт ссылки на профили только после «наведения» на автора.

    Повторяет поведение eLIBRARY: в исходном HTML ссылок ``author_profile``
    нет, они появляются в подсказке при hover.
    """

    def __init__(self, authors, profiles, html="<html></html>"):
        # authors: список имён в порядке вывода на странице
        # profiles: имя → (ID, полное ФИО)
        self.authors = authors
        self.profiles = profiles
        self.page_source = html
        self.current_url = "https://www.elibrary.ru/item.asp?id=1"
        self.title = "ИНФОРМАЦИЯ О ПУБЛИКАЦИИ"
        self.hovered: list[str] = []
        self._current: str | None = None
        self.marked: list[str] = []

    def execute_script(self, script, *args):
        script = str(script)
        # Selenium в тестовом окружении не установлен, поэтому hover идёт
        # через JS-событие — считаем это наведением.
        if "dispatchEvent" in script and args:
            self._current = getattr(args[0], "name", None)
            if self._current:
                self.hovered.append(self._current)
            return None
        if "data-elib-author" in script and "setAttribute" in script:
            wanted = args[0] if args else []
            self.marked = [name for name in wanted if name in self.authors]
            return len(self.marked)
        if "querySelectorAll('a[href]')" in str(script):
            if self._current is None:
                return []
            author_id, full_name = self.profiles[self._current]
            return [{
                "href": f"author_profile.asp?id={author_id}",
                "text": "Профиль автора",
                "visible": True,
                "container": f"{full_name} Профиль автора в SCIENCE INDEX",
            }]
        return None

    def find_element(self, by, value):
        match = re.search(r'data-elib-author="(\d+)"', str(value))
        if not match:
            raise LookupError("неподдерживаемый селектор")
        index = int(match.group(1))
        if index >= len(self.marked):
            raise LookupError("нет такого автора")
        return _Element(self, self.marked[index])

    def get(self, url):
        self.current_url = url

    def get_log(self, _):
        return []


class _Element:
    def __init__(self, driver, name):
        self.driver = driver
        self.name = name


def test_tooltip_name_is_parsed_and_transliterated():
    tooltip = (
        "Мошкин Михаил Павлович\n"
        "Федеральный исследовательский центр институт цитологии и генетики СО РАН\n"
        "Профиль автора в SCIENCE INDEX"
    )
    assert extract_full_name(tooltip, fallback="МОШКИН М.П.") == "Мошкин Михаил Павлович"
    assert extract_full_name("Moshkin Mikhail Pavlovich", fallback="МОШКИН М.П.") == (
        "Мошкин Михаил Павлович"
    )
    # Подсказка без ФИО — берём имя из карточки, но кириллицей.
    assert extract_full_name("СО РАН", fallback="Moshkin M.P.") == "Мошкин М.П."


def test_tooltip_of_another_author_is_not_matched():
    assert name_matches_container("МОШКИН М.П.", "Мошкин Михаил Павлович Профиль автора")
    # Другой человек с такой же фамилией — не совпадение (Юрий ≠ Михаил).
    assert not name_matches_container("МОШКИН М.П.", "Мошкин Юрий Михайлович Профиль автора")
    assert not name_matches_container("ПЕТРОВ И.И.", "Мошкин Михаил Павлович Профиль автора")


def test_hover_resolves_each_author():
    driver = HoverDriver(
        authors=["СТАНОВА А.К.", "МОШКИН М.П."],
        profiles={
            "СТАНОВА А.К.": (111222, "Станова Алия Константиновна"),
            "МОШКИН М.П.": (333444, "Мошкин Михаил Павлович"),
        },
    )
    resolver = AuthorLinkResolver(driver, hover_wait=0.001, pause_between=0)
    result = resolver.resolve(["СТАНОВА А.К.", "МОШКИН М.П."])
    assert result == {"СТАНОВА А.К.": 111222, "МОШКИН М.П.": 333444}


def test_hover_result_is_cached_between_publications():
    driver = HoverDriver(
        authors=["МОШКИН М.П."],
        profiles={"МОШКИН М.П.": (333444, "Мошкин Михаил Павлович")},
    )
    cache: dict[str, int] = {}
    resolver = AuthorLinkResolver(driver, hover_wait=0.001, pause_between=0)
    first = resolver.resolve(["МОШКИН М.П."], cache=cache)
    driver.hovered.clear()
    second = resolver.resolve(["МОШКИН М.П."], cache=cache)
    assert first == second == {"МОШКИН М.П.": 333444}
    # Повторного наведения не было — ID взят из кэша сеанса.
    assert driver.hovered == []


def test_duplicate_author_at_two_indexes_gives_one_record(tmp_path):
    """Один и тот же человек в двух написаниях — одна запись автора."""
    engine = create_engine(f"sqlite:///{tmp_path / 'dup.db'}")
    Base.metadata.create_all(engine)
    db = sessionmaker(bind=engine, expire_on_commit=False)()

    html = (FIXTURES / "item_thesis.html").read_text(encoding="utf-8")
    # Обе плашки на странице — один и тот же профиль 333444.
    raw = PublicationParser(
        _StaticOnlyDriver(html), min_delay=0, max_delay=0,
        max_retries=1, resolve_author_ids=False,
    ).parse_publication(74042349)
    # Научный руководитель — не автор публикации, он хранится отдельно.
    assert raw.authors == ["Станова А.К."]
    assert raw.supervisors == ["Мошкин М.П."]

    from app.parser.publication_parser import RawAuthor

    raw.author_records = [
        RawAuthor("Станова Алия Константиновна", 111222),
        RawAuthor("Мошкин Михаил Павлович", 333444),
        # Тот же человек в другой форме записи внутри той же публикации.
        RawAuthor("МОШКИН М.П.", 333444),
    ]

    class Parser:
        author_id_cache: dict[str, int] = {}

        def get_publication_ids(self, author_id):
            return [74042349]

        def parse_publication(self, pub_id):
            return raw

    ParseService(db, Parser()).run(333444, author_name="Мошкин Михаил Павлович")

    assert db.query(Author).filter(Author.author_elibrary_id == 333444).count() == 1
    moshkin = db.query(Author).filter(Author.author_elibrary_id == 333444).one()
    assert moshkin.last_name == "Мошкин"
    assert moshkin.name == "Михаил"
    # Одна связь «публикация — автор», без дубля.
    assert db.query(PublicationAuthor).filter(
        PublicationAuthor.author_id == moshkin.id
    ).count() == 1

    db.close()
    engine.dispose()


class _StaticOnlyDriver:
    def __init__(self, html):
        self.page_source = html
        self.current_url = "https://www.elibrary.ru/item.asp?id=74042349"
        self.title = "ИНФОРМАЦИЯ О ПУБЛИКАЦИИ"

    def get(self, url):
        self.current_url = url

    def get_log(self, _):
        return []

    def find_elements(self, *_a, **_k):
        return []

    def execute_script(self, *_a, **_k):
        return []


def test_static_links_are_used_when_html_contains_profiles():
    html = (FIXTURES / "item_thesis.html").read_text(encoding="utf-8")
    html = html.replace(
        '<b><font color="#00008f">СТАНОВА&nbsp;А.К.</font></b>',
        '<b><font color="#00008f"><a href="author_profile.asp?id=111222">СТАНОВА&nbsp;А.К.</a></font></b>',
    )
    from bs4 import BeautifulSoup

    soup = BeautifulSoup(html, "html.parser")
    assert static_author_ids(soup, ["СТАНОВА А.К."]) == {"СТАНОВА А.К.": 111222}


def test_cache_key_is_shared_with_service():
    """Кэш «ФИО → ID» должен читаться и парсером, и сервисом.

    Если форматы разойдутся, кэш молча перестанет работать и парсер начнёт
    повторно наводить курсор на одних и тех же авторов.
    """
    from app.services.publication_service import ParseService

    resolver_key = AuthorLinkResolver._cache_key("МОШКИН М.П.")
    service_key = ParseService._cache_key("Мошкин", "Михаил", "Павлович")
    assert resolver_key == service_key == "мошкин|М|П"
