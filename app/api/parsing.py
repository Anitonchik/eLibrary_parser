"""Только чтение публикаций, уже сохранённых в БД.

Полный парсинг запускается непосредственно при выборе автора в
POST /api/search/author/select. Эндпоинтов управления задачами нет.
"""
from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.orm import Session, joinedload
from sqlalchemy import or_

from app.database import get_db
from app.services.analytics_service import AnalyticsService, overview_report
from app.models.db import (
    Publication, PublicationAuthor, Author, PublicationKeyword, ParsedReference,
)

router = APIRouter(prefix="/api", tags=["publications"])


@router.get("/authors/{author_id}/publications")
def list_author_publications(
    author_id: int,
    year: int | None = Query(default=None, ge=1800, le=2200),
    q: str | None = Query(default=None, max_length=255),
    journal: str | None = Query(default=None, max_length=255),
    min_citations: int | None = Query(default=None, ge=0),
    skip: int = Query(default=0, ge=0),
    limit: int = Query(default=100, ge=1, le=500),
    sort_by: str = Query(default="year", pattern="^(year|title|citations|id)$"),
    order: str = Query(default="desc", pattern="^(asc|desc)$"),
    db: Session = Depends(get_db),
):
    author = db.query(Author).filter(Author.author_elibrary_id == author_id).one_or_none()
    if author is None:
        raise HTTPException(status_code=404, detail="Автор не найден в локальной базе")
    query = db.query(Publication).join(PublicationAuthor).filter(PublicationAuthor.author_id == author.id)
    if year is not None:
        query = query.filter(Publication.year == year)
    if q:
        query = query.filter(or_(Publication.name.ilike(f"%{q}%"), Publication.doi.ilike(f"%{q}%")))
    if journal:
        query = query.filter(Publication.journal_name.ilike(f"%{journal}%"))
    if min_citations is not None:
        query = query.filter(Publication.citations_rinc >= min_citations)
    total = query.count()
    sort_column = {
        "year": Publication.year,
        "title": Publication.name,
        "citations": Publication.citations_rinc,
        "id": Publication.id,
    }[sort_by]
    sort_column = sort_column.desc() if order == "desc" else sort_column.asc()
    items = query.order_by(sort_column, Publication.id.desc()).offset(skip).limit(limit).all()
    return {
        "author_id": author_id,
        "count": total,
        "skip": skip,
        "limit": limit,
        "items": [
            {
                "id": p.id, "elibrary_id": p.elibrary_id, "edn": p.edn, "doi": p.doi,
                "title": p.name, "type": p.type, "year": p.year, "journal": p.journal_name,
                "volume": p.volume, "issue": p.issue, "pages": p.pages,
                "citations_rinc": p.citations_rinc, "citations_core": p.citations_core,
                "annotation": p.annotation,
            } for p in items
        ],
    }


@router.get("/publications/{publication_id}")
def get_publication(publication_id: int, db: Session = Depends(get_db)):
    publication = db.query(Publication).options(
        joinedload(Publication.authors).joinedload(PublicationAuthor.author),
        joinedload(Publication.keywords).joinedload(PublicationKeyword.keyword),
        joinedload(Publication.references),
        joinedload(Publication.details),
    ).filter(Publication.id == publication_id).one_or_none()
    if publication is None:
        raise HTTPException(status_code=404, detail="Публикация не найдена")
    return {
        "id": publication.id,
        "elibrary_id": publication.elibrary_id,
        "edn": publication.edn,
        "doi": publication.doi,
        "title": publication.name,
        "type": publication.type,
        "language": publication.language,
        "year": publication.year,
        "journal": publication.journal_name,
        "volume": publication.volume,
        "issue": publication.issue,
        "pages": publication.pages,
        "annotation": publication.annotation,
        "citations_rinc": publication.citations_rinc,
        "citations_core": publication.citations_core,
        "details": publication.details.details if publication.details else {},
        "authors": [
            {"id": link.author.id, "full_name": " ".join(
                x for x in (link.author.last_name, link.author.name, link.author.middle_name) if x
            ), "order": link.author_order}
            for link in sorted(publication.authors, key=lambda x: x.author_order or 999)
        ],
        "keywords": [link.keyword.word for link in publication.keywords],
        "references": [
            {"raw_text": ref.raw_text, "authors": ref.authors, "title": ref.title,
             "source": ref.source, "year": ref.year, "volume": ref.volume,
             "issue": ref.issue, "pages": ref.pages, "doi": ref.doi,
             "confidence": ref.confidence}
            for ref in publication.references
        ],
    }


@router.get("/authors/{author_id}/analytics")
def author_analytics(
    author_id: int,
    years: int = Query(default=10, ge=1, le=100),
    top: int = Query(default=10, ge=1, le=50),
    db: Session = Depends(get_db),
):
    """Аналитика по автору в виде, готовом для построения графиков.

    Возвращает ``datasets`` (подписи + значения для каждой диаграммы),
    ``charts`` в формате Chart.js и ``summary`` с покрытием данных.
    """
    author = db.query(Author).filter(Author.author_elibrary_id == author_id).one_or_none()
    if author is None:
        raise HTTPException(status_code=404, detail="Автор не найден в локальной базе")
    service = AnalyticsService(db)
    return service.author_report(author, years_window=years, top_limit=top)


@router.get("/analytics/overview")
def analytics_overview(
    top: int = Query(default=10, ge=1, le=50),
    db: Session = Depends(get_db),
):
    """Сводная аналитика по всей базе: общий дашборд."""
    return overview_report(db, limit=top)
