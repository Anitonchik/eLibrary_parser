"""Тесты на три проблемы, найденные на реальных данных.

1. Не у всех авторов определялся eLIBRARY ID и полное ФИО, а в таблицу
   авторов попадал мусор («авторы» с фамилией «107-115»).
2. В карточках не гарантировались язык и год публикации.
3. Не было аналитики в виде JSON для графиков.
"""
from pathlib import Path

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.models.db import (
    Base, Author, Publication, PublicationAuthor, PublicationDetails,
    Keyword, PublicationKeyword,
)
from app.parser.publication_parser import PublicationParser, RawAuthor
from app.services.analytics_service import AnalyticsService, overview_report
from app.services.name_normalizer import (
    complete_name, looks_like_person_name, surname_matches,
)
from app.services.publication_service import ParseService

FIXTURES = Path(__file__).parent / "fixtures"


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


def _session(tmp_path, name="test.db"):
    engine = create_engine(f"sqlite:///{tmp_path / name}")
    Base.metadata.create_all(engine)
    return engine, sessionmaker(bind=engine, expire_on_commit=False)()


# ═════════════════════════════════════════════════════════════════════
#  Проблема 1. Авторы: мусор в таблице и «неполные» ФИО
# ═════════════════════════════════════════════════════════════════════

@pytest.mark.parametrize("value", ["107-115", "38-45", "С. 107-115", "2024", "Т. 60", "С"])
def test_garbage_is_not_a_person_name(value):
    """Именно эти значения попали в колонку last_name на скриншоте БД."""
    assert not looks_like_person_name(value)


@pytest.mark.parametrize("value", [
    "Мошкин Николай Ильич", "Самбилов Дамдин Жамсаранович",
    "Цыбиков Д.Б.", "ИВАНОВ И.И.", "Moshkin M.P.", "Петров-Водкин К.С.",
])
def test_real_names_are_accepted(value):
    assert looks_like_person_name(value)


def test_full_name_beats_initials_in_either_order():
    """Полное ФИО не должно затираться инициалами при повторном парсинге."""
    assert complete_name("МОШКИН Н.И.", "Мошкин Николай Ильич") == "Мошкин Николай Ильич"
    assert complete_name("Мошкин Николай Ильич", "МОШКИН Н.И.") == "Мошкин Николай Ильич"
    assert complete_name("МОШКИН Н.И.", "") == "МОШКИН Н.И."


def test_supervisor_is_not_an_author():
    """«Научный руководитель» — не соавтор публикации.

    В карточке диссертации плашка руководителя лежит в таком же
    div[style*="inline-block"], поэтому раньше он становился автором.
    """
    html = (FIXTURES / "item_thesis.html").read_text(encoding="utf-8")
    raw = _parser(html).parse_publication(74042349)
    assert raw is not None
    assert raw.authors == ["Станова А.К."]
    assert raw.supervisors == ["Мошкин М.П."]


def test_page_range_on_author_plate_is_rejected():
    """Если на месте имени оказался диапазон страниц, автор не создаётся."""
    html = """
    <html><body>
      <div style="display: inline-block; white-space: nowrap">
        <span class="help pointer"><font color="#00008f">107-115</font></span>
      </div>
      <div style="display: inline-block; white-space: nowrap">
        <span class="help pointer"><font color="#00008f">ИВАНОВ&nbsp;И.И.</font></span>
      </div>
      <p class="bigtext">Тестовая статья</p>
    </body></html>
    """
    raw = _parser(html).parse_publication(1)
    assert raw is not None
    assert raw.authors == ["Иванов И.И."]


def test_numeric_author_never_reaches_database(tmp_path):
    """Даже если парсер отдал мусор, сервис не должен его сохранять."""
    engine, db = _session(tmp_path)
    raw = Publication(
        elibrary_id=1, name="Тест", type="journal_article", year=2024,
    )
    db.add(raw)
    db.commit()

    from app.parser.publication_parser import RawPublication

    class Parser:
        author_id_cache: dict = {}

        def get_publication_ids(self, author_id):
            return [555]

        def parse_publication(self, pub_id):
            return RawPublication(
                elibrary_id=pub_id, title="Тест", pub_type="journal_article",
                year=2024,
                authors=["Иванов И.И."],
                author_records=[
                    RawAuthor("Иванов И.И.", 111),
                    RawAuthor("107-115", 222),
                    RawAuthor("38-45", None),
                ],
            )

    ParseService(db, Parser()).run(111, author_name="Иванов Иван Иванович")

    bad = db.query(Author).filter(
        Author.last_name.in_(["107-115", "38-45"])
    ).all()
    assert bad == []
    names = {a.last_name for a in db.query(Author).all()}
    assert "107-115" not in names and "38-45" not in names

    db.close()
    engine.dispose()


def test_profile_surname_verification():
    """ID профиля проверяется по фамилии: чужой профиль не привяжется."""
    assert surname_matches("Мошкин", "Мошкин")
    assert surname_matches("Мошкина", "Мошкин")
    assert surname_matches("Gerlinskaya", "Герлинская")
    assert not surname_matches("Мошкин", "Петров")


def test_author_id_cache_reused_across_publications():
    """Если ID известен из прошлой статьи, наводить курсор повторно не нужно."""
    cache = {}
    from app.parser.publication_parser import _name_cache_key

    cache[_name_cache_key("Мошкин М.П.")] = 333444

    class NoHoverDriver(StaticDriver):
        def __init__(self, html):
            super().__init__(html)
            self.hovered = False

        def find_element(self, *_a, **_k):
            self.hovered = True
            raise LookupError("наводить не должны")

    html = """
    <html><body>
      <div style="display: inline-block; white-space: nowrap">
        <span class="help pointer"><font color="#00008f">МОШКИН&nbsp;М.П.</font></span>
      </div>
      <p class="bigtext">Статья</p>
    </body></html>
    """
    driver = NoHoverDriver(html)
    parser = PublicationParser(driver, min_delay=0, max_delay=0, max_retries=1,
                               resolve_author_ids=True, author_id_cache=cache)
    raw = parser.parse_publication(1)
    assert raw.author_records[0].elibrary_id == 333444


# ═════════════════════════════════════════════════════════════════════
#  Проблема 2. Язык и год должны быть у всех типов
# ═════════════════════════════════════════════════════════════════════

def test_thesis_has_language_and_year():
    html = (FIXTURES / "item_thesis.html").read_text(encoding="utf-8")
    raw = _parser(html).parse_publication(74042349)
    assert raw.year == 2024
    assert raw.language == "русский"


def test_year_is_found_even_without_specific_block():
    """Год берётся из подписи «Год:», даже если таблица другой ширины."""
    html = """
    <html><body>
      <table width="700"><tbody>
        <tr><td>Тип:&nbsp;<font color="#00008f">Статья в журнале</font></td></tr>
        <tr><td>Год:&nbsp;<font color="#00008f">2021</font></td></tr>
        <tr><td>Язык:&nbsp;<font color="#00008f">английский</font></td></tr>
      </tbody></table>
      <p class="bigtext">Название</p>
    </body></html>
    """
    raw = _parser(html).parse_publication(2)
    assert raw.year == 2021
    assert raw.language == "английский"


def test_year_falls_back_to_free_text():
    """Совсем без подписи год достаётся из строки «2024. Т. 60. № 2. С. 5-10.»"""
    html = """
    <html><body>
      <p class="bigtext">Название статьи</p>
      <div>2024. Т. 60. № 2. С. 5-10.</div>
    </body></html>
    """
    raw = _parser(html).parse_publication(3)
    assert raw.year == 2024


def test_language_is_empty_when_absent_not_garbage():
    """Нет языка — пусто, но не подпись соседнего поля."""
    html = """
    <html><body>
      <table width="580"><tbody>
        <tr><td>Тип:&nbsp;<font color="#00008f">Статья в журнале</font></td></tr>
      </tbody></table>
      <p class="bigtext">Название</p>
    </body></html>
    """
    raw = _parser(html).parse_publication(4)
    assert raw.language == ""


def test_year_and_language_are_saved_in_main_table(tmp_path):
    engine, db = _session(tmp_path)

    class Parser:
        author_id_cache: dict = {}

        def __init__(self):
            self.parser = _parser((FIXTURES / "item_thesis.html").read_text(encoding="utf-8"))

        def get_publication_ids(self, author_id):
            return [74042349]

        def parse_publication(self, pub_id):
            raw = self.parser.parse_publication(pub_id)
            raw.author_records = [RawAuthor("Станова Алия Константиновна", 55555)]
            raw.authors = ["Станова Алия Константиновна"]
            return raw

    ParseService(db, Parser()).run(55555, author_name="Станова Алия Константиновна")
    publication = db.query(Publication).one()
    assert publication.year == 2024
    assert publication.language == "русский"
    # И это не продублировано в «деталях».
    details = db.get(PublicationDetails, publication.id)
    assert details is None or "year" not in details.details

    db.close()
    engine.dispose()


# ═════════════════════════════════════════════════════════════════════
#  Проблема 3. Аналитика и JSON для графиков
# ═════════════════════════════════════════════════════════════════════

def _seed(db):
    author = Author(author_elibrary_id=100, last_name="Мошкин",
                    name="Михаил", middle_name="Павлович")
    coauthor = Author(author_elibrary_id=200, last_name="Петров",
                      name="Пётр", middle_name="Петрович")
    db.add_all([author, coauthor])
    db.commit()

    rows = [
        ("Статья A", "journal_article", "русский", 2019, 10, "Журнал 1", "55-60"),
        ("Статья B", "journal_article", "русский", 2020, 4, "Журнал 2", "10-20"),
        ("Книга C", "book", None, 2021, 2, None, None),
        ("Патент D", "patent", "русский", None, 0, None, None),
        ("Статья E", "journal_article", "английский", 2023, 7, "Журнал 1", "1-9"),
    ]
    for index, (name, ptype, language, year, citations, journal, pages) in enumerate(rows, start=1):
        publication = Publication(
            elibrary_id=1000 + index, name=name, type=ptype, language=language,
            year=year, citations_rinc=citations, journal_name=journal, pages=pages,
        )
        db.add(publication)
        db.flush()
        db.add(PublicationAuthor(publication_id=publication.id, author_id=author.id,
                                 author_order=1))
        if index % 2 == 0:
            db.add(PublicationAuthor(publication_id=publication.id, author_id=coauthor.id,
                                     author_order=2))
        keyword = Keyword(word=f"термин{index}")
        db.add(keyword)
        db.flush()
        db.add(PublicationKeyword(publication_id=publication.id, keyword_id=keyword.id))
    db.commit()
    return author


def test_report_contains_chart_ready_datasets(tmp_path):
    engine, db = _session(tmp_path)
    author = _seed(db)
    report = AnalyticsService(db).author_report(author)

    # Каждая серия пригодна для графика без доработки на фронте.
    for key, dataset in report["datasets"].items():
        assert len(dataset["labels"]) == len(dataset["values"]), key
        assert dataset["type"] in {"bar", "line", "pie", "histogram"}, key
        assert "total" in dataset

    by_year = report["datasets"]["publications_by_year"]
    assert by_year["labels"] == ["2019", "2020", "2021", "2022", "2023"]
    # Пропущенный год — ноль, а не «дырка» в оси.
    assert by_year["values"] == [1, 1, 1, 0, 1]

    assert report["datasets"]["publications_by_type"]["labels"] == [
        "Статьи в журналах", "Книги", "Патенты",
    ]
    assert set(report["datasets"]["publications_by_language"]["labels"]) == {
        "Русский", "Английский",
    }
    assert set(report["available_charts"]) >= {
        "publications_by_year", "citations_by_year", "publications_by_type",
        "top_journals", "top_keywords", "top_coauthors",
    }

    db.close()
    engine.dispose()


def test_report_has_chartjs_format(tmp_path):
    engine, db = _session(tmp_path)
    author = _seed(db)
    report = AnalyticsService(db).author_report(author)
    chart = report["charts"]["publications_by_year"]
    assert chart["labels"] and chart["datasets"][0]["data"] == [1, 1, 1, 0, 1]
    assert isinstance(chart["type"], str)

    db.close()
    engine.dispose()


def test_report_summary_and_hirsch(tmp_path):
    engine, db = _session(tmp_path)
    author = _seed(db)
    summary = AnalyticsService(db).author_report(author)["summary"]
    assert summary["publications_count"] == 5
    assert summary["citations_count"] == 23
    assert summary["average_citations"] == 4.6
    # Цитирования по убыванию: 10,7,4,2,0 → h = 3.
    assert summary["h_index"] == 3
    assert summary["coverage"]["with_journal"] == 3
    assert summary["coverage"]["with_year"] == 4

    db.close()
    engine.dispose()


def test_old_response_fields_are_preserved(tmp_path):
    """Старый плоский формат нельзя ломать — на нём уже работает фронт."""
    engine, db = _session(tmp_path)
    author = _seed(db)
    report = AnalyticsService(db).author_report(author)
    for key in ("publications_count", "citations_count", "average_citations",
                "h_index", "publications_by_year", "top_journals",
                "top_coauthors", "top_keywords"):
        assert key in report, key
    assert report["publications_by_year"]["2019"] == 1

    db.close()
    engine.dispose()


def test_empty_author_gives_empty_report_without_crash(tmp_path):
    engine, db = _session(tmp_path)
    author = Author(author_elibrary_id=999, last_name="Новый", name="Автор")
    db.add(author)
    db.commit()

    report = AnalyticsService(db).author_report(author)
    assert report["summary"]["publications_count"] == 0
    assert report["datasets"] == {}
    assert report["available_charts"] == []
    assert report["publications_by_year"] == {}

    db.close()
    engine.dispose()


def test_overview_report(tmp_path):
    engine, db = _session(tmp_path)
    _seed(db)
    report = overview_report(db)
    assert report["summary"]["publications_count"] == 5
    assert report["summary"]["authors_count"] == 2
    assert "publications_by_type" in report["datasets"]

    db.close()
    engine.dispose()


# ═════════════════════════════════════════════════════════════════════
#  Очистка уже сохранённого мусора
# ═════════════════════════════════════════════════════════════════════

def test_cleanup_finds_garbage_authors_without_deleting_by_default(tmp_path):
    from app.services.maintenance import cleanup_invalid_authors

    engine, db = _session(tmp_path, "cleanup.db")
    good = Author(author_elibrary_id=1, last_name="Мошкин", name="Николай",
                  middle_name="Ильич")
    bad_range = Author(last_name="107-115")
    bad_range2 = Author(last_name="38-45")
    db.add_all([good, bad_range, bad_range2])
    db.commit()

    report = cleanup_invalid_authors(db, apply=False)
    assert report.to_dict()["invalid_count"] == 2
    # По умолчанию ничего не удалено — только отчёт.
    assert db.query(Author).count() == 3

    db.close()
    engine.dispose()


def test_cleanup_apply_removes_authors_and_links(tmp_path):
    from app.services.maintenance import cleanup_invalid_authors

    engine, db = _session(tmp_path, "cleanup_apply.db")
    good = Author(author_elibrary_id=1, last_name="Мошкин", name="Николай")
    bad = Author(last_name="107-115")
    db.add_all([good, bad])
    db.flush()
    publication = Publication(elibrary_id=1, name="Статья", type="journal_article")
    db.add(publication)
    db.flush()
    db.add(PublicationAuthor(publication_id=publication.id, author_id=good.id,
                             author_order=1))
    db.add(PublicationAuthor(publication_id=publication.id, author_id=bad.id,
                             author_order=2))
    db.commit()

    report = cleanup_invalid_authors(db, apply=True)
    assert report.deleted_authors == 1
    assert report.removed_publication_links == 1

    remaining = db.query(Author).all()
    assert [a.last_name for a in remaining] == ["Мошкин"]
    # Корректный автор остался привязанным к публикации.
    assert db.query(PublicationAuthor).filter(
        PublicationAuthor.author_id == good.id
    ).count() == 1

    db.close()
    engine.dispose()


def test_cleanup_keeps_author_with_id_even_if_name_odd(tmp_path):
    """Автора с подтверждённым eLIBRARY ID не удаляем из-за странной фамилии."""
    from app.services.maintenance import cleanup_invalid_authors

    engine, db = _session(tmp_path, "cleanup_keep.db")
    db.add(Author(author_elibrary_id=555, last_name="Мошкин", name="М."))
    db.commit()

    report = cleanup_invalid_authors(db, apply=True)
    assert report.deleted_authors == 0
    assert db.query(Author).count() == 1

    db.close()
    engine.dispose()


# ═════════════════════════════════════════════════════════════════════
#  Блоки экрана аналитики (ТЗ): карточка, динамика, таблицы топов
# ═════════════════════════════════════════════════════════════════════

def test_widgets_are_built_for_single_author(tmp_path):
    """Аналитика считается по одному автору, а не по всей базе."""
    engine, db = _session(tmp_path, "widgets.db")
    author = _seed(db)
    other = Author(author_elibrary_id=777, last_name="Другой", name="Автор")
    db.add(other)
    db.commit()

    report = AnalyticsService(db).author_report(author)
    widgets = report["widgets"]

    assert widgets["author"]["author_id"] == author.author_elibrary_id
    assert widgets["author"]["author_name"] == "Мошкин Михаил Павлович"
    assert widgets["author"]["is_selected_author"] is True
    # Данные другого автора не подмешались.
    assert report["summary"]["publications_count"] == 5

    db.close()
    engine.dispose()


def test_metrics_card_contains_bibliometrics(tmp_path):
    engine, db = _session(tmp_path, "metrics.db")
    author = _seed(db)
    metrics = AnalyticsService(db).author_report(author)["widgets"]["metrics"]

    values = {card["key"]: card["value"] for card in metrics["cards"]}
    assert values["publications_count"] == 5
    assert values["citations_count"] == 23
    assert values["h_index"] == 3
    assert values["average_citations"] == 4.6
    assert values["first_year"] == 2019
    assert values["last_year"] == 2023

    # У каждой плашки есть подпись и признак доступности.
    for card in metrics["cards"]:
        assert set(card) >= {"key", "title", "value", "hint", "available"}

    db.close()
    engine.dispose()


def test_missing_metric_is_marked_unavailable_not_zero(tmp_path):
    """«Нет данных» и «ноль» — разные вещи, фронт не должен их путать."""
    engine, db = _session(tmp_path, "no_year.db")
    author = Author(author_elibrary_id=50, last_name="Безгода", name="Автор")
    db.add(author)
    db.flush()
    publication = Publication(elibrary_id=1, name="Без года", type="journal_article")
    db.add(publication)
    db.flush()
    db.add(PublicationAuthor(publication_id=publication.id, author_id=author.id,
                             author_order=1))
    db.commit()

    cards = {c["key"]: c for c in
             AnalyticsService(db).author_report(author)["widgets"]["metrics"]["cards"]}
    assert cards["first_year"]["available"] is False
    assert cards["first_year"]["value"] is None
    # А количество публикаций — реальный ноль, он доступен.
    assert cards["publications_count"]["value"] == 1

    db.close()
    engine.dispose()


def test_dynamics_has_cumulative_and_aligned_citations(tmp_path):
    engine, db = _session(tmp_path, "dynamics.db")
    author = _seed(db)
    dynamics = AnalyticsService(db).author_report(author)["widgets"]["publication_dynamics"]

    assert dynamics["available"] is True
    assert dynamics["labels"] == ["2019", "2020", "2021", "2022", "2023"]
    assert dynamics["values"] == [1, 1, 1, 0, 1]
    # Накопительный итог: 1, 2, 3, 3, 4.
    cumulative = dynamics["series"][1]["data"]
    assert cumulative == [1, 2, 3, 3, 4]
    # Цитирования выровнены по тем же годам, а не по своей оси.
    assert len(dynamics["citations"]) == len(dynamics["labels"])
    assert dynamics["citations"][0] == 10  # 2019: единственная статья, 10 цитирований

    db.close()
    engine.dispose()


def test_top_tables_have_rows_and_chart_data(tmp_path):
    engine, db = _session(tmp_path, "tables.db")
    author = _seed(db)
    widgets = AnalyticsService(db).author_report(author)["widgets"]

    journals = widgets["top_journals"]
    assert journals["available"] is True
    assert journals["type"] == "table"
    assert journals["rows"][0]["journal"] == "Журнал 1"
    assert journals["rows"][0]["publications"] == 2
    assert journals["rows"][0]["rank"] == 1
    # Те же данные для горизонтальной диаграммы.
    assert journals["labels"][0] == "Журнал 1"

    coauthors = widgets["top_coauthors"]
    assert coauthors["available"] is True
    names = [row["coauthor"] for row in coauthors["rows"]]
    # Сам автор не считается своим соавтором.
    assert "Мошкин Михаил Павлович" not in names
    assert "Петров Пётр Петрович" in names

    db.close()
    engine.dispose()


def test_empty_author_widgets_are_available_but_empty(tmp_path):
    engine, db = _session(tmp_path, "empty_widgets.db")
    author = Author(author_elibrary_id=321, last_name="Пустой", name="Автор")
    db.add(author)
    db.commit()

    report = AnalyticsService(db).author_report(author)
    widgets = report["widgets"]
    assert widgets["publication_dynamics"]["available"] is False
    assert widgets["publication_dynamics"]["labels"] == []
    assert widgets["top_coauthors"]["rows"] == []
    assert widgets["metrics"]["cards"][0]["value"] == 0

    db.close()
    engine.dispose()
