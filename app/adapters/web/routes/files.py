"""用户文件上传、预览、安全下载与删除路由（按当前用户物理隔离，越权一律 404）。"""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Any

from fastapi import APIRouter, File, Query, Request, UploadFile
from fastapi.responses import StreamingResponse

from app.adapters.storage.file_storage import build_content_disposition, is_safe_inline_image
from app.domain import FileAttachment

from ..context import MAX_UPLOAD_BYTES, WebAppContext
from ..schemas import ApiError, DeleteFileResponse


def build_files_router(ctx: WebAppContext) -> APIRouter:
    router = APIRouter()

    @router.post("/api/files", response_model=FileAttachment, status_code=201)
    async def upload_file(request: Request, file: UploadFile = File(...)) -> FileAttachment:
        if ctx.service.file_storage is None:
            raise ApiError(503, "当前服务未启用文件存储。")
        uid = ctx.active_user_id(request)
        chunks: list[bytes] = []
        total = 0
        while True:
            chunk = await file.read(1024 * 1024)
            if not chunk:
                break
            total += len(chunk)
            if total > MAX_UPLOAD_BYTES:
                raise ApiError(413, "上传文件大小超过 20 MB 上限。", code="FILE_TOO_LARGE")
            chunks.append(chunk)
        raw = b"".join(chunks)
        if total == 0:
            raise ApiError(400, "不能上传空文件。", code="EMPTY_FILE")
        return await ctx.service.file_storage.save_bytes(
            user_id=uid,
            filename=file.filename or "unnamed_file",
            content=raw,
            mime_type=file.content_type or "",
        )

    @router.get("/api/files/{file_id}")
    async def download_file(
        request: Request,
        file_id: str,
        inline: int = Query(default=0, description="仅当 inline=1 且为安全光栅图片时允许内联预览"),
    ) -> StreamingResponse:
        if ctx.service.file_storage is None:
            raise ApiError(503, "当前服务未启用文件存储。")
        uid = ctx.active_user_id(request)
        loaded = await ctx.service.file_storage.read_bytes(file_id, user_id=uid)
        if loaded is None:
            raise ApiError(404, "文件不存在。")
        meta, raw = loaded
        allow_inline = bool(inline == 1 and is_safe_inline_image(meta.filename, meta.mime_type))
        disposition = build_content_disposition(meta.filename, inline=allow_inline)
        media_type = meta.mime_type if allow_inline else "application/octet-stream"

        async def _iter_bytes() -> AsyncIterator[bytes]:
            step = 64 * 1024
            for offset in range(0, len(raw), step):
                yield raw[offset : offset + step]

        return StreamingResponse(
            _iter_bytes(),
            media_type=media_type,
            headers={
                "Content-Disposition": disposition,
                "Content-Length": str(len(raw)),
                "X-Content-Type-Options": "nosniff",
                "Cache-Control": "private, no-store",
            },
        )

    @router.get("/api/files/{file_id}/preview")
    async def preview_file(
        request: Request,
        file_id: str,
        max_rows: int = Query(default=200, ge=1, le=1000),
    ) -> dict[str, Any]:
        if ctx.service.file_storage is None:
            raise ApiError(503, "当前服务未启用文件存储。")
        uid = ctx.active_user_id(request)
        preview = await ctx.service.file_storage.get_preview(file_id, user_id=uid, max_rows=max_rows)
        if preview is None:
            raise ApiError(404, "文件不存在。")
        return preview

    @router.delete("/api/files/{file_id}", response_model=DeleteFileResponse)
    async def delete_file(request: Request, file_id: str) -> DeleteFileResponse:
        if ctx.service.file_storage is None:
            raise ApiError(503, "当前服务未启用文件存储。")
        uid = ctx.active_user_id(request)
        removed = await ctx.service.file_storage.delete(file_id, user_id=uid)
        if not removed:
            raise ApiError(404, "文件不存在。")
        return DeleteFileResponse(deleted=True, id=file_id)

    return router
