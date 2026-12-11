"""Синхронный парсинг и сохранение публикаций автора.

Ключевые правила сохранения соавторов:

* у каждого автора карточки публикации парсер пытается определить eLIBRARY ID
  профиля (наведение на плашку автора);
* если ID найден — сначала ищем автора в БД **по ``author.author_elibrary_id``**
  и только при отсутствии совпадения создаём новую запись;
* ФИО всегда сохраняется кириллицей, поэтому «Moshkin M.P.» и «МОШКИН М.П.» —
  это один и тот же автор с одним и тем же ID;
* если ID определить не удалось, автор ищется по нормализованному ФИО и только
  потом создаётся. Позже, когда ID станет известен, запись «поднимется» —
  фамилия будет обновлена, а не продублирована.
"""
from __future__ import annotations

import logging
import re
from sqlalchemy import or_
from sqlalchemy.orm import Session

from app.models.db import (
    Publication, PublicationDetails, Author, Organization, OrganizationAuthor,
    PublicationAuthor, Keyword, PublicationKeyword, ParsedReference,
)
from app.parser.publication_parser import PublicationParser, RawPublication, RawAuthor
from app.services.name_normalizer import (
    complete_name,
    looks_like_person_name,
    normalize_person_name,
    normalize_person_fio,
)
from app.services.nlp_reference_parser import BibliographicReferenceParser

logger = logging.getLogger(__name__)

#: Подписи, которые не должны попадать в поле «Страницы».
_PAGES_JUNK_RE = re.compile(r"^(?:с\.?|страниц[аы]?|pp?\.?)$", re.I)


def _normalize_person_name(full_name: str) -> tuple[str, str | None, str | None]:
    """Совместимость со старым кодом: ФИО → (фамилия, имя, отчество)."""
    return normalize_person_name(full_name)


class ParseService:
    def __init__(self, db: Session, parser: PublicationParser):
        self.db = db
        self.parser = parser
        self.nlp = BibliographicReferenceParser()

    def run(self, author_id: int, author_name: str | None = None) -> dict:
        """Синхронно загружает и сохраняет все публикации автора.

        Никаких фоновых задач или записей ParseJob не создаётся. Каждая статья
        фиксируется отдельной транзакцией, поэтому ошибка одной карточки не
        удаляет уже сохранённые публикации.
        """
        if int(author_id) <= 0:
            raise ValueError("Некорректный ID автора eLIBRARY")

        author = self._get_or_create_author(int(author_id), author_name)
        publication_ids = list(dict.fromkeys(
            int(value) for value in self.parser.get_publication_ids(int(author_id))
        ))
        parsed = 0
        failed: list[dict[str, str | int]] = []
        # Сквозной кэш «ФИО → eLIBRARY ID»: не наводим курсор на одних и тех
        # же соавторов повторно в каждой статье.
        author_id_cache = getattr(self.parser, "author_id_cache", None)
        if author_id_cache is None:
            author_id_cache = {}
            self.parser.author_id_cache = author_id_cache
        author_id_cache.setdefault(
            self._cache_key(author.last_name, author.name, author.middle_name),
            int(author_id),
        )

        for publication_id in publication_ids:
            try:
                raw = self.parser.parse_publication(publication_id)
                if raw is None:
                    raise RuntimeError("страница публикации недоступна или не загружена")
                if not raw.elibrary_id:
                    raw.elibrary_id = publication_id
                if not raw.title:
                    raise ValueError("на странице не найдено название публикации")

                existing = self._find_existing(raw)
                if existing is None:
                    self._create_pub(raw, author)
                else:
                    self._update_pub(existing, raw, author)
                    self._ensure_publication_author(existing.id, author.id, 1)
                self.db.commit()
                parsed += 1
            except Exception as exc:
                self.db.rollback()
                logger.exception("Ошибка обработки публикации %s", publication_id)
                failed.append({"elibrary_id": publication_id, "error": str(exc)[:500]})

        return {
            "author_id": int(author_id),
            "total_articles": len(publication_ids),
            "parsed_articles": parsed,
            "failed_articles": len(failed),
            "failed": failed,
            "status": "completed" if not failed else "partially_completed",
        }

    # ═══════════════════════════════════════════════════════════════
    #  Публикации
    # ═══════════════════════════════════════════════════════════════

    def _find_existing(self, raw: RawPublication) -> Publication | None:
        conditions = [Publication.elibrary_id == raw.elibrary_id]
        if raw.edn:
            conditions.append(Publication.edn == raw.edn)
        if raw.doi:
            conditions.append(Publication.doi == raw.doi)
        matches = self.db.query(Publication).filter(or_(*conditions)).all()
        if len(matches) > 1:
            identifiers = [item.elibrary_id for item in matches]
            raise ValueError(f"Конфликт идентификаторов DOI/EDN/eLIBRARY ID: записи {identifiers}")
        return matches[0] if matches else None

    def _create_pub(self, raw: RawPublication, main_author: Author) -> Publication:
        # journal_name / volume / issue / pages — колонки основной таблицы.
        # У книг, патентов и диссертаций этих полей нет, поэтому они остаются
        # пустыми: объём («Число страниц») и ISBN идут в publication_details.
        is_journal = (raw.pub_type or "") == "journal_article"
        pub = Publication(
            elibrary_id=raw.elibrary_id, edn=raw.edn or None, doi=raw.doi or None,
            name=(raw.title or f"Публикация {raw.elibrary_id}")[:255],
            type=raw.pub_type or "unknown", language=raw.language or None,
            year=raw.year or None, annotation=raw.annotation_ru[:5000] or None,
            journal_name=(raw.journal_name[:255] or None) if is_journal else None,
            volume=(raw.volume or None) if is_journal else None,
            issue=(raw.issue or None) if is_journal else None,
            pages=(raw.pages or None) if is_journal else None,
            citations_rinc=max(0, raw.citations_rinc or 0),
            citations_core=max(0, raw.citations_core or 0),
        )
        self.db.add(pub)
        self.db.flush()
        details = self._build_details_payload(raw)
        if details:
            self.db.add(PublicationDetails(publication_id=pub.id, details=details))
        self._sync_authors(pub.id, raw, main_author)
        self._sync_organizations(main_author, raw.affiliations)
        self._sync_keywords(pub.id, raw.keywords)
        self._replace_references(pub.id, raw.raw_references)
        return pub

    @staticmethod
    def _build_details_payload(raw: RawPublication) -> dict:
        """Отделяет «специфичные» атрибуты от полей основной таблицы.

        Даже если парсер положил в ``extra`` страницы/том/год, в
        ``publication_details`` они не попадут: эти значения хранятся в
        колонках ``publication``. Так исправляется ситуация, когда в деталях
        оказывались страницы вместо специфичных данных.
        """
        core_keys = {
            "pages", "volume", "issue", "journal_name", "udc", "year",
            "name", "title", "type", "language", "annotation", "doi", "edn",
            "elibrary_id", "citations_rinc", "citations_core",
        }
        details = {
            key: value for key, value in (raw.extra or {}).items()
            if key not in core_keys and value not in (None, "")
        }
        return details

    def _update_pub(self, pub: Publication, raw: RawPublication, main_author: Author) -> None:
        pub.edn = raw.edn or pub.edn
        pub.doi = raw.doi or pub.doi
        pub.name = (raw.title or pub.name)[:255]
        pub.type = raw.pub_type or pub.type
        pub.language = raw.language or pub.language
        pub.year = raw.year or pub.year
        pub.annotation = raw.annotation_ru[:5000] or pub.annotation
        pub.journal_name = raw.journal_name[:255] or pub.journal_name
        pub.volume = raw.volume or pub.volume
        pub.issue = raw.issue or pub.issue
        pub.pages = raw.pages or pub.pages
        pub.citations_rinc = max(0, raw.citations_rinc or 0)
        pub.citations_core = max(0, raw.citations_core or 0)
        payload = self._build_details_payload(raw)
        if payload:
            details = self.db.get(PublicationDetails, pub.id)
            if details is None:
                self.db.add(PublicationDetails(publication_id=pub.id, details=payload))
            else:
                details.details = payload
        if self._has_author_records(raw):
            self._sync_authors(pub.id, raw, main_author)
        else:
            self._ensure_publication_author(pub.id, main_author.id, 1)
        if raw.affiliations:
            self._sync_organizations(main_author, raw.affiliations)
        if raw.keywords:
            self._sync_keywords(pub.id, raw.keywords)
        if raw.raw_references:
            self._replace_references(pub.id, raw.raw_references)

    @staticmethod
    def _has_author_records(raw: RawPublication) -> bool:
        records = getattr(raw, "author_records", None)
        if records:
            return True
        return bool(getattr(raw, "authors", None))

    # ═══════════════════════════════════════════════════════════════
    #  Авторы
    # ═══════════════════════════════════════════════════════════════

    def _author_records(self, raw: RawPublication) -> list[RawAuthor]:
        """Список авторов публикации без мусорных значений.

        В таблицу авторов не должны попадать диапазоны страниц, годы и
        прочие обрывки, которые иногда оказываются на месте имени.
        """
        records = list(getattr(raw, "author_records", None) or [])
        if not records:
            records = [
                RawAuthor(full_name=normalize_person_fio(name) or name)
                for name in (getattr(raw, "authors", None) or [])
                if name and name.strip()
            ]

        cleaned: list[RawAuthor] = []
        seen: set[int] = set()
        for record in records:
            name = (record.full_name or "").strip()
            if not looks_like_person_name(name):
                if name:
                    logger.warning("Пропущено невалидное имя автора: %r", name)
                continue
            author_id = getattr(record, "elibrary_id", None)
            if author_id:
                if author_id in seen:
                    continue
                seen.add(author_id)
            cleaned.append(record)
        return cleaned

    def _sync_authors(self, publication_id: int, raw: RawPublication,
                      main_author: Author) -> None:
        """Привязывает к публикации уникальных авторов.

        Дедупликация выполняется **только** по ``author_elibrary_id``, если он
        известен. Благодаря этому «Moshkin M.P.» и «МОШКИН М.П.» не создают
        двух записей: оба варианта находят одного и того же автора по его
        eLIBRARY ID.
        """
        desired: dict[int, tuple[int, RawAuthor]] = {}
        for order, record in enumerate(self._author_records(raw), start=1):
            author = self._resolve_author(record)
            if author is None:
                continue
            if author.id in desired:
                # Тот же автор встретился дважды (рус/англ версии) — порядок
                # сохраняем по первому вхождению.
                continue
            desired[author.id] = (order, record)

        if main_author.id not in desired:
            main_name = " ".join(
                x for x in (main_author.last_name, main_author.name, main_author.middle_name) if x
            )
            desired[main_author.id] = (
                len(desired) + 1,
                RawAuthor(full_name=normalize_person_fio(main_name), elibrary_id=None),
            )

        existing = self.db.query(PublicationAuthor).filter(
            PublicationAuthor.publication_id == publication_id
        ).all()
        for link in existing:
            if link.author_id not in desired:
                self.db.delete(link)
        for author_id, (order, _record) in desired.items():
            link = self.db.get(PublicationAuthor, (publication_id, author_id))
            if link is None:
                self.db.add(PublicationAuthor(
                    publication_id=publication_id, author_id=author_id, author_order=order
                ))
            else:
                link.author_order = order

    def _resolve_author(self, record: RawAuthor) -> Author | None:
        """Находит автора по eLIBRARY ID, а при его отсутствии — по ФИО."""
        full_name = record.full_name or ""
        if not full_name.strip():
            return None

        elibrary_id = getattr(record, "elibrary_id", None)
        if elibrary_id and elibrary_id > 0:
            author = self._find_by_elibrary_id(int(elibrary_id))
            if author is not None:
                self._refresh_author_name(author, full_name)
                return author
            # ID известен, но в БД такого автора ещё нет: сначала пробуем
            # «усыновить» запись, созданную ранее по ФИО без ID.
            author = self._find_by_name(full_name, allow_surname_only=False)
            if author is not None and author.author_elibrary_id in (None, int(elibrary_id)):
                author.author_elibrary_id = int(elibrary_id)
                self._refresh_author_name(author, full_name)
                return author
            if author is not None and author.author_elibrary_id not in (None, int(elibrary_id)):
                # Фамилия совпала, но это другой человек — не склеиваем.
                author = None
            if author is None:
                author = Author(
                    author_elibrary_id=int(elibrary_id),
                    **_split_for_columns(full_name),
                )
                self.db.add(author)
                self.db.flush()
            return author

        return self._get_or_create_author_by_name(full_name)

    def _find_by_elibrary_id(self, elibrary_id: int) -> Author | None:
        return self.db.query(Author).filter(
            Author.author_elibrary_id == elibrary_id
        ).one_or_none()

    def _find_by_name(self, full_name: str, allow_surname_only: bool = True) -> Author | None:
        last, first, middle = normalize_person_name(full_name)
        author = self.db.query(Author).filter(
            Author.last_name == last,
            Author.name == first,
            Author.middle_name == middle,
        ).first()
        if author is not None:
            return author

        candidates = self.db.query(Author).filter(Author.last_name == last).all()
        if not candidates:
            return None

        def initial(value: str | None) -> str:
            return (value or "").replace(".", "").strip()[:1].upper()

        # Инициалы в карточке («МОШКИН М.П.») и полное имя в БД
        # («Мошкин Михаил Павлович») — это один человек.
        for candidate in candidates:
            if not first:
                if allow_surname_only:
                    return candidate
                continue
            if initial(candidate.name) != initial(first):
                continue
            candidate_middle = initial(candidate.middle_name)
            incoming_middle = initial(middle)
            if candidate_middle and incoming_middle and candidate_middle != incoming_middle:
                continue
            return candidate
        return None

    def _get_or_create_author(self, elibrary_id: int, full_name: str | None = None) -> Author:
        """Находит автора профиля строго по eLIBRARY ID.

        Если записи ещё нет, она не создаётся «вслепую» по фамилии: сначала
        ищется «бездомная» запись без ID (могла появиться раньше из карточки
        статьи), и только затем создаётся новая.
        """
        author = self._find_by_elibrary_id(elibrary_id)
        if author is None:
            if not full_name:
                raise ValueError(
                    "Автор не найден в БД. Сначала выполните поиск и выбор автора "
                    "либо передайте author_name"
                )
            author = self._find_by_name(full_name, allow_surname_only=False)
            if author is not None and author.author_elibrary_id not in (None, elibrary_id):
                author = None
            if author is None:
                author = Author(**_split_for_columns(full_name))
                self.db.add(author)
                self.db.flush()
            author.author_elibrary_id = elibrary_id
        if full_name:
            self._refresh_author_name(author, full_name)
        self.db.commit()
        self.db.refresh(author)
        return author

    def _get_or_create_author_by_name(self, full_name: str) -> Author:
        author = self._find_by_name(full_name)
        if author is None:
            author = Author(**_split_for_columns(full_name))
            self.db.add(author)
            self.db.flush()
        return author

    @staticmethod
    def _refresh_author_name(author: Author, full_name: str) -> None:
        """Обновляет кириллическое ФИО, не затирая полное имя инициалами.

        В БД может уже лежать «Мошкин Михаил Павлович», а из карточки статьи
        приходит «МОШКИН М.П.». Такое «уточнение» ухудшает данные, поэтому
        короткую форму без имени не применяем.
        """
        last, first, middle = normalize_person_name(full_name)
        if not last or last == "Unknown" or not looks_like_person_name(full_name):
            return

        current = " ".join(
            x for x in (author.last_name, author.name, author.middle_name) if x
        )
        # Не затираем полное ФИО инициалами: «Мошкин Михаил Павлович»
        # информативнее, чем «МОШКИН М.П.» из карточки статьи.
        best = complete_name(current, full_name)
        best_last, best_first, best_middle = normalize_person_name(best)
        if not best_last or best_last == "Unknown":
            return
        author.last_name = best_last
        author.name = best_first
        author.middle_name = best_middle

    @staticmethod
    def _cache_key(last_name: str | None, name: str | None, middle_name: str | None) -> str:
        def initial(value: str | None) -> str:
            return (value or "").replace(".", "").strip()[:1].upper()
        return f"{(last_name or '').lower()}|{initial(name)}|{initial(middle_name)}"

    # ═══════════════════════════════════════════════════════════════
    #  Организации, ключевые слова, ссылки
    # ═══════════════════════════════════════════════════════════════

    def _sync_organizations(self, author: Author, affiliations: list[str]) -> None:
        # eLIBRARY часто публикует аффилиации общим списком без надёжной привязки
        # к каждому соавтору. Не приписываем их всем соавторам.
        for affiliation in dict.fromkeys(x.strip() for x in affiliations or [] if x.strip()):
            organization = self._get_or_create_org(affiliation[:255])
            self._ensure_author_organization(author.id, organization.id)

    def _sync_keywords(self, publication_id: int, values: list[str]) -> None:
        desired_ids: set[int] = set()
        for value in dict.fromkeys(x.strip() for x in values or [] if x.strip()):
            keyword = self.db.query(Keyword).filter(Keyword.word == value[:1000]).one_or_none()
            if keyword is None:
                keyword = Keyword(word=value[:1000])
                self.db.add(keyword)
                self.db.flush()
            desired_ids.add(keyword.id)
        if not values:
            return
        self.db.query(PublicationKeyword).filter(
            PublicationKeyword.publication_id == publication_id,
            PublicationKeyword.keyword_id.notin_(desired_ids) if desired_ids else True,
        ).delete(synchronize_session=False)
        for keyword_id in desired_ids:
            self._ensure_publication_keyword(publication_id, keyword_id)

    def _replace_references(self, publication_id: int, raw_references: list[str]) -> None:
        self.db.query(ParsedReference).filter(
            ParsedReference.publication_id == publication_id
        ).delete(synchronize_session=False)
        for ref in self.nlp.parse_batch(raw_references or []):
            self.db.add(ParsedReference(
                publication_id=publication_id, raw_text=ref.raw_text[:2000],
                authors=ref.authors or None, title=ref.title[:500] or None,
                source=ref.source[:255] or None, year=ref.year, volume=ref.volume,
                issue=ref.issue, pages=ref.pages, doi=ref.doi,
                confidence=ref.confidence,
            ))

    def _ensure_publication_author(self, publication_id: int, author_id: int, order: int) -> None:
        link = self.db.get(PublicationAuthor, (publication_id, author_id))
        if link is None:
            self.db.add(PublicationAuthor(
                publication_id=publication_id, author_id=author_id, author_order=order
            ))

    def _ensure_publication_keyword(self, publication_id: int, keyword_id: int) -> None:
        key = self.db.get(PublicationKeyword, (publication_id, keyword_id))
        if key is None:
            self.db.add(PublicationKeyword(
                publication_id=publication_id, keyword_id=keyword_id
            ))

    def _ensure_author_organization(self, author_id: int, organization_id: int) -> None:
        key = self.db.get(OrganizationAuthor, (author_id, organization_id))
        if key is None:
            self.db.add(OrganizationAuthor(
                author_id=author_id, organization_id=organization_id
            ))

    def _get_or_create_org(self, name: str) -> Organization:
        organization = self.db.query(Organization).filter(
            Organization.name == name
        ).one_or_none()
        if organization is None:
            organization = Organization(name=name)
            self.db.add(organization)
            self.db.flush()
        return organization


def _split_for_columns(full_name: str) -> dict:
    """ФИО → набор колонок модели :class:`Author`."""
    last, first, middle = normalize_person_name(full_name)
    return {
        "last_name": (last or "Unknown")[:100],
        "name": first[:100] if first else None,
        "middle_name": middle[:100] if middle else None,
    }
