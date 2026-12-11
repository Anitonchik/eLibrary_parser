"""Обслуживание данных: очистка некорректных записей об авторах.

Зачем это нужно
---------------
До исправления парсер иногда сохранял «авторами» обрывки библиографии —
например, диапазоны страниц («107-115», «38-45»). Такие строки остаются в
таблице ``author`` и портят всё, что от неё зависит: список соавторов,
аналитику по типам и топы. Новый код их больше не создаёт, но уже
сохранённые записи нужно убрать.

Утилита работает в два шага: по умолчанию только показывает, что будет
удалено, и удаляет лишь с явным ``apply=True``.

Запуск из командной строки::

    python -m app.services.maintenance            # показать
    python -m app.services.maintenance --apply    # удалить
"""
from __future__ import annotations

import argparse
import logging
from dataclasses import dataclass, field

from sqlalchemy.orm import Session

from app.models.db import (
    Author, OrganizationAuthor, PublicationAuthor,
)
from app.services.name_normalizer import looks_like_person_name

logger = logging.getLogger(__name__)


@dataclass
class CleanupReport:
    """Что найдено и что сделано."""
    invalid_authors: list[dict] = field(default_factory=list)
    deleted_authors: int = 0
    removed_publication_links: int = 0
    removed_organization_links: int = 0
    applied: bool = False

    def to_dict(self) -> dict:
        return {
            "applied": self.applied,
            "invalid_authors": self.invalid_authors,
            "invalid_count": len(self.invalid_authors),
            "deleted_authors": self.deleted_authors,
            "removed_publication_links": self.removed_publication_links,
            "removed_organization_links": self.removed_organization_links,
        }


def find_invalid_authors(db: Session) -> list[Author]:
    """Авторы, чья фамилия не похожа на фамилию человека."""
    return [
        author for author in db.query(Author).all()
        if not _author_name_is_valid(author)
    ]


def _author_name_is_valid(author: Author) -> bool:
    full = " ".join(
        part for part in (author.last_name, author.name, author.middle_name) if part
    )
    if not full.strip():
        return False
    # Фамилия проверяется отдельно: остальные части могут отсутствовать.
    if not looks_like_person_name(author.last_name or ""):
        return False
    if author.name and not looks_like_person_name(f"{author.last_name} {author.name}"):
        return False
    return True


def cleanup_invalid_authors(db: Session, apply: bool = False) -> CleanupReport:
    """Находит (и при ``apply=True`` удаляет) некорректных авторов.

    Удаляются и связи с публикациями/организациями, иначе останутся
    «висячие» строки, а публикация потеряет список соавторов.
    """
    report = CleanupReport(applied=apply)
    for author in find_invalid_authors(db):
        report.invalid_authors.append({
            "id": author.id,
            "author_elibrary_id": author.author_elibrary_id,
            "full_name": " ".join(
                part for part in (author.last_name, author.name, author.middle_name) if part
            ),
            "publications_count": author.publications_count or 0,
        })

    if not apply or not report.invalid_authors:
        return report

    ids = [item["id"] for item in report.invalid_authors]
    report.removed_publication_links = (
        db.query(PublicationAuthor)
        .filter(PublicationAuthor.author_id.in_(ids))
        .delete(synchronize_session=False)
    )
    report.removed_organization_links = (
        db.query(OrganizationAuthor)
        .filter(OrganizationAuthor.author_id.in_(ids))
        .delete(synchronize_session=False)
    )
    report.deleted_authors = (
        db.query(Author).filter(Author.id.in_(ids)).delete(synchronize_session=False)
    )
    db.commit()
    logger.info("Удалено некорректных авторов: %s", report.deleted_authors)
    return report


def main() -> int:  # pragma: no cover - тонкая обёртка над CLI
    logging.basicConfig(level=logging.INFO)
    parser = argparse.ArgumentParser(
        description="Удаление некорректных записей об авторах"
    )
    parser.add_argument("--apply", action="store_true",
                        help="действительно удалить найденные записи")
    args = parser.parse_args()

    from app.database import get_session_factory

    session = get_session_factory()()
    try:
        report = cleanup_invalid_authors(session, apply=args.apply)
    finally:
        session.close()

    data = report.to_dict()
    print(f"Найдено некорректных авторов: {data['invalid_count']}")
    for item in data["invalid_authors"]:
        print(f"  id={item['id']} «{item['full_name']}» "
              f"(публикаций: {item['publications_count']})")
    if args.apply:
        print(f"Удалено авторов: {data['deleted_authors']}, "
              f"связей с публикациями: {data['removed_publication_links']}, "
              f"связей с организациями: {data['removed_organization_links']}")
    elif data["invalid_count"]:
        print("Повторите с ключом --apply, чтобы удалить эти записи.")
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
