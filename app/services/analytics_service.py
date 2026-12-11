"""Аналитика по автору и подготовка данных для графиков фронтенда.

Модуль отдаёт не «сырые» словари, а готовую структуру для построения
диаграмм: каждая серия уже отсортирована и содержит подписи, значения и
границы. Фронтенд может рисовать её без дополнительной обработки.

Структура ответа (одинаковая для всех блоков)::

    {
      "datasets": {
        "<ключ>": {
          "type": "line" | "bar" | "pie" | "histogram",
          "labels": ["2019", "2020", ...],
          "values": [3, 5, ...],
          "series": [{"name": "Публикации", "data": [3, 5, ...]}],
          "unit": "шт." | "цитирований",
          "total": 12
        }
      },
      "charts": [ ... ],
      "summary": { ... }
    }

``charts`` повторяет те же данные в виде, удобном для библиотеки Chart.js
(``labels`` + ``datasets``), а ``datasets`` — для Recharts/Highcharts.
"""
from __future__ import annotations

import logging
from collections import Counter
from dataclasses import dataclass, field
from typing import Any, Iterable

from sqlalchemy import func
from sqlalchemy.orm import Session

from app.models.db import (
    Author, Publication, PublicationAuthor, PublicationKeyword, Keyword,
)

logger = logging.getLogger(__name__)

#: Сколько последних лет показывать на графике динамики.
DEFAULT_YEARS_WINDOW = 10
#: Сколько элементов оставлять в топах.
DEFAULT_TOP_LIMIT = 10


@dataclass
class ChartSeries:
    """Одна серия данных для диаграммы."""
    key: str
    title: str
    type: str
    labels: list[Any] = field(default_factory=list)
    values: list[float] = field(default_factory=list)
    unit: str = "шт."

    def to_dict(self) -> dict:
        return {
            "type": self.type,
            "title": self.title,
            "labels": self.labels,
            "values": self.values,
            "series": [{"name": self.title, "data": self.values}],
            "unit": self.unit,
            "total": sum(self.values) if self.values else 0,
        }

    def to_chartjs(self, label: str = "Количество") -> dict:
        return {
            "type": "line" if self.type == "histogram" else self.type,
            "labels": self.labels,
            "datasets": [{"label": label or self.title, "data": self.values}],
        }


class AnalyticsService:
    """Считает показатели автора по уже сохранённым публикациям."""

    def __init__(self, db: Session):
        self.db = db

    # ────────────────────────────────────────────────────────────────
    #  Публичный API
    # ────────────────────────────────────────────────────────────────

    def author_report(self, author: Author, years_window: int = DEFAULT_YEARS_WINDOW,
                      top_limit: int = DEFAULT_TOP_LIMIT) -> dict:
        publications = self._author_publications(author)
        return self.build_report(author, publications,
                                 years_window=years_window, top_limit=top_limit)

    def build_report(self, author: Author, publications: Iterable[Publication],
                     years_window: int = DEFAULT_YEARS_WINDOW,
                     top_limit: int = DEFAULT_TOP_LIMIT) -> dict:
        publications = list(publications)
        charts = [
            self._by_year(publications, years_window),
            self._citations_by_year(publications, years_window),
            self._by_type(publications),
            self._by_language(publications),
            self._top_journals(publications, top_limit),
            self._top_keywords(publications, top_limit),
            self._top_coauthors(author, publications, top_limit),
        ]
        datasets = {chart.key: chart.to_dict() for chart in charts if chart.labels}

        summary = self.summary(author, publications)
        report = {
            "author": {
                "author_id": author.author_elibrary_id,
                "author_name": self._full_name(author),
                "is_selected_author": True,
            },
            "summary": summary,
            # Готовые блоки экрана аналитики по ТЗ: карточка показателей,
            # график динамики, таблицы топов. Фронтенду остаётся отрисовать.
            "widgets": self.build_widgets(author, publications, charts, summary),
            "datasets": datasets,
            "charts": {chart.key: chart.to_chartjs() for chart in charts if chart.labels},
            # Пустой список подскажет фронтенду, что рисовать нечего.
            "available_charts": [chart.key for chart in charts if chart.labels],
        }
        # Старый плоский формат: его уже использует текущий фронтенд, ломать
        # существующий клиент из-за новых графиков нельзя.
        report.update(self._legacy_fields(charts, summary))
        return report

    @staticmethod
    def _legacy_fields(charts: list[ChartSeries], summary: dict) -> dict:
        by_key = {chart.key: chart for chart in charts}

        def pairs(key: str) -> list[list]:
            chart = by_key.get(key)
            if chart is None:
                return []
            return [[label, value] for label, value in zip(chart.labels, chart.values)]

        return {
            "publications_count": summary["publications_count"],
            "citations_count": summary["citations_count"],
            "average_citations": summary["average_citations"],
            "h_index": summary["h_index"],
            "publications_by_year": {
                label: value for label, value in pairs("publications_by_year")
            },
            "top_journals": pairs("top_journals"),
            "top_coauthors": pairs("top_coauthors"),
            "top_keywords": pairs("top_keywords"),
        }

    # ────────────────────────────────────────────────────────────────
    #  Блоки экрана аналитики
    # ────────────────────────────────────────────────────────────────

    def build_widgets(self, author: Author, publications: list[Publication],
                      charts: list[ChartSeries], summary: dict) -> dict:
        """Три блока ТЗ в готовом для отрисовки виде.

        ``metrics`` — карточка библиометрических показателей;
        ``publication_dynamics`` — график динамики по годам (с накопительным
        итогом); ``top_coauthors`` / ``top_journals`` — таблицы.
        Везде указано, по какому автору посчитано, чтобы нельзя было
        перепутать данные разных авторов на одном дашборде.
        """
        by_key = {chart.key: chart for chart in charts}
        author_info = {
            "author_id": author.author_elibrary_id,
            "author_name": self._full_name(author),
            "is_selected_author": True,
        }
        return {
            "author": author_info,
            "metrics": self.build_metrics(author, publications, summary),
            "publication_dynamics": self.build_dynamics(
                by_key.get("publications_by_year"), by_key.get("citations_by_year")
            ),
            "top_coauthors": self.build_table(
                "top_coauthors", "Топ соавторов", by_key.get("top_coauthors"),
                columns=("coauthor", "publications"),
            ),
            "top_journals": self.build_table(
                "top_journals", "Топ журналов", by_key.get("top_journals"),
                columns=("journal", "publications"),
            ),
            "top_keywords": self.build_table(
                "top_keywords", "Ключевые слова", by_key.get("top_keywords"),
                columns=("keyword", "publications"),
            ),
        }

    def build_metrics(self, author: Author, publications: list[Publication],
                      summary: dict) -> dict:
        """Карточка общих библиометрических показателей.

        ``value`` — то, что показывается крупно, ``hint`` — пояснение. Для
        показателей, которых нет в карточках, значение ``None`` и
        ``available: false``: ноль и «нет данных» — разные вещи.
        """
        coverage = summary.get("coverage", {})
        total = summary.get("publications_count", 0)
        years_covered = 0
        if summary.get("first_year") and summary.get("last_year"):
            years_covered = summary["last_year"] - summary["first_year"] + 1

        def card(key: str, title: str, value, hint: str,
                 available: bool = True, unit: str = "") -> dict:
            return {
                "key": key, "title": title, "value": value, "hint": hint,
                "unit": unit, "available": available,
            }

        cards = [
            card("publications_count", "Публикаций", total,
                 "Всего сохранённых работ автора"),
            card("citations_count", "Цитирований", summary.get("citations_count", 0),
                 "Суммарно по РИНЦ в загруженных карточках"),
            card("h_index", "Индекс Хирша", summary.get("h_index", 0),
                 "Рассчитан по загруженным публикациям"),
            card("average_citations", "Цитирований на работу",
                 summary.get("average_citations", 0), "Среднее по публикациям"),
            card("first_year", "Первая публикация", summary.get("first_year"),
                 "Год самой ранней работы",
                 available=bool(summary.get("first_year"))),
            card("last_year", "Последняя публикация", summary.get("last_year"),
                 "Год самой свежей работы",
                 available=bool(summary.get("last_year"))),
            card("active_years", "Лет активности", years_covered or None,
                 "От первой до последней публикации",
                 available=bool(years_covered), unit="лет"),
            card("journals_count", "Журналов",
                 len({p.journal_name for p in publications if p.journal_name}),
                 "Уникальных изданий"),
        ]
        return {
            "author": self._full_name(author),
            "author_id": author.author_elibrary_id,
            "cards": cards,
            "coverage": {
                "publications_total": total,
                "with_year": coverage.get("with_year", 0),
                "with_journal": coverage.get("with_journal", 0),
                "with_pages": coverage.get("with_pages", 0),
            },
        }

    @staticmethod
    def build_dynamics(publications_chart: ChartSeries | None,
                       citations_chart: ChartSeries | None) -> dict:
        """График динамики публикаций по годам.

        Кроме числа работ за год отдаём накопительный итог — на графике он
        показывает рост, а не только «яму» в неудачный год.
        """
        labels = list(publications_chart.labels) if publications_chart else []
        values = list(publications_chart.values) if publications_chart else []
        cumulative: list[int] = []
        running = 0
        for value in values:
            running += int(value or 0)
            cumulative.append(running)

        citations = list(citations_chart.values) if citations_chart else []
        # Оси графиков могут не совпадать по годам — выравниваем по годам
        # динамики публикаций, иначе точки «съедут» на один год.
        citation_by_year = {}
        if citations_chart:
            citation_by_year = dict(zip(citations_chart.labels, citations_chart.values))
        citations = [int(citation_by_year.get(label, 0)) for label in labels]

        return {
            "type": "line",
            "title": "Динамика публикаций по годам",
            "x_label": "Год",
            "y_label": "Публикаций",
            "labels": labels,
            "values": values,
            "series": [
                {"name": "За год", "data": values, "type": "bar"},
                {"name": "Накопительно", "data": cumulative, "type": "line"},
            ],
            "citations": citations,
            "total": sum(int(v or 0) for v in values),
            "available": bool(labels),
        }

    @staticmethod
    def build_table(key: str, title: str, chart: ChartSeries | None,
                    columns: tuple[str, str]) -> dict:
        """Таблица топа: и ``rows`` для отрисовки, и ``labels/values``.

        Дублирование сделано намеренно: одни клиенты рисуют таблицу из
        ``rows``, другие сразу строят горизонтальную диаграмму по
        ``labels``/``values``.
        """
        labels = list(chart.labels) if chart else []
        values = [int(v or 0) for v in (chart.values if chart else [])]
        rows = [
            {columns[0]: label, columns[1]: value, "rank": rank}
            for rank, (label, value) in enumerate(zip(labels, values), start=1)
        ]
        return {
            "type": "table",
            "title": title,
            "columns": [
                {"key": "rank", "title": "№"},
                {"key": columns[0], "title": "Название"},
                {"key": columns[1], "title": "Публикаций"},
            ],
            "rows": rows,
            "labels": labels,
            "values": values,
            "available": bool(rows),
        }

    def summary(self, author: Author, publications: Iterable[Publication]) -> dict:
        publications = list(publications)
        count = len(publications)
        citations = sum((p.citations_rinc or 0) for p in publications)
        years = [p.year for p in publications if p.year]
        with_pages = sum(1 for p in publications if p.pages)
        with_journal = sum(1 for p in publications if p.journal_name)
        return {
            "publications_count": count,
            "citations_count": citations,
            "average_citations": round(citations / count, 2) if count else 0,
            "h_index": self.hirsch_index(publications) or (author.h_index or 0),
            # Покрытие данных: честно показываем, чего в карточках не было.
            "coverage": {
                "with_year": len([y for y in years]),
                "with_journal": with_journal,
                "with_pages": with_pages,
            },
            "first_year": min(years) if years else None,
            "last_year": max(years) if years else None,
            "sources": self._source_breakdown(publications),
        }

    def hirsch_index(self, publications: Iterable[Publication]) -> int:
        """Индекс Хирша по сохранённым цитированиям.

        Считаем по числу публикаций, у которых цитирований не меньше их
        порядкового номера. Значение приблизительное: eLIBRARY считает
        h-index по всем работам автора, а не только по загруженным.
        """
        counts = sorted(
            ((p.citations_rinc or 0) for p in publications), reverse=True
        )
        h = 0
        for position, value in enumerate(counts, start=1):
            if value >= position:
                h = position
            else:
                break
        return h

    # ────────────────────────────────────────────────────────────────
    #  Серии для графиков
    # ────────────────────────────────────────────────────────────────

    def _by_year(self, publications: list[Publication], window: int) -> ChartSeries:
        counter = Counter(p.year for p in publications if p.year)
        labels, values = self._year_axis(counter, window)
        return ChartSeries(key="publications_by_year", title="Публикации по годам",
                           type="bar", labels=labels, values=values)

    def _citations_by_year(self, publications: list[Publication], window: int) -> ChartSeries:
        counter: Counter[int] = Counter()
        for pub in publications:
            if pub.year:
                counter[pub.year] += pub.citations_rinc or 0
        labels, values = self._year_axis(counter, window)
        return ChartSeries(key="citations_by_year", title="Цитирования по годам",
                           type="line", labels=labels, values=values, unit="цитирований")

    def _by_type(self, publications: list[Publication]) -> ChartSeries:
        counter = Counter(p.type or "unknown" for p in publications)
        labels = [self._type_title(key) for key in counter]
        return ChartSeries(
            key="publications_by_type", title="Типы публикаций", type="pie",
            labels=labels, values=[counter[key] for key in counter],
        )

    def _by_language(self, publications: list[Publication]) -> ChartSeries:
        counter = Counter(self._language_key(p.language) for p in publications)
        counter.pop("", None)
        labels = [self._language_title(key) for key in counter]
        return ChartSeries(
            key="publications_by_language", title="Языки публикаций", type="pie",
            labels=labels, values=[counter[key] for key in counter],
        )

    def _top_journals(self, publications: list[Publication], limit: int) -> ChartSeries:
        counter = Counter(p.journal_name for p in publications if p.journal_name)
        top = counter.most_common(limit)
        return ChartSeries(
            key="top_journals", title="Ведущие журналы", type="bar",
            labels=[name for name, _ in top], values=[count for _, count in top],
        )

    def _top_keywords(self, publications: list[Publication], limit: int) -> ChartSeries:
        counter: Counter[str] = Counter()
        for pub in publications:
            for link in getattr(pub, "keywords", []) or []:
                word = getattr(getattr(link, "keyword", None), "word", "") or ""
                if word:
                    counter[word] += 1
        top = counter.most_common(limit)
        return ChartSeries(
            key="top_keywords", title="Ключевые слова", type="bar",
            labels=[word for word, _ in top], values=[count for _, count in top],
        )

    def _top_coauthors(self, author: Author, publications: list[Publication],
                       limit: int) -> ChartSeries:
        publication_ids = [p.id for p in publications]
        counter: Counter[str] = Counter()
        if publication_ids:
            rows = (
                self.db.query(PublicationAuthor, Author)
                .join(Author, PublicationAuthor.author_id == Author.id)
                .filter(
                    PublicationAuthor.publication_id.in_(publication_ids),
                    PublicationAuthor.author_id != author.id,
                )
                .all()
            )
            for _link, coauthor in rows:
                name = self._full_name(coauthor)
                if name:
                    counter[name] += 1
        top = counter.most_common(limit)
        return ChartSeries(
            key="top_coauthors", title="Соисполнители", type="bar",
            labels=[name for name, _ in top], values=[count for _, count in top],
        )

    # ────────────────────────────────────────────────────────────────
    #  Вспомогательное
    # ────────────────────────────────────────────────────────────────

    @staticmethod
    def _year_axis(counter: Counter[int], window: int) -> tuple[list[str], list[float]]:
        """Непрерывная ось лет: пропущенные годы — нули, а не «дырки»."""
        if not counter:
            return [], []
        first = min(counter)
        last = max(counter)
        # Окно «последние N лет» не должно прятать ранние публикации, если
        # их всего пара: показываем весь диапазон, но не длиннее окна.
        start = max(first, last - max(1, window) + 1)
        years = list(range(start, last + 1))
        return [str(year) for year in years], [counter.get(year, 0) for year in years]

    @staticmethod
    def _full_name(author: Author) -> str:
        return " ".join(
            part for part in (author.last_name, author.name, author.middle_name) if part
        )

    @staticmethod
    def _language_key(value: str | None) -> str:
        text = (value or "").strip().lower()
        if not text:
            return ""
        for key, tokens in {
            "russian": ("русск", "russian", "rus"),
            "english": ("англ", "english", "eng"),
            "german": ("немец", "german", "deu"),
            "french": ("франц", "french", "fra"),
        }.items():
            if any(token in text for token in tokens):
                return key
        return text[:30]

    @staticmethod
    def _language_title(key: str) -> str:
        return {
            "russian": "Русский",
            "english": "Английский",
            "german": "Немецкий",
            "french": "Французский",
        }.get(key, key.capitalize() if key else "Не указан")

    @staticmethod
    def _type_title(key: str) -> str:
        return {
            "journal_article": "Статьи в журналах",
            "book": "Книги",
            "patent": "Патенты",
            "thesis": "Диссертации",
            "unknown": "Не определено",
        }.get(key, key)

    def _author_publications(self, author: Author) -> list[Publication]:
        from sqlalchemy.orm import joinedload

        return (
            self.db.query(Publication)
            .join(PublicationAuthor)
            .options(
                joinedload(Publication.keywords).joinedload(PublicationKeyword.keyword),
            )
            .filter(PublicationAuthor.author_id == author.id)
            .all()
        )

    def _source_breakdown(self, publications: list[Publication]) -> dict:
        """Откуда данные: сколько записей с DOI, EDN, eLIBRARY ID."""
        return {
            "with_doi": sum(1 for p in publications if p.doi),
            "with_edn": sum(1 for p in publications if p.edn),
            "total": len(publications),
        }


def overview_report(db: Session, limit: int = DEFAULT_TOP_LIMIT) -> dict:
    """Сводная аналитика по всей базе (для общего дашборда)."""
    total_publications = db.query(func.count(Publication.id)).scalar() or 0
    total_authors = db.query(func.count(Author.id)).scalar() or 0
    by_year_rows = (
        db.query(Publication.year, func.count(Publication.id))
        .filter(Publication.year.isnot(None))
        .group_by(Publication.year)
        .order_by(Publication.year)
        .all()
    )
    by_type_rows = (
        db.query(Publication.type, func.count(Publication.id))
        .group_by(Publication.type)
        .all()
    )
    top_journals = (
        db.query(Publication.journal_name, func.count(Publication.id))
        .filter(Publication.journal_name.isnot(None))
        .group_by(Publication.journal_name)
        .order_by(func.count(Publication.id).desc())
        .limit(limit)
        .all()
    )
    top_keywords = (
        db.query(Keyword.word, func.count(PublicationKeyword.publication_id))
        .join(PublicationKeyword, PublicationKeyword.keyword_id == Keyword.id)
        .group_by(Keyword.word)
        .order_by(func.count(PublicationKeyword.publication_id).desc())
        .limit(limit)
        .all()
    )
    by_year = ChartSeries(
        key="publications_by_year", title="Публикации по годам", type="bar",
        labels=[str(year) for year, _ in by_year_rows],
        values=[count for _, count in by_year_rows],
    )
    by_type = ChartSeries(
        key="publications_by_type", title="Типы публикаций", type="pie",
        labels=[AnalyticsService._type_title(t or "unknown") for t, _ in by_type_rows],
        values=[count for _, count in by_type_rows],
    )
    journals = ChartSeries(
        key="top_journals", title="Ведущие журналы", type="bar",
        labels=[name for name, _ in top_journals],
        values=[count for _, count in top_journals],
    )
    keywords = ChartSeries(
        key="top_keywords", title="Ключевые слова", type="bar",
        labels=[word for word, _ in top_keywords],
        values=[count for _, count in top_keywords],
    )
    charts = [by_year, by_type, journals, keywords]
    return {
        "summary": {
            "publications_count": total_publications,
            "authors_count": total_authors,
        },
        "datasets": {chart.key: chart.to_dict() for chart in charts if chart.labels},
        "charts": {chart.key: chart.to_chartjs() for chart in charts if chart.labels},
        "available_charts": [chart.key for chart in charts if chart.labels],
    }
