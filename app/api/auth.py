from fastapi import APIRouter, HTTPException, Request
from app.models.auth import LoginResponse, AuthStatusResponse
from app.parser.browser import BrowserUnavailableError

router = APIRouter(prefix="/api/auth", tags=["auth"])


@router.post("/login", response_model=LoginResponse)
def login(request: Request):
    browser = getattr(request.app.state, "browser", None)
    if browser is None:
        raise HTTPException(status_code=503, detail="Браузер не инициализирован")
    try:
        with browser.lock:
            authenticated = browser.login()
    except BrowserUnavailableError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"Не удалось запустить браузер: {exc}") from exc
    if not authenticated:
        raise HTTPException(status_code=401, detail="eLIBRARY не подтвердил авторизацию. Проверьте логин, пароль и доступность сайта")
    return LoginResponse(status="ok", message="Авторизация успешна")


@router.get("/status", response_model=AuthStatusResponse)
def auth_status(request: Request):
    browser = getattr(request.app.state, "browser", None)
    if browser is None:
        return AuthStatusResponse(authenticated=False)
    with browser.lock:
        if browser.driver is not None:
            browser.logged_in = browser.check_login()
        return AuthStatusResponse(authenticated=bool(browser.logged_in))
