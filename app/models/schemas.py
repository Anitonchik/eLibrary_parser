from pydantic import BaseModel
from typing import Optional


class LoginRequest(BaseModel):
    """Запрос на авторизацию."""
    username: str
    password: str


class AuthorSearchRequest(BaseModel):
    """Запрос на поиск автора."""
    query: str
    search_type: str = "fio"  # fio или id


class ParsingStatus(BaseModel):
    """Статус задачи парсинга."""
    status: str  # idle, running, completed, error
    progress: Optional[int] = None
    total: Optional[int] = None
    message: Optional[str] = None


class PublicationBase(BaseModel):
    """Базовая модель публикации."""
    elibrary_id: Optional[str] = None
    edn: Optional[str] = None
    doi: Optional[str] = None
    title: str
    year: Optional[int] = None
    pub_type: Optional[str] = None
    journal: Optional[str] = None
    volume: Optional[str] = None
    issue: Optional[str] = None
    pages: Optional[str] = None
    annotation: Optional[str] = None