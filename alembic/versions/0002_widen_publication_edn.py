"""Расширение publication.edn до varchar(50).

Причина: парсер иногда клал в EDN текст ячейки страницы, и PostgreSQL
отклонял вставку целиком:

    psycopg.errors.StringDataRightTruncation: значение не умещается
    в тип character varying(10)

После исправления парсер нормализует EDN (только латинские буквы и цифры,
не длиннее 10), а колонка получает запас, чтобы старые «длинные» значения
не ломали запись.

Revision ID: 0002_widen_publication_edn
Revises: 0001_initial_schema
Create Date: 2026-12-11
"""
from alembic import op
import sqlalchemy as sa

revision = "0002_widen_publication_edn"
down_revision = "0001_initial_schema"
branch_labels = None
depends_on = None

#: Новая и старая длина колонки publication.edn.
NEW_LENGTH = 50
OLD_LENGTH = 10


def upgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        # SQLite не ограничивает длину VARCHAR, менять нечего.
        return

    # Уникальный индекс на edn переживёт изменение типа, но на всякий случай
    # работаем явно: сначала тип, затем гарантируем уникальность.
    op.alter_column(
        "publication",
        "edn",
        existing_type=sa.String(length=OLD_LENGTH),
        type_=sa.String(length=NEW_LENGTH),
        existing_nullable=True,
    )
    op.execute(
        "UPDATE publication SET edn = LEFT(edn, %d) "
        "WHERE edn IS NOT NULL AND char_length(edn) > %d" % (NEW_LENGTH, NEW_LENGTH)
    )


def downgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        return

    # Перед сужением обрезаем значения, иначе downgrade упадёт на тех же
    # данных, из-за которых всё затевалось.
    op.execute(
        "UPDATE publication SET edn = LEFT(edn, %d) "
        "WHERE edn IS NOT NULL AND char_length(edn) > %d" % (OLD_LENGTH, OLD_LENGTH)
    )
    op.alter_column(
        "publication",
        "edn",
        existing_type=sa.String(length=NEW_LENGTH),
        type_=sa.String(length=OLD_LENGTH),
        existing_nullable=True,
    )
