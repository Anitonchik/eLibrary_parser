from fastapi import APIRouter, HTTPException, Depends, Request
from sqlalchemy.orm import Session

from app.database import get_db
from app.models.db import Author, Organization
from app.parser.browser import BrowserTimeoutError, BrowserUnavailableError
from app.models.search import (
    AuthorSearchRequest, AuthorSearchResponse, AuthorSelectRequest,
    AuthorSelectResponse,
)
from app.services.author_service import AuthorService
from app.parser.publication_parser import PublicationParser
from app.services.publication_service import ParseService
from config import get_settings

router = APIRouter(prefix="/api/search", tags=["search"])


def get_author_service(request: Request) -> AuthorService:
    browser = getattr(request.app.state, "browser", None)
    if browser is None:
        raise HTTPException(status_code=503, detail="Браузер не инициализирован")
    return AuthorService(browser)


def _clean_error(exc: Exception, action: str) -> str:
    """Короткое человеческое сообщение вместо стектрейса WebDriver.

    Selenium прикладывает к ошибке десятки строк «(No symbol) [0x...]».
    Пользователю нужно API, а не внутренности Chrome.
    """
    text = str(exc)
    if "(No symbol)" in text or "Stacktrace:" in text:
        first_line = text.split("\n", 1)[0].strip()
        return (
            f"Ошибка {action}: браузер не ответил ({first_line}). "
            "Сессия Chrome перезапускается автоматически — повторите запрос"
        )
    return f"Ошибка {action} на eLIBRARY: {text}"


def _save_author(db: Session, item: dict) -> Author:
    author_id = int(item["author_id"])
    author = db.query(Author).filter(Author.author_elibrary_id == author_id).one_or_none()
    name = str(item.get("full_name") or "").strip()
    parts = name.split()
    if author is None:
        author = Author(
            author_elibrary_id=author_id,
            last_name=(parts[0] if parts else f"Автор {author_id}")[:100],
            name=(parts[1] if len(parts) > 1 else None),
            middle_name=(parts[2] if len(parts) > 2 else None),
        )
        db.add(author)
    elif name:
        author.last_name = parts[0][:100]
        author.name = parts[1][:100] if len(parts) > 1 else None
        author.middle_name = parts[2][:100] if len(parts) > 2 else None
    author.publications_count = int(item.get("publications") or 0)
    author.citations_count = int(item.get("citations") or 0)
    author.h_index = int(item.get("h_index") or 0)
    organization_name = str(item.get("organization") or "").strip()
    if organization_name:
        organization = db.query(Organization).filter(Organization.name == organization_name[:255]).one_or_none()
        if organization is None:
            organization = Organization(name=organization_name[:255])
            db.add(organization)
            db.flush()
        if organization not in author.organizations:
            author.organizations.append(organization)
    db.commit()
    db.refresh(author)
    return author


@router.post("/author", response_model=AuthorSearchResponse)
def search_author(body: AuthorSearchRequest, request: Request,
                  service: AuthorService = Depends(get_author_service)):
    try:
        with service.browser.lock:
            result = service.search(
                body.resolved_query, body.country, body.town, body.rsci_id, body.search_type
            )
        cache = getattr(request.app.state, "author_search_cache", {})
        for item in result["authors"]:
            cache[str(item["author_id"])] = item
        request.app.state.author_search_cache = cache
        return result
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except BrowserUnavailableError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except BrowserTimeoutError as exc:
        # Не 502 со стектрейсом Chrome: таймаут рендерера — повторяемая
        # ситуация (медленная сеть, зависший браузер), а не отказ сервиса.
        raise HTTPException(status_code=504, detail=str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=401, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=502, detail=_clean_error(exc, "поиска автора")) from exc


@router.post("/author/select", response_model=AuthorSelectResponse)
def select_author(body: AuthorSelectRequest, request: Request,
                  service: AuthorService = Depends(get_author_service),
                  db: Session = Depends(get_db)):
    try:
        cache = getattr(request.app.state, "author_search_cache", {})
        with service.browser.lock:
            result = service.select_author(body.author_id)
            item = cache.get(str(body.author_id))
            if item is None:
                matches = service.searcher.search_by_id(body.author_id)
                if not matches:
                    raise LookupError(f"Автор с ID {body.author_id} не найден")
                item = matches[0]

            author = _save_author(db, item)
            author_name = str(item.get("full_name") or " ".join(
                x for x in (author.last_name, author.name, author.middle_name) if x
            ))
            result["full_name"] = author_name

            # Полный парсинг выполняется синхронно в рамках выбора автора.
            # Очередей, фоновых задач, job_id и task-эндпоинтов нет.
            settings = get_settings()
            if service.browser.driver is None:
                raise BrowserUnavailableError(
                    "Браузер не запущен. Сначала выполните авторизацию через /api/auth/login"
                )
            if not service.browser.ensure_auth():
                raise RuntimeError("Нет авторизованной сессии eLIBRARY")
            parser = PublicationParser(
                service.browser.driver,
                settings.parsing_delay_min,
                settings.parsing_delay_max,
                settings.max_retry_attempts,
                resolve_author_ids=settings.elibrary_resolve_author_ids,
            )
            parser.HOVER_WAIT = settings.author_hover_wait
            parse_result = ParseService(db, parser).run(
                author.author_elibrary_id, author_name=author_name
            )

        result["parsing"] = parse_result
        return result
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except BrowserUnavailableError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except BrowserTimeoutError as exc:
        raise HTTPException(status_code=504, detail=str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=401, detail=str(exc)) from exc
    except Exception as exc:
        db.rollback()
        raise HTTPException(
            status_code=502,
            detail=_clean_error(exc, "выбора автора и загрузки публикаций"),
        ) from exc
