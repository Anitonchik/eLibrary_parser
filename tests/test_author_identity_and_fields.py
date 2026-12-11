"""Регрессионные тесты на две проблемы, найденные при проверке на живом сайте.

1. Авторы одной и той же статьи приходят в двух видах — «МОШКИН М.П.» и
   «Moshkin M.P.». Это один человек, и в БД он должен быть один. Ключ
   сопоставления — eLIBRARY ID профиля, который берётся из плашки автора
   при наведении. Фамилия всегда сохраняется кириллицей.
2. В таблицу «детали» публикации попадали страницы и прочие поля, которые
   должны лежать в основной таблице, а страницы «переползали» в том/номер.
"""
from pathlib import Path

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.models.db import Base, Author, Publication, PublicationAuthor, PublicationDetails
from app.parser.publication_parser import (
    PublicationParser,
    RawPublication,
    RawAuthor,
    is_pages_value,
    is_volume_value,
    is_issue_value,
)
from app.services.publication_service import ParseService
from app.services.name_normalizer import (
    to_cyrillic_name,
    names_are_same_person,
)

FIXTURES = Path(__file__).parent / "fixtures"


# ─────────────────────────────────────────────────────────────────────
#  Вспомогательное: браузер, отдающий заранее заданный HTML
# ─────────────────────────────────────────────────────────────────────
class StaticDriver:
    def __init__(self, html: str):
        self.page_source = html
        self.current_url = "https://www.elibrary.ru/item.asp?id=74042349"
        self.title = "ИНФОРМАЦИЯ О ПУБЛИКАЦИИ"

    def get(self, url):  # pragma: no cover - используется только парсером
        self.current_url = url

    def get_log(self, _):
        return []

    def find_elements(self, *_args, **_kwargs):
        return []

    def execute_script(self, *_args, **_kwargs):
        return []


# ═════════════════════════════════════════════════════════════════════
#  Проблема 1. Один человек — одна запись, фамилии кириллицей
# ═════════════════════════════════════════════════════════════════════

@pytest.mark.parametrize("source,expected", [
    ("Moshkin M.P.", "Мошкин М.П."),
    ("MOSHKIN M.P.", "Мошкин М.П."),
    ("Станова А.К.", "Станова А.К."),
    ("Gerlinckaya L.A.", "Герлинцкая Л.А."),
    ("Zavjalov E.L.", "Завьялов Е.Л."),
    ("Petrovskii D.V.", "Петровский Д.В."),
    ("Romashchenko A.V.", "Ромащенко А.В."),
])
def test_author_names_are_always_cyrillic(source, expected):
    assert to_cyrillic_name(source) == expected


def test_latin_and_cyrillic_forms_of_same_author_are_one_person():
    assert names_are_same_person("МОШКИН М.П.", "Moshkin M.P.")
    assert names_are_same_person("Мошкин Михаил Павлович", "МОШКИН М.П.")
    assert not names_are_same_person("Мошкин М.П.", "Мошкин А.В.")


class ParserWithFixedAuthors:
    """Парсер с заранее известными ID авторов (без Selenium)."""

    def __init__(self, ids: dict[str, int]):
        self.ids = ids
        self.author_id_cache: dict[str, int] = {}

    def get_publication_ids(self, author_id):
        return [1001, 1002]

    def parse_publication(self, pub_id):
        # Проверяем именно то, что приходит с сайта: в одной статье
        # английское написание, в другой — русское, но ID один и тот же.
        if pub_id == 1001:
            raw = RawPublication(
                elibrary_id=pub_id,
                title="THE INFLUENCE OF DIFFERENT TEMPERATURE IVF CONDITIONS",
                pub_type="journal_article",
                year=2024,
                authors=["Babochkina T.I.", "Moshkin M.P.", "Moshkin Y.M."],
            )
            raw.author_records = [
                RawAuthor("Бабочкина Т.И.", self.ids["babochkina"]),
                RawAuthor("Мошкин М.П.", self.ids["moshkin_m"]),
                RawAuthor("Мошкин Ю.М.", self.ids["moshkin_y"]),
            ]
        else:
            raw = RawPublication(
                elibrary_id=pub_id,
                title="ГЕНЕТИЧЕСКИЕ ПРОБЛЕМЫ СУВЕРЕНИТЕТА",
                pub_type="journal_article",
                year=2024,
                authors=["МОШКИН М.П."],
            )
            raw.author_records = [RawAuthor("Мошкин Михаил Павлович", self.ids["moshkin_m"])]
        return raw


def _session(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'authors.db'}")
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    return factory, factory(), engine


def test_same_author_with_two_spellings_is_saved_once(tmp_path):
    factory, db, engine = _session(tmp_path)
    parser = ParserWithFixedAuthors({
        "babochkina": 111001,
        "moshkin_m": 222002,
        "moshkin_y": 333003,
    })
    result = ParseService(db, parser).run(222002, author_name="Мошкин Михаил Павлович")
    assert result["parsed_articles"] == 2

    # Авторов ровно три: Бабочкина, Мошкин М.П., Мошкин Ю.М.
    authors = db.query(Author).all()
    assert len(authors) == 3, [(a.last_name, a.name, a.author_elibrary_id) for a in authors]

    moshkin = db.query(Author).filter(Author.author_elibrary_id == 222002).one()
    assert moshkin.last_name == "Мошкин"
    # Полное имя из карточки не должно затираться инициалами.
    assert moshkin.name == "Михаил"

    # Обе публикации привязаны к одному и тому же автору.
    links = db.query(PublicationAuthor).filter(PublicationAuthor.author_id == moshkin.id).all()
    assert len(links) == 2

    # Фамилия кириллицей у всех, латиницы в БД нет.
    for author in authors:
        assert author.last_name and author.last_name.isascii() is False

    db.close()
    engine.dispose()


def test_author_is_matched_by_elibrary_id_not_by_spelling(tmp_path):
    factory, db, engine = _session(tmp_path)
    # В БД уже есть автор, заведённый ранее по латинскому написанию.
    existing = Author(author_elibrary_id=222002, last_name="Moshkin", name="M.P.")
    db.add(existing)
    db.commit()

    parser = ParserWithFixedAuthors({
        "babochkina": 111001,
        "moshkin_m": 222002,
        "moshkin_y": 333003,
    })
    ParseService(db, parser).run(222002, author_name="Мошкин Михаил Павлович")

    assert db.query(Author).filter(Author.author_elibrary_id == 222002).count() == 1
    refreshed = db.query(Author).filter(Author.author_elibrary_id == 222002).one()
    assert refreshed.last_name == "Мошкин"
    assert db.query(Author).filter(Author.last_name == "Moshkin").count() == 0

    db.close()
    engine.dispose()


def test_author_without_id_is_later_upgraded_with_id(tmp_path):
    """Автор, сохранённый по ФИО без ID, не дублируется, когда ID появился."""
    factory, db, engine = _session(tmp_path)
    orphan = Author(last_name="Мошкин", name="М.", middle_name="П.")
    db.add(orphan)
    db.commit()

    parser = ParserWithFixedAuthors({
        "babochkina": 111001,
        "moshkin_m": 222002,
        "moshkin_y": 333003,
    })
    ParseService(db, parser).run(222002, author_name="Мошкин М.П.")

    adopted = db.query(Author).filter(Author.author_elibrary_id == 222002).all()
    assert len(adopted) == 1
    assert adopted[0].last_name == "Мошкин"
    # «Бездомная» запись не просто получила ID, но и обогатилась полным именем.
    assert adopted[0].name == "Михаил"
    assert adopted[0].middle_name == "Павлович"
    # Дубля «Мошкин М.П. / Мошкин Михаил Павлович» не появилось: на
    # фамилию «Мошкин» приходится ровно два человека — М.П. и Ю.М.
    moshkins = db.query(Author).filter(Author.last_name == "Мошкин").all()
    assert len(moshkins) == 2
    assert {m.author_elibrary_id for m in moshkins} == {222002, 333003}

    db.close()
    engine.dispose()


# ═════════════════════════════════════════════════════════════════════
#  Проблема 2. Поля не переползают между колонками и «деталями»
# ═════════════════════════════════════════════════════════════════════

def test_pages_are_not_accepted_as_volume_or_issue():
    assert is_pages_value("52-60")
    assert is_pages_value("С. 1247-1248")
    assert not is_pages_value("Т. 60. № 4. С. 411-420")

    assert is_volume_value("60")
    assert is_volume_value("12")
    assert not is_volume_value("52-60")
    assert not is_volume_value("С. 52-60")

    assert is_issue_value("2")
    assert is_issue_value("№ 4")
    assert not is_issue_value("411-420")


def test_pages_do_not_leak_into_volume_and_issue():
    """Строка «Т. 60. № 2. С. 526-535» должна разложиться по своим полям."""
    html = """
    <html><body>
      <table width="580"><tbody>
        <tr><td>Тип:&nbsp;<font color="#00008f">Статья в журнале</font></td>
            <td>Год:&nbsp;<font color="#00008f">2024</font></td></tr>
        <tr><td>Том:&nbsp;<font color="#00008f">60</font></td>
            <td>Номер:&nbsp;<font color="#00008f">2</font></td></tr>
        <tr><td>Страницы:&nbsp;<font color="#00008f">526-535</font></td></tr>
      </tbody></table>
      <p class="bigtext">FEMALE BALB/C MICE PREFER THE ODOR OF MATES</p>
      <a href="/contents.asp?id=67308468">Journal of Evolutionary Biochemistry and Physiology</a>
    </body></html>
    """
    parser = PublicationParser(StaticDriver(html), min_delay=0, max_delay=0,
                               max_retries=1, resolve_author_ids=False)
    raw = parser.parse_publication(67308476)
    assert raw is not None
    assert raw.volume == "60"
    assert raw.issue == "2"
    assert raw.pages == "526-535"
    assert raw.journal_name == "Journal of Evolutionary Biochemistry and Physiology"


def test_stray_pages_next_to_volume_are_rejected():
    """Если рядом с «Том» стоит диапазон страниц, он не должен стать томом."""
    html = """
    <html><body>
      <table width="580"><tbody>
        <tr><td>Тип:</td><td><font color="#00008f">Статья в журнале</font></td></tr>
        <tr><td>Том:</td><td><font color="#00008f">С. 52-60</font></td></tr>
        <tr><td>Номер:</td><td><font color="#00008f">411-420</font></td></tr>
        <tr><td>Страницы:</td><td><font color="#00008f">411-420</font></td></tr>
        <tr><td>Год:</td><td><font color="#00008f">2024</font></td></tr>
      </tbody></table>
      <p class="bigtext">Тестовая статья</p>
    </body></html>
    """
    parser = PublicationParser(StaticDriver(html), min_delay=0, max_delay=0,
                               max_retries=1, resolve_author_ids=False)
    raw = parser.parse_publication(1)
    assert raw is not None
    assert raw.volume == ""
    assert raw.issue == ""
    assert raw.pages == "411-420"


def test_thesis_details_exclude_core_columns():
    """Диссертация из реальной карточки: страницы и год — в основной таблице."""
    html = (FIXTURES / "item_thesis.html").read_text(encoding="utf-8")
    parser = PublicationParser(StaticDriver(html), min_delay=0, max_delay=0,
                              max_retries=1, resolve_author_ids=False)
    raw = parser.parse_publication(74042349)
    assert raw is not None
    assert raw.pub_type == "thesis"
    assert raw.year == 2024
    # В details не должно быть полей, которые уже есть в publication.
    for forbidden in ("pages", "volume", "issue", "journal_name", "udc", "year"):
        assert forbidden not in raw.extra, raw.extra
    # Число страниц диссертации — это объём, а не диапазон страниц статьи.
    assert raw.extra.get("total_pages") == "123"
    assert raw.extra.get("dissertation_degree") == "кандидат биологических наук"


def test_journal_article_details_do_not_duplicate_main_columns():
    raw = RawPublication(
        elibrary_id=1,
        title="Тест",
        pub_type="journal_article",
        journal_name="Тестовый журнал",
        volume="60",
        issue="2",
        pages="526-535",
        udc="577.2",
        year=2024,
    )
    parser = PublicationParser(StaticDriver("<html></html>"), resolve_author_ids=False)
    extra = parser._build_extra(raw)
    assert extra == {}


def test_saved_details_do_not_contain_pages(tmp_path):
    """Сквозной сценарий: разбор реальной карточки → запись в БД.

    «Число страниц» диссертации — не диапазон страниц статьи, поэтому в
    основной таблице pages остаётся пустым, а объём уходит в детали.
    """
    factory, db, engine = _session(tmp_path)
    html = (FIXTURES / "item_thesis.html").read_text(encoding="utf-8")

    class ThesisParser:
        author_id_cache: dict[str, int] = {}

        def __init__(self):
            self.parser = PublicationParser(
                StaticDriver(html), min_delay=0, max_delay=0,
                max_retries=1, resolve_author_ids=False,
            )

        def get_publication_ids(self, author_id):
            return [74042349]

        def parse_publication(self, pub_id):
            raw = self.parser.parse_publication(pub_id)
            raw.author_records = [RawAuthor("Станова Алия Константиновна", 55555)]
            raw.authors = ["Станова Алия Константиновна"]
            return raw

    ParseService(db, ThesisParser()).run(55555, author_name="Станова Алия Константиновна")

    publication = db.query(Publication).one()
    assert publication.type == "thesis"
    assert publication.year == 2024
    # У диссертации нет диапазона страниц: pages — колонка статьи.
    assert publication.pages is None
    assert publication.journal_name is None
    assert publication.volume is None

    details = db.get(PublicationDetails, publication.id)
    assert details is not None
    assert "pages" not in details.details
    assert "year" not in details.details
    assert details.details["total_pages"] == "123"
    assert details.details["dissertation_degree"] == "кандидат биологических наук"

    db.close()
    engine.dispose()


def test_single_row_layout_does_not_shift_pages_into_volume():
    """Самая частая причина бага: все метки в одной строке, значения подряд.

    Старый код брал первый <font> после метки «Том:» и получал «2024» или
    диапазон страниц. Теперь значение проверяется по формату.
    """
    html = """
    <html><body>
      <table width="580"><tbody>
        <tr><td width="574" align="center" valign="middle">
          Тип:&nbsp;<font color="#00008f">Статья в журнале</font>
          <span style="margin-left:20px;"></span>Год:&nbsp;<font color="#00008f">2024</font>
          <span style="margin-left:20px;"></span>Том:&nbsp;<font color="#00008f">12</font>
          <span style="margin-left:20px;"></span>Номер:&nbsp;<font color="#00008f">3</font>
          <span style="margin-left:20px;"></span>Страницы:&nbsp;<font color="#00008f">77-84</font>
        </td></tr>
      </tbody></table>
      <p class="bigtext">Название статьи</p>
      <a href="/contents.asp?id=12345">Вестник тестового университета</a>
    </body></html>
    """
    parser = PublicationParser(StaticDriver(html), min_delay=0, max_delay=0,
                               max_retries=1, resolve_author_ids=False)
    raw = parser.parse_publication(5)
    assert raw is not None
    assert raw.year == 2024
    assert raw.volume == "12"
    assert raw.issue == "3"
    assert raw.pages == "77-84"
    assert raw.journal_name == "Вестник тестового университета"
    # Ничего из этого не должно дублироваться в «деталях».
    assert parser._build_extra(raw) == {}
