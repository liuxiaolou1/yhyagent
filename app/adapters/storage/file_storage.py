"""用户文件存储与轻量解析适配器（实现 application.ports.FileStorage）。

设计要点：
- 严格按 `user_id` 物理隔离落盘到 `.data/<user_id>/files/YYYY/MM/DD/<file_id>.bin` + `.meta.json` + `.text.txt`；
- 严禁使用原始文件名拼磁盘路径，彻底杜绝路径穿越（Path Traversal）；
- 轻量解析：纯文本/代码/Markdown/JSON/Log 直接 UTF-8 读取，CSV/TSV 用标准库 `csv`，
  XLSX/PDF/DOCX 支持可选依赖（`openpyxl` / `pypdf` / `python-docx`），缺省时友好降级不崩溃；
- 下载安全：提供 RFC 5987 中文文件名 `Content-Disposition` 组装与安全内联图片白名单（禁止 `.html`/`.svg` inline 防 XSS）。
"""

from __future__ import annotations

import csv
import io
import json
import mimetypes
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal
from urllib.parse import quote
from uuid import uuid4

from app.domain import FileAttachment

FILE_ID_RE = re.compile(r"^[A-Za-z0-9_-]{4,64}$")
SAFE_USER_RE = re.compile(r"[^A-Za-z0-9._-]+")

# 严格仅允许光栅图片走 inline 预览；严禁 text/html、image/svg+xml 等可执行/脚本化 MIME 走 inline
SAFE_INLINE_IMAGE_MIMES: frozenset[str] = frozenset(
    {
        "image/png",
        "image/jpeg",
        "image/webp",
        "image/gif",
    }
)
SAFE_INLINE_IMAGE_EXTS: frozenset[str] = frozenset({".png", ".jpg", ".jpeg", ".webp", ".gif"})
FORBIDDEN_INLINE_EXTS: frozenset[str] = frozenset({".html", ".htm", ".xhtml", ".svg", ".svgz", ".xml", ".js", ".mjs"})
TABLE_EXTS: frozenset[str] = frozenset({".csv", ".tsv", ".xlsx"})
TEXT_EXTS: frozenset[str] = frozenset(
    {
        ".txt",
        ".md",
        ".markdown",
        ".json",
        ".jsonl",
        ".yaml",
        ".yml",
        ".toml",
        ".ini",
        ".cfg",
        ".conf",
        ".env",
        ".log",
        ".py",
        ".js",
        ".mjs",
        ".cjs",
        ".ts",
        ".tsx",
        ".jsx",
        ".css",
        ".scss",
        ".less",
        ".html",
        ".htm",
        ".xml",
        ".svg",
        ".sql",
        ".sh",
        ".bash",
        ".ps1",
        ".bat",
        ".java",
        ".go",
        ".rs",
        ".c",
        ".h",
        ".cpp",
        ".hpp",
        ".cs",
        ".rb",
        ".php",
        ".swift",
        ".kt",
        ".r",
        ".tex",
    }
)


def _safe_user_id(user_id: str) -> str:
    cleaned = SAFE_USER_RE.sub("_", (user_id or "default").strip()).strip("._")
    return cleaned or "default"


def _validate_file_id(file_id: str) -> str:
    clean = (file_id or "").strip()
    if not FILE_ID_RE.fullmatch(clean):
        raise ValueError("无效的 file_id")
    return clean


def sanitize_filename(filename: str) -> str:
    """清洗展示用文件名（移除路径分隔符与控制字符；绝不用于拼接磁盘路径）。"""
    raw = (filename or "").replace("\\", "/").split("/")[-1]
    raw = re.sub(r"[\x00-\x1f\x7f]+", "", raw).strip()
    if not raw or raw in (".", ".."):
        return "unnamed_file"
    return raw[:180]


def is_safe_inline_image(filename: str, mime_type: str) -> bool:
    """判断文件是否允许以 inline 方式返回（仅限光栅图片，彻底禁止 HTML/SVG 等 XSS 风险类型）。"""
    ext = Path(filename).suffix.lower()
    if ext in FORBIDDEN_INLINE_EXTS:
        return False
    norm_mime = (mime_type or "").split(";", 1)[0].strip().lower()
    return norm_mime in SAFE_INLINE_IMAGE_MIMES and (not ext or ext in SAFE_INLINE_IMAGE_EXTS)


def build_content_disposition(filename: str, *, inline: bool = False) -> str:
    """构造兼容 RFC 5987 的 Content-Disposition 头（正确支持中文文件名）。"""
    safe_name = sanitize_filename(filename)
    disposition = "inline" if inline else "attachment"
    ascii_fallback = re.sub(r"[^\x20-\x7e]+", "_", safe_name).replace('"', "'").replace("\\", "_").strip()
    if not ascii_fallback or ascii_fallback.startswith("."):
        ext = Path(safe_name).suffix
        ascii_ext = re.sub(r"[^A-Za-z0-9.]+", "", ext)[:16]
        ascii_fallback = f"download{ascii_ext}"
    encoded_utf8 = quote(safe_name, safe="")
    return f'{disposition}; filename="{ascii_fallback}"; filename*=UTF-8\'\'{encoded_utf8}'


CODE_EXT_LANGUAGES: dict[str, str] = {
    ".py": "python",
    ".js": "javascript",
    ".mjs": "javascript",
    ".cjs": "javascript",
    ".ts": "typescript",
    ".tsx": "tsx",
    ".jsx": "jsx",
    ".json": "json",
    ".jsonl": "json",
    ".yaml": "yaml",
    ".yml": "yaml",
    ".toml": "toml",
    ".ini": "ini",
    ".css": "css",
    ".scss": "scss",
    ".less": "less",
    ".html": "html",
    ".htm": "html",
    ".xml": "xml",
    ".svg": "xml",
    ".sql": "sql",
    ".sh": "bash",
    ".bash": "bash",
    ".ps1": "powershell",
    ".bat": "batch",
    ".java": "java",
    ".go": "go",
    ".rs": "rust",
    ".c": "c",
    ".h": "c",
    ".cpp": "cpp",
    ".hpp": "cpp",
    ".cs": "csharp",
    ".rb": "ruby",
    ".php": "php",
    ".swift": "swift",
    ".kt": "kotlin",
    ".r": "r",
}


def detect_language(filename: str) -> str:
    ext = Path(filename).suffix.lower()
    if ext in (".md", ".markdown"):
        return "markdown"
    if ext in CODE_EXT_LANGUAGES:
        return CODE_EXT_LANGUAGES[ext]
    return "text"


def detect_kind_and_mime(
    filename: str,
    mime_type: str = "",
    *,
    kind_override: str | None = None,
) -> tuple[Literal["image", "table", "document", "code", "generated"], str]:
    """根据扩展名与声明 MIME 判定附件类别与规范化 MIME 类型。"""
    ext = Path(filename).suffix.lower()
    guessed_mime, _ = mimetypes.guess_type(filename)
    clean_mime = (mime_type or "").split(";", 1)[0].strip().lower()

    # 强制显式扩展名优先修正可疑或笼统 MIME
    if ext == ".svg":
        effective_mime = "image/svg+xml"
    elif ext in (".html", ".htm"):
        effective_mime = "text/html"
    elif ext == ".csv":
        effective_mime = "text/csv"
    elif ext == ".tsv":
        effective_mime = "text/tab-separated-values"
    elif ext == ".xlsx":
        effective_mime = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    elif ext == ".md" or ext == ".markdown":
        effective_mime = "text/markdown"
    elif ext == ".json":
        effective_mime = "application/json"
    elif ext == ".pdf":
        effective_mime = "application/pdf"
    elif ext == ".docx":
        effective_mime = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
    elif ext in SAFE_INLINE_IMAGE_EXTS:
        effective_mime = {
            ".png": "image/png",
            ".jpg": "image/jpeg",
            ".jpeg": "image/jpeg",
            ".webp": "image/webp",
            ".gif": "image/gif",
        }[ext]
    elif clean_mime and clean_mime != "application/octet-stream":
        effective_mime = clean_mime
    elif guessed_mime:
        effective_mime = guessed_mime.lower()
    else:
        effective_mime = "application/octet-stream"

    if kind_override == "generated":
        return "generated", effective_mime
    if is_safe_inline_image(filename, effective_mime):
        return "image", effective_mime
    if ext in TABLE_EXTS or effective_mime in ("text/csv", "text/tab-separated-values"):
        return "table", effective_mime
    if ext in CODE_EXT_LANGUAGES:
        return "code", effective_mime
    return "document", effective_mime


def _decode_text_bytes(content: bytes) -> str:
    for encoding in ("utf-8-sig", "utf-8", "gb18030"):
        try:
            return content.decode(encoding)
        except UnicodeDecodeError:
            continue
    return content.decode("utf-8", errors="replace")


def _format_table_as_text(columns: list[str], rows: list[list[str]]) -> str:
    lines: list[str] = []
    if columns:
        lines.append("\t".join(columns))
    for row in rows:
        lines.append("\t".join(row))
    return "\n".join(lines)


@dataclass
class ParsedFileData:
    text: str = ""
    columns: list[str] | None = None
    rows: list[list[str]] | None = None
    row_count: int = 0
    col_count: int = 0


def parse_file_content(
    filename: str,
    content: bytes,
    mime_type: str,
    kind: str,
) -> ParsedFileData:
    """轻量解析文件内容：支持文本/代码、CSV/TSV、可选 XLSX/PDF/DOCX，保留图片原图。"""
    ext = Path(filename).suffix.lower()

    if kind == "image" or is_safe_inline_image(filename, mime_type):
        return ParsedFileData(text="")

    # 1. CSV / TSV（标准库 csv）
    if ext in (".csv", ".tsv") or mime_type in ("text/csv", "text/tab-separated-values"):
        raw_text = _decode_text_bytes(content)
        delimiter = "\t" if (ext == ".tsv" or mime_type == "text/tab-separated-values") else ","
        reader = csv.reader(io.StringIO(raw_text), delimiter=delimiter)
        parsed_rows = [[str(cell) for cell in row] for row in reader if any(str(c).strip() for c in row)]
        if not parsed_rows:
            return ParsedFileData(text=raw_text, columns=[], rows=[], row_count=0, col_count=0)
        columns = parsed_rows[0]
        body_rows = parsed_rows[1:]
        col_count = max(len(columns), *(len(r) for r in body_rows)) if body_rows else len(columns)
        if len(columns) < col_count:
            columns = columns + [f"列{i + 1}" for i in range(len(columns), col_count)]
        normalized_rows = [
            (r + [""] * (col_count - len(r)))[:col_count]
            for r in body_rows
        ]
        rendered = _format_table_as_text(columns, normalized_rows)
        return ParsedFileData(
            text=rendered,
            columns=columns,
            rows=normalized_rows,
            row_count=len(normalized_rows),
            col_count=col_count,
        )

    # 2. XLSX（可选依赖 openpyxl，未安装时友好降级）
    if ext == ".xlsx":
        try:
            import openpyxl  # type: ignore[import-not-found]
        except ImportError:
            return ParsedFileData(
                text="[提示] 当前环境未安装 openpyxl，暂无法解析 .xlsx 表格内容，但文件已安全保存可供下载。",
                columns=[],
                rows=[],
                row_count=0,
                col_count=0,
            )
        try:
            wb = openpyxl.load_workbook(io.BytesIO(content), read_only=True, data_only=True)
            ws = wb.active
            raw_rows: list[list[str]] = []
            for row in ws.iter_rows(values_only=True):
                cells = ["" if v is None else str(v) for v in row]
                if any(c.strip() for c in cells):
                    raw_rows.append(cells)
            wb.close()
            if not raw_rows:
                return ParsedFileData(text="", columns=[], rows=[], row_count=0, col_count=0)
            columns = raw_rows[0]
            body_rows = raw_rows[1:]
            col_count = max(len(columns), *(len(r) for r in body_rows)) if body_rows else len(columns)
            if len(columns) < col_count:
                columns = columns + [f"列{i + 1}" for i in range(len(columns), col_count)]
            normalized_rows = [(r + [""] * (col_count - len(r)))[:col_count] for r in body_rows]
            return ParsedFileData(
                text=_format_table_as_text(columns, normalized_rows),
                columns=columns,
                rows=normalized_rows,
                row_count=len(normalized_rows),
                col_count=col_count,
            )
        except Exception as exc:  # noqa: BLE001
            return ParsedFileData(text=f"[提示] 解析 .xlsx 失败（文件已保存可供下载）：{exc}")

    # 3. PDF（可选依赖 pypdf，未安装时友好降级）
    if ext == ".pdf" or mime_type == "application/pdf":
        try:
            import pypdf  # type: ignore[import-not-found]
        except ImportError:
            return ParsedFileData(
                text="[提示] 当前环境未安装 pypdf，暂无法提取 PDF 文本，但文件已安全保存可供下载。"
            )
        try:
            reader = pypdf.PdfReader(io.BytesIO(content))
            pages = [(page.extract_text() or "").strip() for page in reader.pages]
            text = "\n\n".join(p for p in pages if p)
            return ParsedFileData(text=text or "[提示] 该 PDF 未提取到可选中文本（可能为扫描件）。")
        except Exception as exc:  # noqa: BLE001
            return ParsedFileData(text=f"[提示] 解析 PDF 失败（文件已保存可供下载）：{exc}")

    # 4. DOCX（可选依赖 python-docx，未安装时友好降级）
    if ext == ".docx":
        try:
            import docx  # type: ignore[import-not-found]
        except ImportError:
            return ParsedFileData(
                text="[提示] 当前环境未安装 python-docx，暂无法提取 Word 文档文本，但文件已安全保存可供下载。"
            )
        try:
            doc = docx.Document(io.BytesIO(content))
            parts = [p.text for p in doc.paragraphs if p.text.strip()]
            for tbl in doc.tables:
                for row in tbl.rows:
                    cells = [c.text.strip() for c in row.cells]
                    if any(cells):
                        parts.append("\t".join(cells))
            return ParsedFileData(text="\n".join(parts))
        except Exception as exc:  # noqa: BLE001
            return ParsedFileData(text=f"[提示] 解析 .docx 失败（文件已保存可供下载）：{exc}")

    # 5. 文本 / 代码 / Markdown / JSON / Log / HTML / SVG
    is_text_like = (
        ext in TEXT_EXTS
        or mime_type.startswith("text/")
        or mime_type in ("application/json", "application/xml", "application/javascript", "image/svg+xml")
    )
    if is_text_like:
        return ParsedFileData(text=_decode_text_bytes(content))

    # 其他未知扩展名：若无 NUL 字节且可 UTF-8 解码，则当作文本读取；否则按纯二进制保留
    if b"\x00" not in content[:4096]:
        try:
            return ParsedFileData(text=content.decode("utf-8"))
        except UnicodeDecodeError:
            pass
    return ParsedFileData(text="")


def _build_preview_payload(
    meta: FileAttachment,
    *,
    text: str,
    table_data: dict[str, Any] | None,
    max_rows: int = 200,
    max_chars: int = 50000,
) -> dict[str, Any]:
    if meta.kind == "image" and is_safe_inline_image(meta.filename, meta.mime_type):
        return {
            "file": meta.model_dump(mode="json"),
            "kind": meta.kind,
            "preview_type": "image",
            "inline_url": f"/api/files/{meta.id}?inline=1",
            "download_url": f"/api/files/{meta.id}",
        }

    if table_data is not None and (table_data.get("columns") is not None):
        columns = list(table_data.get("columns") or [])
        all_rows = list(table_data.get("rows") or [])
        clamped_rows = max(1, min(int(max_rows), 1000))
        sliced_rows = all_rows[:clamped_rows]
        return {
            "file": meta.model_dump(mode="json"),
            "kind": meta.kind,
            "preview_type": "table",
            "columns": columns,
            "rows": sliced_rows,
            "total_rows": len(all_rows),
            "total_cols": len(columns),
            "truncated": len(all_rows) > len(sliced_rows),
            "download_url": f"/api/files/{meta.id}",
        }

    clamped_chars = max(200, min(int(max_chars), 200000))
    truncated = len(text) > clamped_chars
    return {
        "file": meta.model_dump(mode="json"),
        "kind": meta.kind,
        "preview_type": "text",
        "language": detect_language(meta.filename),
        "text": text[:clamped_chars],
        "char_count": len(text),
        "truncated": truncated,
        "download_url": f"/api/files/{meta.id}",
    }


class LocalFileStorage:
    """本地分层文件存储：按 `.data/<user_id>/files/YYYY/MM/DD/<file_id>.{bin,meta.json,text.txt}` 隔离保存。"""

    def __init__(self, base_dir: Path | str = Path(".data"), *, user_id: str = "default") -> None:
        self.base_dir = Path(base_dir)
        self.user_id = _safe_user_id(user_id)
        self.base_dir.mkdir(parents=True, exist_ok=True)

    def _user_files_root(self, user_id: str) -> Path:
        return self.base_dir / _safe_user_id(user_id) / "files"

    def _find_meta_path(self, file_id: str, *, user_id: str) -> Path | None:
        try:
            clean_id = _validate_file_id(file_id)
        except ValueError:
            return None
        root = self._user_files_root(user_id)
        if not root.exists():
            return None
        matches = list(root.rglob(f"{clean_id}.meta.json"))
        return matches[0] if matches else None

    async def save_bytes(
        self,
        *,
        user_id: str,
        filename: str,
        content: bytes,
        mime_type: str = "",
        kind_override: str | None = None,
        version: int = 1,
    ) -> FileAttachment:
        owner = _safe_user_id(user_id)
        clean_name = sanitize_filename(filename)
        kind, effective_mime = detect_kind_and_mime(clean_name, mime_type, kind_override=kind_override)
        parsed = parse_file_content(clean_name, content, effective_mime, kind)

        now = datetime.now(timezone.utc)
        file_id = f"file_{uuid4().hex[:12]}"
        day_dir = self._user_files_root(owner) / f"{now.year:04d}" / f"{now.month:02d}" / f"{now.day:02d}"
        day_dir.mkdir(parents=True, exist_ok=True)

        meta = FileAttachment(
            id=file_id,
            user_id=owner,
            filename=clean_name,
            mime_type=effective_mime,
            size=len(content),
            kind=kind,
            char_count=len(parsed.text),
            row_count=parsed.row_count,
            col_count=parsed.col_count,
            version=max(1, int(version)),
            created_at=now,
        )

        # 严格仅使用内部 UUID file_id 拼盘路径，绝不触碰原始 filename
        bin_path = day_dir / f"{file_id}.bin"
        meta_path = day_dir / f"{file_id}.meta.json"
        text_path = day_dir / f"{file_id}.text.txt"
        table_path = day_dir / f"{file_id}.table.json"

        bin_path.write_bytes(content)
        if parsed.text:
            text_path.write_text(parsed.text, encoding="utf-8")
        if parsed.columns is not None and parsed.rows is not None:
            table_path.write_text(
                json.dumps({"columns": parsed.columns, "rows": parsed.rows}, ensure_ascii=False),
                encoding="utf-8",
            )
        meta_path.write_text(meta.model_dump_json(indent=2), encoding="utf-8")
        return meta

    async def get_meta(self, file_id: str, *, user_id: str) -> FileAttachment | None:
        owner = _safe_user_id(user_id)
        meta_path = self._find_meta_path(file_id, user_id=owner)
        if meta_path is None or not meta_path.exists():
            return None
        meta = FileAttachment.model_validate_json(meta_path.read_text(encoding="utf-8"))
        if _safe_user_id(meta.user_id) != owner:
            return None
        return meta

    async def read_bytes(self, file_id: str, *, user_id: str) -> tuple[FileAttachment, bytes] | None:
        owner = _safe_user_id(user_id)
        meta_path = self._find_meta_path(file_id, user_id=owner)
        if meta_path is None or not meta_path.exists():
            return None
        meta = FileAttachment.model_validate_json(meta_path.read_text(encoding="utf-8"))
        if _safe_user_id(meta.user_id) != owner:
            return None
        bin_path = meta_path.with_name(f"{meta.id}.bin")
        if not bin_path.exists():
            return None
        return meta, bin_path.read_bytes()

    def _maybe_reparse_stale_fallback(self, meta: FileAttachment, meta_path: Path) -> tuple[FileAttachment, str, dict[str, Any] | None]:
        """若之前因缺少可选依赖写入了降级提示，且如今依赖已安装，则自动从 .bin 重新解析并刷新缓存。"""
        text_path = meta_path.with_name(f"{meta.id}.text.txt")
        table_path = meta_path.with_name(f"{meta.id}.table.json")
        full_text = text_path.read_text(encoding="utf-8") if text_path.exists() else ""
        table_data = json.loads(table_path.read_text(encoding="utf-8")) if table_path.exists() else None

        if full_text.startswith("[提示] 当前环境未安装"):
            bin_path = meta_path.with_name(f"{meta.id}.bin")
            if bin_path.exists():
                parsed = parse_file_content(meta.filename, bin_path.read_bytes(), meta.mime_type, meta.kind)
                if parsed.text and not parsed.text.startswith("[提示] 当前环境未安装"):
                    full_text = parsed.text
                    text_path.write_text(full_text, encoding="utf-8")
                    if parsed.columns is not None and parsed.rows is not None:
                        table_data = {"columns": parsed.columns, "rows": parsed.rows}
                        table_path.write_text(json.dumps(table_data, ensure_ascii=False), encoding="utf-8")
                    meta = meta.model_copy(
                        update={
                            "char_count": len(full_text),
                            "row_count": parsed.row_count,
                            "col_count": parsed.col_count,
                        }
                    )
                    meta_path.write_text(meta.model_dump_json(indent=2), encoding="utf-8")
        return meta, full_text, table_data

    async def read_text(
        self,
        file_id: str,
        *,
        user_id: str,
        offset: int = 0,
        limit: int = 4000,
    ) -> tuple[FileAttachment, str, int, bool] | None:
        owner = _safe_user_id(user_id)
        meta_path = self._find_meta_path(file_id, user_id=owner)
        if meta_path is None or not meta_path.exists():
            return None
        meta = FileAttachment.model_validate_json(meta_path.read_text(encoding="utf-8"))
        if _safe_user_id(meta.user_id) != owner:
            return None
        meta, full_text, _ = self._maybe_reparse_stale_fallback(meta, meta_path)
        start = max(0, int(offset))
        size = max(1, min(int(limit), 20000))
        chunk = full_text[start : start + size]
        has_more = (start + len(chunk)) < len(full_text)
        return meta, chunk, len(full_text), has_more

    async def get_preview(
        self,
        file_id: str,
        *,
        user_id: str,
        max_rows: int = 200,
        max_chars: int = 50000,
    ) -> dict[str, Any] | None:
        owner = _safe_user_id(user_id)
        meta_path = self._find_meta_path(file_id, user_id=owner)
        if meta_path is None or not meta_path.exists():
            return None
        meta = FileAttachment.model_validate_json(meta_path.read_text(encoding="utf-8"))
        if _safe_user_id(meta.user_id) != owner:
            return None
        meta, full_text, table_data = self._maybe_reparse_stale_fallback(meta, meta_path)
        return _build_preview_payload(
            meta,
            text=full_text,
            table_data=table_data,
            max_rows=max_rows,
            max_chars=max_chars,
        )

    async def delete(self, file_id: str, *, user_id: str) -> bool:
        owner = _safe_user_id(user_id)
        meta_path = self._find_meta_path(file_id, user_id=owner)
        if meta_path is None or not meta_path.exists():
            return False
        meta = FileAttachment.model_validate_json(meta_path.read_text(encoding="utf-8"))
        if _safe_user_id(meta.user_id) != owner:
            return False
        for suffix in (".bin", ".meta.json", ".text.txt", ".table.json"):
            target = meta_path.with_name(f"{meta.id}{suffix}")
            if target.exists():
                target.unlink()
        return True

    async def exists_for_other_user(self, file_id: str, *, user_id: str) -> bool:
        try:
            clean_id = _validate_file_id(file_id)
        except ValueError:
            return False
        owner = _safe_user_id(user_id)
        if not self.base_dir.exists():
            return False
        for candidate_dir in self.base_dir.iterdir():
            if not candidate_dir.is_dir() or candidate_dir.name == owner:
                continue
            files_root = candidate_dir / "files"
            if files_root.exists() and any(files_root.rglob(f"{clean_id}.meta.json")):
                return True
        return False


class InMemoryFileStorage:
    """内存版文件存储实现（供单元测试与无磁盘模式使用，保持严格 user_id 隔离）。"""

    def __init__(self, *, user_id: str = "default") -> None:
        self.user_id = _safe_user_id(user_id)
        self._records: dict[str, tuple[FileAttachment, bytes, str, dict[str, Any] | None]] = {}

    async def save_bytes(
        self,
        *,
        user_id: str,
        filename: str,
        content: bytes,
        mime_type: str = "",
        kind_override: str | None = None,
        version: int = 1,
    ) -> FileAttachment:
        owner = _safe_user_id(user_id)
        clean_name = sanitize_filename(filename)
        kind, effective_mime = detect_kind_and_mime(clean_name, mime_type, kind_override=kind_override)
        parsed = parse_file_content(clean_name, content, effective_mime, kind)

        meta = FileAttachment(
            id=f"file_{uuid4().hex[:12]}",
            user_id=owner,
            filename=clean_name,
            mime_type=effective_mime,
            size=len(content),
            kind=kind,
            char_count=len(parsed.text),
            row_count=parsed.row_count,
            col_count=parsed.col_count,
            version=max(1, int(version)),
        )
        table_data = (
            {"columns": parsed.columns, "rows": parsed.rows}
            if parsed.columns is not None and parsed.rows is not None
            else None
        )
        self._records[meta.id] = (meta, bytes(content), parsed.text, table_data)
        return meta

    async def get_meta(self, file_id: str, *, user_id: str) -> FileAttachment | None:
        owner = _safe_user_id(user_id)
        rec = self._records.get(file_id)
        if rec is None or rec[0].user_id != owner:
            return None
        return rec[0].model_copy(deep=True)

    async def read_bytes(self, file_id: str, *, user_id: str) -> tuple[FileAttachment, bytes] | None:
        owner = _safe_user_id(user_id)
        rec = self._records.get(file_id)
        if rec is None or rec[0].user_id != owner:
            return None
        return rec[0].model_copy(deep=True), rec[1]

    async def read_text(
        self,
        file_id: str,
        *,
        user_id: str,
        offset: int = 0,
        limit: int = 4000,
    ) -> tuple[FileAttachment, str, int, bool] | None:
        owner = _safe_user_id(user_id)
        rec = self._records.get(file_id)
        if rec is None or rec[0].user_id != owner:
            return None
        full_text = rec[2]
        start = max(0, int(offset))
        size = max(1, min(int(limit), 20000))
        chunk = full_text[start : start + size]
        has_more = (start + len(chunk)) < len(full_text)
        return rec[0].model_copy(deep=True), chunk, len(full_text), has_more

    async def get_preview(
        self,
        file_id: str,
        *,
        user_id: str,
        max_rows: int = 200,
        max_chars: int = 50000,
    ) -> dict[str, Any] | None:
        owner = _safe_user_id(user_id)
        rec = self._records.get(file_id)
        if rec is None or rec[0].user_id != owner:
            return None
        return _build_preview_payload(
            rec[0].model_copy(deep=True),
            text=rec[2],
            table_data=rec[3],
            max_rows=max_rows,
            max_chars=max_chars,
        )

    async def delete(self, file_id: str, *, user_id: str) -> bool:
        owner = _safe_user_id(user_id)
        rec = self._records.get(file_id)
        if rec is None or rec[0].user_id != owner:
            return False
        del self._records[file_id]
        return True

    async def exists_for_other_user(self, file_id: str, *, user_id: str) -> bool:
        owner = _safe_user_id(user_id)
        rec = self._records.get(file_id)
        return rec is not None and rec[0].user_id != owner
