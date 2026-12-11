from sqlalchemy import (
    Column, BigInteger, String, Integer, DateTime, ForeignKey,
    UniqueConstraint, Index, func
)
from sqlalchemy import JSON, Table, MetaData
from sqlalchemy.dialects.postgresql import JSONB
JSON_TYPE = JSON().with_variant(JSONB, "postgresql")
ID_TYPE = BigInteger().with_variant(Integer, "sqlite")
from sqlalchemy.orm import relationship, DeclarativeBase


class Base(DeclarativeBase):
    pass


class Author(Base):
    __tablename__ = "author"

    id = Column(ID_TYPE, primary_key=True, autoincrement=True)
    author_elibrary_id = Column(BigInteger, unique=True, nullable=True, comment="ID профиля на eLibrary")
    last_name = Column(String(100), nullable=False)
    name = Column(String(100), nullable=True)
    middle_name = Column(String(100), nullable=True)
    publications_count = Column(Integer, default=0)
    citations_count = Column(Integer, default=0)
    h_index = Column(Integer, default=0)
    create_date = Column(DateTime, server_default=func.now())
    update_date = Column(DateTime, server_default=func.now(), onupdate=func.now())

    organizations = relationship("Organization", secondary="organization_author", back_populates="authors")
    publications = relationship("PublicationAuthor", back_populates="author")


class Organization(Base):
    __tablename__ = "organization"

    id = Column(ID_TYPE, primary_key=True, autoincrement=True)
    name = Column(String(255), unique=True, nullable=False)

    authors = relationship("Author", secondary="organization_author", back_populates="organizations")


class OrganizationAuthor(Base):
    """Связь автор ↔ организация (многие-ко-многим)"""
    __tablename__ = "organization_author"

    author_id = Column(BigInteger, ForeignKey("author.id"), primary_key=True)
    organization_id = Column(BigInteger, ForeignKey("organization.id"), primary_key=True)


class Publication(Base):
    __tablename__ = "publication"

    id = Column(ID_TYPE, primary_key=True, autoincrement=True)
    elibrary_id = Column(BigInteger, unique=True, nullable=False, comment="eLIBRARY ID")
    # EDN — короткий код eLIBRARY, но исторически в это поле попадал
    # текст ячейки. 50 символов с запасом исключают отказ вставки.
    edn = Column(String(50), nullable=True, unique=True)
    doi = Column(String(255), nullable=True, unique=True)
    name = Column(String(255), nullable=False)
    type = Column(String(255), nullable=False, comment="journal_article / book / patent / thesis")
    language = Column(String(100), nullable=True)
    year = Column(Integer, nullable=True)
    annotation = Column(String(5000), nullable=True)
    # --- поля для журнальных статей ---
    journal_name = Column(String(255), nullable=True)
    volume = Column(String(50), nullable=True)
    issue = Column(String(50), nullable=True)
    pages = Column(String(50), nullable=True)
    # --- библиометрика ---
    citations_rinc = Column(Integer, default=0)
    citations_core = Column(Integer, default=0)
    create_date = Column(DateTime, server_default=func.now())
    update_date = Column(DateTime, server_default=func.now(), onupdate=func.now())

    details = relationship("PublicationDetails", back_populates="publication", uselist=False)
    authors = relationship("PublicationAuthor", back_populates="publication")
    keywords = relationship("PublicationKeyword", back_populates="publication")
    references = relationship("ParsedReference", back_populates="publication")


class PublicationDetails(Base):
    """Специфичные атрибуты по типам публикаций (книги, патенты и т.д.)"""
    __tablename__ = "publication_details"

    publication_id = Column(BigInteger, ForeignKey("publication.id"), primary_key=True)
    details = Column(JSON_TYPE, nullable=False, default=dict)

    publication = relationship("Publication", back_populates="details")


class PublicationAuthor(Base):
    __tablename__ = "publication_author"

    publication_id = Column(BigInteger, ForeignKey("publication.id"), primary_key=True)
    author_id = Column(BigInteger, ForeignKey("author.id"), primary_key=True)
    author_order = Column(Integer, default=1, comment="Порядок автора в списке")

    publication = relationship("Publication", back_populates="authors")
    author = relationship("Author", back_populates="publications")


class Keyword(Base):
    __tablename__ = "keyword"

    id = Column(ID_TYPE, primary_key=True, autoincrement=True)
    word = Column(String(1000), unique=True, nullable=False)

    publications = relationship("PublicationKeyword", back_populates="keyword")


class PublicationKeyword(Base):
    __tablename__ = "publication_keyword"

    publication_id = Column(BigInteger, ForeignKey("publication.id"), primary_key=True)
    keyword_id = Column(BigInteger, ForeignKey("keyword.id"), primary_key=True)

    publication = relationship("Publication", back_populates="keywords")
    keyword = relationship("Keyword", back_populates="publications")


class ParsedReference(Base):
    """Результат NLP-разбора библиографической ссылки"""
    __tablename__ = "parsed_reference"

    id = Column(ID_TYPE, primary_key=True, autoincrement=True)
    publication_id = Column(BigInteger, ForeignKey("publication.id"), nullable=False)
    raw_text = Column(String(2000), nullable=False, comment="Исходная строка ссылки")
    authors = Column(JSON_TYPE, nullable=True, comment="['Иванов И.И.', 'Петров П.П.']")
    title = Column(String(500), nullable=True)
    source = Column(String(255), nullable=True, comment="Журнал / сборник / издательство")
    year = Column(Integer, nullable=True)
    volume = Column(String(50), nullable=True)
    issue = Column(String(50), nullable=True)
    pages = Column(String(50), nullable=True)
    doi = Column(String(255), nullable=True)
    confidence = Column(Integer, nullable=True, comment="Уверенность модели 0-100")

    publication = relationship("Publication", back_populates="references")
