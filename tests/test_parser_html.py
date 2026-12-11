from app.parser.publication_parser import PublicationParser
from app.parser.author_search import AuthorSearcher


class FakeDriver:
    def __init__(self, pages=None):
        self.pages = pages or {}
        self.page_source = ""
        self.current_url = ""
        self.title = ""

    def get(self, url):
        self.current_url = url
        page = 1
        if "pagenum=" in url:
            page = int(url.split("pagenum=")[-1].split("&")[0])
        elif "item.asp?id=" in url:
            page = 0
        self.page_source = self.pages.get(page, self.pages.get(0, "<html></html>"))

    def get_log(self, _):
        return []

    def find_elements(self, *_):
        return []


def test_author_search_parser_extracts_result_rows():
    html = '''<table><tr id="a12345">
      <td class="midtext" align="left"><b>Иванов Иван Иванович</b><br>Тестовый университет</td>
      <td class="midtext"><a>15</a></td><td class="midtext"><a>42</a></td><td class="midtext"><div>3</div></td>
    </tr></table>'''
    result = AuthorSearcher(None).parse_authors_list(html)
    assert result == [{
        "author_id": 12345,
        "full_name": "Иванов Иван Иванович",
        "organization": "Тестовый университет",
        "publications": 15,
        "citations": 42,
        "h_index": 3,
    }]


def test_publication_id_pagination_collects_all_pages():
    pages = {
        1: '<a href="item.asp?id=100">one</a><a href="author_items.asp?authorid=5&pagenum=2">2</a><a href="author_items.asp?authorid=5&pagenum=3">3</a>',
        2: '<a href="item.asp?id=200">two</a><a href="author_items.asp?authorid=5&pagenum=3">3</a>',
        3: '<a href="item.asp?id=300">three</a><a href="item.asp?id=400">four</a>',
        4: '<html><body>no more items</body></html>',
    }
    parser = PublicationParser(FakeDriver(pages), min_delay=0, max_delay=0, max_retries=1)
    assert parser.get_publication_ids(5) == [100, 200, 300, 400]


def test_publication_parser_extracts_core_fields():
    html = '''<html><table width="580">
      <tr><td>eLIBRARY ID: <a>777</a></td><td>EDN: <a>EDN777</a></td></tr>
      <tr><td>Тип:</td><td><font color="#00008f">Статья в журнале</font></td></tr>
      <tr><td>Том:</td><td><font color="#00008f">12</font></td></tr>
      <tr><td>Номер:</td><td><font color="#00008f">2</font></td></tr>
      <tr><td>Страницы:</td><td><font color="#00008f">10-20</font></td></tr>
      <tr><td>Год:</td><td><font color="#00008f">2023</font></td></tr>
      <tr><td>Цитирований в РИНЦ:</td><td>9</td></tr>
    </table>
    <span class="bigtext">Тестовое название статьи</span>
    <div style="display: inline-block; white-space: nowrap"><b><font color="#00008f">ИВАНОВ И.И.</font></b></div>
    <a href="keyword_items.asp?id=1">Тестовое ключевое слово</a>
    <div id="abstract1"><p>Тестовая аннотация.</p></div></html>'''
    parser = PublicationParser(FakeDriver({0: html}), min_delay=0, max_delay=0, max_retries=1)
    raw = parser.parse_publication(777)
    assert raw is not None
    assert raw.elibrary_id == 777
    assert raw.edn == "EDN777"
    assert raw.title == "Тестовое название статьи"
    # ФИО приводится к обычному регистру и хранится кириллицей.
    assert raw.authors == ["Иванов И.И."]
    assert raw.keywords == ["тестовое ключевое слово"]
    assert raw.annotation_ru == "Тестовая аннотация."
    assert raw.citations_rinc == 9
