import logging
from app.parser.author_search import AuthorSearcher

logger = logging.getLogger(__name__)


class AuthorService:
    def __init__(self, browser):
        self.browser = browser
        self.searcher = AuthorSearcher(browser)

    def search(self, query: str, country: str | None = None,
               town: str | None = None, rsci_id: str | None = None,
               search_type: str = "fio") -> dict:
        if not self.browser.ensure_auth():
            raise RuntimeError("Не удалось авторизоваться в eLIBRARY")
        authors = self.searcher.search(query, country, town, rsci_id, search_type)
        return {"status": "ok", "authors": authors, "count": len(authors)}

    def select_author(self, author_id: int) -> dict:
        if not self.browser.ensure_auth():
            raise RuntimeError("Не удалось авторизоваться в eLIBRARY")
        html = self.searcher.select_author(author_id)
        return {"status": "ok", "author_id": author_id, "html_length": len(html)}
