from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.models.db import Base, Author, Publication, PublicationAuthor
from app.parser.publication_parser import RawPublication
from app.services.publication_service import ParseService


class RecoveringParser:
    def __init__(self):
        self.fail_second = True

    def get_publication_ids(self, author_id):
        return [1001, 1002, 1003]

    def parse_publication(self, pub_id):
        if pub_id == 1002 and self.fail_second:
            return None
        return RawPublication(
            elibrary_id=pub_id,
            doi=f"10.1000/{pub_id}",
            title=f"Публикация {pub_id}",
            pub_type="journal_article",
            year=2024,
            authors=["ИВАНОВ И.И.", "ПЕТРОВ П.П."],
            keywords=["проверка"],
        )


def test_parse_service_saves_all_publications_without_creating_jobs(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'service.db'}")
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    db = factory()
    parser = RecoveringParser()
    parser.fail_second = False
    service = ParseService(db, parser)

    result = service.run(4321, author_name="Иванов Иван Иванович")
    assert result["status"] == "completed"
    assert result["total_articles"] == 3
    assert result["parsed_articles"] == 3
    assert result["failed_articles"] == 0
    assert db.query(Publication).count() == 3

    author = db.query(Author).filter(Author.author_elibrary_id == 4321).one()
    assert db.query(Author).filter(Author.last_name == "Иванов").count() == 1
    assert db.query(PublicationAuthor).filter(PublicationAuthor.author_id == author.id).count() == 3

    # Повторный выбор/парсинг обновляет существующие записи, не создавая дубликаты.
    again = service.run(4321, author_name="Иванов Иван Иванович")
    assert again["parsed_articles"] == 3
    assert db.query(Publication).count() == 3

    db.close()
    engine.dispose()
