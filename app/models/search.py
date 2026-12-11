from typing import Literal
from pydantic import BaseModel, Field, model_validator


class AuthorSearchRequest(BaseModel):
    """Поиск по ФИО либо по числовому ID профиля eLIBRARY.

    Поля surname/rsci_id сохранены для совместимости со старым клиентом.
    """
    query: str | None = Field(default=None, min_length=1, max_length=150)
    search_type: Literal["fio", "id"] = "fio"
    surname: str | None = Field(default=None, min_length=1, max_length=100)
    country: str | None = None
    town: str | None = None
    rsci_id: str | None = None

    @model_validator(mode="after")
    def validate_query(self):
        value = self.query or self.surname
        if not value:
            raise ValueError("Необходимо указать query или surname")
        if self.search_type == "id" and not value.strip().isdigit():
            raise ValueError("Для search_type=id необходимо передать числовой ID eLIBRARY")
        return self

    @property
    def resolved_query(self) -> str:
        return (self.query or self.surname or "").strip()


class AuthorItem(BaseModel):
    author_id: int
    full_name: str
    organization: str = ""
    publications: int = 0
    citations: int = 0
    h_index: int = 0


class AuthorSearchResponse(BaseModel):
    status: str
    authors: list[AuthorItem]
    count: int


class AuthorSelectRequest(BaseModel):
    author_id: int = Field(gt=0)


class AuthorSelectResponse(BaseModel):
    status: str
    author_id: int
    html_length: int
    full_name: str | None = None
    parsing: dict
