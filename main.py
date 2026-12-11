import logging
from contextlib import asynccontextmanager
import uvicorn
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from config import get_settings
from app.api import auth, search, parsing
from app.parser.browser import Browser

logging.basicConfig(level=logging.INFO, format='%(asctime)s | %(levelname)-8s | %(name)s | %(message)s')
logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI):
    settings = get_settings()
    app.state.author_search_cache = {}
    app.state.browser = Browser(
        login=settings.elibrary_username,
        password=settings.elibrary_password,
        headless=settings.browser_headless,
        timeout=settings.browser_timeout,
        chrome_binary=settings.chrome_binary,
        cookies_file=settings.cookies_file,
    )
    # Браузер запускается лениво при первом запросе, чтобы API мог стартовать
    # даже без установленного Chrome или учётных данных eLibrary.
    try:
        yield
    finally:
        app.state.browser.close()


app = FastAPI(title='eLibrary Parser API', version='1.0.0', lifespan=lifespan)
settings = get_settings()
app.add_middleware(
    CORSMiddleware,
    allow_origins=[x.strip() for x in settings.cors_origins.split(',') if x.strip()],
    allow_credentials=True,
    allow_methods=['GET', 'POST'],
    allow_headers=['*'],
)
app.include_router(auth.router)
app.include_router(search.router)
app.include_router(parsing.router)


@app.get('/health')
def health():
    return {'status': 'ok', 'service': 'eLibrary Parser API'}


@app.get('/health/ready')
def readiness():
    from sqlalchemy import text
    from app.database import get_engine
    try:
        with get_engine().connect() as connection:
            connection.execute(text('SELECT 1'))
        return {'status': 'ready', 'database': 'ok'}
    except Exception as exc:
        from fastapi import HTTPException
        raise HTTPException(status_code=503, detail=f'Database is unavailable: {exc}') from exc


@app.get('/')
def root():
    browser = getattr(app.state, 'browser', None)
    return {'service': 'eLibrary Parser API', 'status': 'ok',
            'authenticated': bool(browser and browser.logged_in)}


if __name__ == '__main__':
    uvicorn.run('main:app', host=settings.app_host, port=settings.app_port, reload=settings.app_debug)
