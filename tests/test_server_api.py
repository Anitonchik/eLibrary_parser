from contextlib import contextmanager

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

import main
from app.database import get_db
from app.models.db import Base
from app.parser.publication_parser import RawPublication
from app.api.search import get_author_service
from app.api import search as search_api


@pytest.fixture()
def db_session_factory(tmp_path):
    engine = create_engine(
        f"sqlite:///{tmp_path / 'api_test.db'}",
        connect_args={"check_same_thread": False},
    )
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    yield factory
    Base.metadata.drop_all(engine)
    engine.dispose()


class FakeBrowser:
    def __init__(self):
        import threading
        self.lock = threading.RLock()
        self.driver = object()
        self.logged_in = True

    def ensure_auth(self):
        return True

    def close(self):
        pass


class FakeAuthorService:
    def __init__(self, browser):
        self.browser = browser
        self.searcher = self

    def search(self, query, country=None, town=None, rsci_id=None, search_type="fio"):
        return {
            "status": "ok",
            "authors": [{
                "author_id": 98765,
                "full_name": "Иванов Иван Иванович",
                "organization": "Тестовый университет",
                "publications": 1,
                "citations": 5,
                "h_index": 2,
            }],
            "count": 1,
        }

    def select_author(self, author_id):
        return {"status": "ok", "author_id": author_id, "html_length": 100}

    def search_by_id(self, author_id):
        return [{
            "author_id": author_id,
            "full_name": "Иванов Иван Иванович",
            "organization": "Тестовый университет",
            "publications": 1,
            "citations": 5,
            "h_index": 2,
        }]


class FakePublicationParser:
    def __init__(self, browser, *args, **kwargs):
        self.browser = browser

    def get_publication_ids(self, author_id):
        return [555001]

    def parse_publication(self, pub_id):
        return RawPublication(
            elibrary_id=pub_id,
            edn="ABC123",
            doi="10.1234/example.1",
            title="Тестовая научная публикация",
            pub_type="journal_article",
            year=2024,
            journal_name="Тестовый журнал",
            authors=["Иванов И.И.", "Петров П.П."],
            keywords=["тестирование", "FastAPI"],
            annotation_ru="Аннотация тестовой публикации",
            citations_rinc=7,
            citations_core=2,
            raw_references=["Иванов И.И. Тестовая ссылка // Журнал. 2020. С. 1-5."],
        )


def test_api_search_select_parses_every_publication_synchronously(db_session_factory, monkeypatch):
    factory = db_session_factory

    def override_db():
        db = factory()
        try:
            yield db
        finally:
            db.close()

    main.app.dependency_overrides[get_db] = override_db
    main.app.dependency_overrides[get_author_service] = lambda: FakeAuthorService(main.app.state.browser)
    monkeypatch.setattr(search_api, "PublicationParser", FakePublicationParser)

    with TestClient(main.app) as client:
        main.app.state.browser = FakeBrowser()

        search = client.post("/api/search/author", json={"query": "Иванов", "search_type": "fio"})
        assert search.status_code == 200, search.text
        assert search.json()["count"] == 1

        selected = client.post("/api/search/author/select", json={"author_id": 98765})
        assert selected.status_code == 200, selected.text
        payload = selected.json()
        assert payload["full_name"] == "Иванов Иван Иванович"
        assert payload["parsing"]["status"] == "completed"
        assert payload["parsing"]["total_articles"] == 1
        assert payload["parsing"]["parsed_articles"] == 1
        assert "parse_job_id" not in payload

        schema = client.get("/openapi.json").json()["paths"]
        assert "/api/parse-jobs/{job_id}" not in schema
        assert "/api/authors/{author_id}/parse" not in schema
        assert "/api/authors/{author_id}/parse-all" not in schema

        publications = client.get("/api/authors/98765/publications")
        assert publications.status_code == 200, publications.text
        assert publications.json()["count"] == 1
        publication_id = publications.json()["items"][0]["id"]

        detail = client.get(f"/api/publications/{publication_id}")
        assert detail.status_code == 200, detail.text
        assert detail.json()["doi"] == "10.1234/example.1"
        assert len(detail.json()["authors"]) == 2
        assert "FastAPI" in detail.json()["keywords"]

        analytics = client.get("/api/authors/98765/analytics")
        assert analytics.status_code == 200, analytics.text
        assert analytics.json()["citations_count"] == 7
        assert analytics.json()["top_keywords"]

    main.app.dependency_overrides.clear()


def test_health_and_openapi_without_selenium():
    with TestClient(main.app) as client:
        assert client.get("/health").status_code == 200
        schema = client.get("/openapi.json")
        assert schema.status_code == 200
        assert "/api/search/author" in schema.json()["paths"]


def test_author_search_request_accepts_legacy_and_new_shapes():
    from app.models.search import AuthorSearchRequest
    assert AuthorSearchRequest(surname="Иванов").resolved_query == "Иванов"
    assert AuthorSearchRequest(query="12345", search_type="id").resolved_query == "12345"
    with pytest.raises(Exception):
        AuthorSearchRequest(query="Иванов", search_type="id")


def test_login_reports_missing_selenium_as_service_unavailable(monkeypatch):
    from app.parser.browser import Browser, BrowserUnavailableError
    with TestClient(main.app) as client:
        main.app.state.browser = Browser()
        monkeypatch.setattr(Browser, "start", lambda self: (_ for _ in ()).throw(BrowserUnavailableError("Selenium не установлен")))
        response = client.post("/api/auth/login")
        assert response.status_code == 503
        assert "Selenium" in response.json()["detail"]


def test_analytics_endpoints_return_chart_json(db_session_factory):
    """Эндпоинты аналитики отдают JSON, пригодный для графиков."""
    from app.models.db import Author, Publication, PublicationAuthor

    factory = db_session_factory

    def override_db():
        db = factory()
        try:
            yield db
        finally:
            db.close()

    db = factory()
    author = Author(author_elibrary_id=4242, last_name="Мошкин",
                    name="Михаил", middle_name="Павлович")
    db.add(author)
    db.commit()
    for index, year in enumerate((2020, 2021, 2021), start=1):
        publication = Publication(
            elibrary_id=9000 + index, name=f"Статья {index}",
            type="journal_article", language="русский", year=year,
            citations_rinc=index, journal_name="Журнал",
        )
        db.add(publication)
        db.flush()
        db.add(PublicationAuthor(publication_id=publication.id,
                                 author_id=author.id, author_order=1))
    db.commit()
    db.close()

    main.app.dependency_overrides[get_db] = override_db
    try:
        with TestClient(main.app) as client:
            response = client.get("/api/authors/4242/analytics")
            assert response.status_code == 200, response.text
            payload = response.json()

            # Новый формат: готовые датасеты для диаграмм.
            assert "datasets" in payload and "charts" in payload
            by_year = payload["datasets"]["publications_by_year"]
            assert by_year["labels"] == ["2020", "2021"]
            assert by_year["values"] == [1, 2]
            # Старые поля сохранены для совместимости.
            assert payload["citations_count"] == 6
            assert payload["publications_by_year"] == {"2020": 1, "2021": 2}

            overview = client.get("/api/analytics/overview")
            assert overview.status_code == 200, overview.text
            assert overview.json()["summary"]["publications_count"] == 3

            schema = client.get("/openapi.json").json()["paths"]
            assert "/api/analytics/overview" in schema
            assert "/api/authors/{author_id}/analytics" in schema
    finally:
        main.app.dependency_overrides.pop(get_db, None)


def test_analytics_unknown_author_is_404(db_session_factory):
    factory = db_session_factory

    def override_db():
        db = factory()
        try:
            yield db
        finally:
            db.close()

    main.app.dependency_overrides[get_db] = override_db
    try:
        with TestClient(main.app) as client:
            response = client.get("/api/authors/777777/analytics")
            assert response.status_code == 404
    finally:
        main.app.dependency_overrides.pop(get_db, None)
