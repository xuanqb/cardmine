import logging
from contextlib import asynccontextmanager, closing

from fastapi import FastAPI, Request
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

from . import config
from .api import (
    ai_chat_router,
    anki_router,
    card_similar_router,
    card_split_router,
    cards_router,
    collect_router,
    export_router,
    health_router,
    imports_router,
    media_router,
    modules_router,
    review_router,
    settings_router,
    stats_router,
)
from .aliases import ensure_history_backfilled
from .ai import chat as ai_chat
from .api.ai_chat import stop_all_runs
from .db import connect, init_db
from .scheduler import scheduler


def _configure_logging() -> None:
    app_logger = logging.getLogger("cardmine")
    if app_logger.level == logging.NOTSET:
        app_logger.setLevel(logging.INFO)
    if not app_logger.handlers and not logging.getLogger().handlers:
        handler = logging.StreamHandler()
        handler.setFormatter(
            logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s")
        )
        app_logger.addHandler(handler)


@asynccontextmanager
async def lifespan(_: FastAPI):
    _configure_logging()
    init_db()
    ai_chat.sweep_streaming_messages()
    with closing(connect()) as conn:
        ensure_history_backfilled(conn)
    if config.SCHEDULER_ENABLED:
        scheduler.start()
    try:
        yield
    finally:
        await stop_all_runs()
        scheduler.stop()


app = FastAPI(title="cardmine", version=config.APP_VERSION, lifespan=lifespan)
app.include_router(ai_chat_router)
app.include_router(anki_router)
app.include_router(card_similar_router)
app.include_router(card_split_router)
app.include_router(cards_router)
app.include_router(collect_router)
app.include_router(export_router)
app.include_router(health_router)
app.include_router(imports_router)
app.include_router(media_router)
app.include_router(modules_router)
app.include_router(review_router)
app.include_router(settings_router)
app.include_router(stats_router)
app.mount("/static", StaticFiles(directory=config.WEB_DIR), name="static")
app.mount(
    "/media",
    StaticFiles(directory=config.MEDIA_DIR, check_dir=False),
    name="media",
)


@app.middleware("http")
async def add_cache_headers(request: Request, call_next):
    response = await call_next(request)
    path = request.url.path
    if path.startswith("/static/vendor/"):
        response.headers.setdefault("Cache-Control", "public, max-age=604800")
    elif path.startswith("/static/") or "text/html" in (
        response.headers.get("content-type") or ""
    ):
        response.headers.setdefault("Cache-Control", "no-cache")
    return response


@app.get("/", include_in_schema=False)
def index() -> FileResponse:
    return FileResponse(config.WEB_DIR / "dashboard.html")


@app.get("/export", include_in_schema=False)
def export_page() -> FileResponse:
    return FileResponse(config.WEB_DIR / "export.html")


@app.get("/cards", include_in_schema=False)
def cards_page() -> FileResponse:
    return FileResponse(config.WEB_DIR / "cards.html")


@app.get("/cards/{card_id}", include_in_schema=False)
def card_page(card_id: int) -> FileResponse:
    return FileResponse(config.WEB_DIR / "card.html")


@app.get("/settings", include_in_schema=False)
def settings_page() -> FileResponse:
    return FileResponse(config.WEB_DIR / "index.html")


@app.get("/import", include_in_schema=False)
def import_page() -> FileResponse:
    return FileResponse(config.WEB_DIR / "import.html")


@app.get("/posts", include_in_schema=False)
def posts_page() -> FileResponse:
    return FileResponse(config.WEB_DIR / "posts.html")


@app.get("/posts/{post_id}", include_in_schema=False)
def post_page(post_id: int) -> FileResponse:
    return FileResponse(config.WEB_DIR / "post.html")


@app.get("/review", include_in_schema=False)
def review_page() -> FileResponse:
    return FileResponse(config.WEB_DIR / "review.html")
