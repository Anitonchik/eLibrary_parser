"""Синхронный парсинг и сохранение публикаций автора."""
from __future__ import annotations

import logging
import re
from sqlalchemy import or_
from sqlalchemy.orm import Session

from app.models.db import (
    Publication, PublicationDetails, Author, Organization, OrganizationAuthor,
    PublicationAuthor, Keyword, PublicationKeyword, ParsedReference,
)
from app.parser.publication_parser import PublicationParser, RawPublication
from app.services.nlp_reference_parser import BibliographicReferenceParser

logger = logging.getLogger(__name__)


def _normalize_person_name(full_name: str) -> tuple[str, str | None, str | None]:
    parts = re.sub(r"\s+", " ", (full_name or "").replace("\xa0", " ")).strip().split()
    if not parts:
        return "Unknown", None, None
    surname = parts[0].strip(".,").capitalize()[:100]
    given: list[str] = []
    for token in parts[1:]:
        token = token.strip(".,")
        if not token:
            continue
        letters = re.findall(r"[А-ЯЁ]", token.upper())
        if letters and re.fullmatch(r"(?:[А-ЯЁ]\.?){1,2}", token.upper()):
            given.extend(letter + "." for letter in letters)
        else:
            given.append(token.capitalize()[:100])
    return surname, given[0] if given else None, given[1] if len(given) > 1 else None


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
        pub = Publication(
            elibrary_id=raw.elibrary_id, edn=raw.edn or None, doi=raw.doi or None,
            name=(raw.title or f"Публикация {raw.elibrary_id}")[:255],
            type=raw.pub_type or "unknown", language=raw.language or None,
            year=raw.year or None, annotation=raw.annotation_ru[:5000] or None,
            journal_name=raw.journal_name[:255] or None, volume=raw.volume or None,
            issue=raw.issue or None, pages=raw.pages or None,
            citations_rinc=max(0, raw.citations_rinc or 0),
            citations_core=max(0, raw.citations_core or 0),
        )
        self.db.add(pub)
        self.db.flush()
        if raw.extra:
            self.db.add(PublicationDetails(publication_id=pub.id, details=raw.extra))
        self._sync_authors(pub.id, raw.authors, main_author)
        self._sync_organizations(main_author, raw.affiliations)
        self._sync_keywords(pub.id, raw.keywords)
        self._replace_references(pub.id, raw.raw_references)
        return pub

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
        if raw.extra:
            details = self.db.get(PublicationDetails, pub.id)
            if details is None:
                self.db.add(PublicationDetails(publication_id=pub.id, details=raw.extra))
            else:
                details.details = raw.extra
        if raw.authors:
            self._sync_authors(pub.id, raw.authors, main_author)
        else:
            self._ensure_publication_author(pub.id, main_author.id, 1)
        if raw.affiliations:
            self._sync_organizations(main_author, raw.affiliations)
        if raw.keywords:
            self._sync_keywords(pub.id, raw.keywords)
        if raw.raw_references:
            self._replace_references(pub.id, raw.raw_references)

    def _sync_authors(self, publication_id: int, names: list[str], main_author: Author) -> None:
        desired: dict[int, int] = {}
        for order, full_name in enumerate(names or [], start=1):
            author = self._get_or_create_author_by_name(full_name)
            desired.setdefault(author.id, order)
        desired.setdefault(main_author.id, len(desired) + 1)
        existing = self.db.query(PublicationAuthor).filter(
            PublicationAuthor.publication_id == publication_id
        ).all()
        for link in existing:
            if link.author_id not in desired:
                self.db.delete(link)
        for author_id, order in desired.items():
            link = self.db.get(PublicationAuthor, (publication_id, author_id))
            if link is None:
                self.db.add(PublicationAuthor(publication_id=publication_id, author_id=author_id, author_order=order))
            else:
                link.author_order = order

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
            self.db.add(PublicationAuthor(publication_id=publication_id, author_id=author_id, author_order=order))

    def _ensure_publication_keyword(self, publication_id: int, keyword_id: int) -> None:
        key = self.db.get(PublicationKeyword, (publication_id, keyword_id))
        if key is None:
            self.db.add(PublicationKeyword(publication_id=publication_id, keyword_id=keyword_id))

    def _ensure_author_organization(self, author_id: int, organization_id: int) -> None:
        key = self.db.get(OrganizationAuthor, (author_id, organization_id))
        if key is None:
            self.db.add(OrganizationAuthor(author_id=author_id, organization_id=organization_id))

    def _get_or_create_author(self, elibrary_id: int, full_name: str | None = None) -> Author:
        author = self.db.query(Author).filter(Author.author_elibrary_id == elibrary_id).one_or_none()
        if author is None:
            if not full_name:
                raise ValueError("Автор не найден в БД. Сначала выполните поиск и выбор автора либо передайте author_name")
            author = self._get_or_create_author_by_name(full_name)
            author.author_elibrary_id = elibrary_id
        elif full_name:
            author.last_name, author.name, author.middle_name = _normalize_person_name(full_name)
        self.db.commit()
        self.db.refresh(author)
        return author

    def _get_or_create_author_by_name(self, full_name: str) -> Author:
        last, first, middle = _normalize_person_name(full_name)
        author = self.db.query(Author).filter(
            Author.last_name == last, Author.name == first, Author.middle_name == middle
        ).first()
        # В профиле eLIBRARY часто хранится полное имя, а в карточке публикации
        # только инициалы. Сопоставляем их по фамилии и первым буквам, чтобы не
        # создавать второго автора для одного и того же человека.
        if author is None and (first or middle):
            candidates = self.db.query(Author).filter(Author.last_name == last).all()
            def initial(value: str | None) -> str:
                return (value or "").replace(".", "").strip()[:1].upper()
            for candidate in candidates:
                first_match = not first or initial(candidate.name) == initial(first)
                middle_match = not middle or initial(candidate.middle_name) == initial(middle)
                if first_match and middle_match:
                    author = candidate
                    break
        if author is None:
            author = Author(last_name=last, name=first, middle_name=middle)
            self.db.add(author)
            self.db.flush()
        return author

    def _get_or_create_org(self, name: str) -> Organization:
        organization = self.db.query(Organization).filter(Organization.name == name).one_or_none()
        if organization is None:
            organization = Organization(name=name)
            self.db.add(organization)
            self.db.flush()
        return organization
