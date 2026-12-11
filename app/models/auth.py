from pydantic import BaseModel


class LoginResponse(BaseModel):
    status: str
    message: str | None = None


class AuthStatusResponse(BaseModel):
    authenticated: bool