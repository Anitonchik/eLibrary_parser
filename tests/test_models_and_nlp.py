from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.models.db import Base, Author, Publication, PublicationAuthor
from app.services.nlp_reference_parser import BibliographicReferenceParser


def test_schema_can_be_created_on_sqlite():
    engine = create_engine('sqlite:///:memory:')
    Base.metadata.create_all(engine)
    session = sessionmaker(bind=engine)()
    author = Author(last_name='Иванов')
    session.add(author)
    session.flush()
    publication = Publication(elibrary_id=123456, name='Тестовая статья', type='journal_article')
    session.add(publication)
    session.flush()
    session.add(PublicationAuthor(publication_id=publication.id, author_id=author.id, author_order=1))
    session.commit()
    assert session.query(Publication).count() == 1
    session.close()


def test_reference_parser_extracts_author_title_and_year():
    parser = BibliographicReferenceParser()
    result = parser.parse('Иванов И.И. Название статьи // Научный журнал. 2020. С. 1-5.')
    assert result.authors == ['Иванов И.И.']
    assert result.title == 'Название статьи'
    assert result.source == 'Научный журнал'
    assert result.year == 2020
    assert result.pages == '1-5'
