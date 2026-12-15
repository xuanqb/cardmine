"""媒体上传、按链接导入与无引用文件清理。"""

import hashlib
import mimetypes
import re
from contextlib import closing
from pathlib import Path
from urllib.parse import unquote, urlparse

import httpx
from fastapi import APIRouter, File, HTTPException, Query, UploadFile
from pydantic import BaseModel, Field

from .. import config
from ..db import connect, utc_now
from ..export import local_media_refs

router = APIRouter(prefix="/api/media", tags=["media"])

ALLOWED_EXTENSIONS = {
    ".png",
    ".jpg",
    ".jpeg",
    ".gif",
    ".webp",
    ".mp3",
    ".wav",
    ".ogg",
    ".m4a",
}

_EXT_BY_MIME = {
    "image/png": ".png",
    "image/jpeg": ".jpg",
    "image/gif": ".gif",
    "image/webp": ".webp",
    "audio/mpeg": ".mp3",
    "audio/mp3": ".mp3",
    "audio/wav": ".wav",
    "audio/x-wav": ".wav",
    "audio/wave": ".wav",
    "audio/ogg": ".ogg",
    "audio/mp4": ".m4a",
    "audio/x-m4a": ".m4a",
}


def _safe_name(value: str) -> str:
    name = value.replace("\\", "/").split("/")[-1].strip()
    return re.split(r"[?#]", name, maxsplit=1)[0].strip()


def _references(conn) -> set[str]:
    refs: set[str] = set()
    for row in conn.execute(
        "SELECT front_md, back_md, ai_back_md FROM knowledge_point"
    ):
        refs |= local_media_refs(row["front_md"], row["back_md"], row["ai_back_md"])
    for row in conn.execute(
        "SELECT system_front, system_back, target_front, target_back "
        "FROM sync_conflict WHERE status = 'pending'"
    ):
        refs |= local_media_refs(
            row["system_front"],
            row["system_back"],
            row["target_front"],
            row["target_back"],
        )
    for row in conn.execute("SELECT front_md FROM kp_alias"):
        refs |= local_media_refs(row["front_md"])
    for row in conn.execute("SELECT raw_html, clean_md FROM post"):
        refs |= local_media_refs(row["raw_html"], row["clean_md"])
    for row in conn.execute("SELECT context_md FROM mention"):
        refs |= local_media_refs(row["context_md"])
    for row in conn.execute("SELECT content FROM ai_message"):
        refs |= local_media_refs(row["content"])
    return refs


def _orphan_files(conn) -> list[dict]:
    if not config.MEDIA_DIR.exists():
        return []
    refs = _references(conn)
    items = []
    for path in sorted(config.MEDIA_DIR.iterdir()):
        if not path.is_file() or path.name in refs:
            continue
        items.append({"filename": path.name, "size": path.stat().st_size})
    return items


@router.get("/orphans")
def list_orphans() -> dict:
    with closing(connect()) as conn:
        items = _orphan_files(conn)
    return {
        "count": len(items),
        "size": sum(item["size"] for item in items),
        "items": items[:200],
        "truncated": len(items) > 200,
    }


class CleanupIn(BaseModel):
    confirm: bool = False


@router.post("/cleanup")
def cleanup(payload: CleanupIn) -> dict:
    if not payload.confirm:
        raise HTTPException(status_code=400, detail="需要确认后才能删除")
    deleted: list[str] = []
    failed: list[str] = []
    with closing(connect()) as conn:
        items = _orphan_files(conn)
        with conn:
            for item in items:
                path = config.MEDIA_DIR / item["filename"]
                try:
                    path.unlink()
                except OSError as exc:
                    failed.append(f"{item['filename']}: {exc}")
                    continue
                conn.execute(
                    "DELETE FROM media WHERE filename = ?", (item["filename"],)
                )
                deleted.append(item["filename"])
    deleted_set = set(deleted)
    return {
        "deleted": len(deleted),
        "failed": failed,
        "size": sum(
            item["size"] for item in items if item["filename"] in deleted_set
        ),
    }


@router.post("/upload")
async def upload_media(
    filename: str = Query(..., max_length=255),
    file: UploadFile = File(...),
) -> dict:
    name = _safe_name(filename)
    extension = Path(name).suffix.lower()
    if not name or extension not in ALLOWED_EXTENSIONS:
        raise HTTPException(
            status_code=400,
            detail="仅支持 png/jpg/gif/webp 图片和 mp3/wav/ogg/m4a 音频",
        )

    config.MEDIA_DIR.mkdir(parents=True, exist_ok=True)
    dest = config.MEDIA_DIR / name
    temp = dest.with_name(f".{dest.name}.upload")
    digest = hashlib.sha256()
    size = 0
    try:
        with open(temp, "wb") as out:
            while chunk := await file.read(1024 * 1024):
                size += len(chunk)
                if size > config.MAX_MEDIA_UPLOAD_BYTES:
                    raise HTTPException(status_code=413, detail="媒体文件超过 20MB")
                digest.update(chunk)
                out.write(chunk)
        if dest.exists():
            if _same_content(dest, digest.hexdigest(), size):
                temp.unlink(missing_ok=True)
                _register_media(name, digest.hexdigest(), size)
                return {"filename": name, "size": size}
            raise HTTPException(
                status_code=409, detail="同名媒体已存在且内容不同，不会覆盖"
            )
        temp.replace(dest)
    except HTTPException:
        temp.unlink(missing_ok=True)
        raise
    except OSError as exc:
        temp.unlink(missing_ok=True)
        raise HTTPException(status_code=400, detail=f"写入媒体失败：{exc}") from exc

    _register_media(name, digest.hexdigest(), size)
    return {"filename": name, "size": size}


def _same_content(path: Path, sha256: str, size: int) -> bool:
    """同名文件内容一致就复用，避免重复上传同一张图报错。"""
    if path.stat().st_size != size:
        return False
    return hashlib.sha256(path.read_bytes()).hexdigest() == sha256


def _register_media(name: str, sha256: str, size: int) -> None:
    mime = mimetypes.guess_type(name)[0] or "application/octet-stream"
    with closing(connect()) as conn, conn:
        conn.execute(
            "INSERT INTO media(filename, sha256, size, mime, path, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(filename) DO UPDATE SET sha256 = excluded.sha256, "
            "size = excluded.size, mime = excluded.mime, path = excluded.path",
            (name, sha256, size, mime, name, utc_now()),
        )


class FetchUrlIn(BaseModel):
    url: str = Field(max_length=2048)


async def _fetch_bytes(url: str) -> tuple[str, bytes]:
    """下载 http(s) 资源，返回 (content-type, 内容)，超过上传上限直接 413。"""
    async with httpx.AsyncClient(follow_redirects=True, timeout=20.0) as client:
        async with client.stream(
            "GET", url, headers={"User-Agent": "cardmine-media/1.0"}
        ) as response:
            if response.status_code >= 400:
                raise HTTPException(
                    status_code=400, detail=f"下载失败：HTTP {response.status_code}"
                )
            content_type = (
                response.headers.get("content-type", "").split(";")[0].strip().lower()
            )
            chunks: list[bytes] = []
            size = 0
            async for chunk in response.aiter_bytes(1024 * 1024):
                size += len(chunk)
                if size > config.MAX_MEDIA_UPLOAD_BYTES:
                    raise HTTPException(status_code=413, detail="媒体文件超过 20MB")
                chunks.append(chunk)
    return content_type, b"".join(chunks)


MAX_URL_STEM_LENGTH = 60


def _url_media_name(url: str, content_type: str, data: bytes) -> str:
    """把链接收敛成安全的媒体文件名；收敛不出来时用内容摘要兜底。"""
    name = _safe_name(unquote(urlparse(url).path))
    stem = Path(name).stem
    extension = Path(name).suffix.lower()
    if extension not in ALLOWED_EXTENSIONS:
        extension = _EXT_BY_MIME.get(content_type, "")
    if not extension:
        return ""
    if not stem or stem.startswith("."):
        return f"{hashlib.sha256(data).hexdigest()[:8]}{extension}"
    return f"{stem[:MAX_URL_STEM_LENGTH]}{extension}"


def _free_name(name: str, data: bytes) -> tuple[str, bool]:
    """同名文件内容一致就复用，否则追加内容摘要，避免覆盖已有媒体。"""
    dest = config.MEDIA_DIR / name
    if not dest.is_file():
        return name, False
    if dest.read_bytes() == data:
        return name, True
    digest = hashlib.sha256(data).hexdigest()[:8]
    return f"{Path(name).stem}-{digest}{Path(name).suffix}", False


@router.post("/fetch-url")
async def fetch_media_url(payload: FetchUrlIn) -> dict:
    url = payload.url.strip()
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise HTTPException(status_code=400, detail="只支持 http/https 链接")
    try:
        content_type, data = await _fetch_bytes(url)
    except httpx.HTTPError as exc:
        raise HTTPException(status_code=400, detail=f"下载失败：{exc}") from exc
    if not data:
        raise HTTPException(status_code=400, detail="链接返回了空文件")
    name = _url_media_name(url, content_type, data)
    if not name:
        raise HTTPException(
            status_code=400, detail="链接不是受支持的图片或音频类型"
        )

    config.MEDIA_DIR.mkdir(parents=True, exist_ok=True)
    name, reused = _free_name(name, data)
    if not reused:
        dest = config.MEDIA_DIR / name
        temp = dest.with_name(f".{dest.name}.upload")
        try:
            temp.write_bytes(data)
            temp.replace(dest)
        except OSError as exc:
            temp.unlink(missing_ok=True)
            raise HTTPException(status_code=400, detail=f"写入媒体失败：{exc}") from exc
    _register_media(name, hashlib.sha256(data).hexdigest(), len(data))
    return {"filename": name, "size": len(data), "content_type": content_type}
