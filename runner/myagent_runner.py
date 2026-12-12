"""MyAgent 独立轻量本地执行代理（myagent-runner）。

零第三方依赖（仅使用 Python 3.10+ 标准库），可直接通过一键命令下载并在任意 Windows / Linux / macOS 电脑运行：

    # Windows PowerShell 一键下载并连接：
    irm http://10.13.3.148:8000/api/runner/script -OutFile myagent_runner.py; py -3 myagent_runner.py connect --server http://10.13.3.148:8000 --token rtok_xxx --dir .

    # Linux / macOS 一键下载并连接：
    curl -fsSL http://10.13.3.148:8000/api/runner/script -o myagent_runner.py && python3 myagent_runner.py connect --server http://10.13.3.148:8000 --token rtok_xxx --dir .

特性：
- 主动反向连接服务器 `/ws/runner`，穿透 NAT，无需公网 IP 或 frp；
- 多 Shell 自动探测与封装（Windows: pwsh / PowerShell -EncodedCommand + $LASTEXITCODE / CMD UTF-8+GBK 解码；Linux/macOS: bash / sh）；
- 并发安全 WebSocket 写帧锁（asyncio.Lock）+ 持久凭证（~/.myagent/runner.json）+ 指数退避自动重连（1s -> 2s -> 5s -> 15s）；
- 实时分片流式推送 stdout/stderr，收到 cancel 帧立即强杀进程树并回传已收集的部分输出；
- 严格校验 `cwd` 必须位于 `--dir` 允许根目录内，按 Ctrl+C 随时安全断开。
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import hashlib
import json
import os
import platform
import secrets
import shutil
import signal
import socket
import ssl
import struct
import subprocess
import sys
import time
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any
from urllib.parse import urlencode, urlsplit

RUNNER_VERSION = "1.1.0"
_WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
RECONNECT_BACKOFF_SECONDS: tuple[int, ...] = (1, 2, 5, 15)
DEFAULT_CONFIG_PATH = Path.home() / ".myagent" / "runner.json"

_SENSITIVE_ENV_KEYWORDS = (
    "API_KEY",
    "SECRET",
    "PASSWORD",
    "PASSWD",
    "TOKEN",
    "CREDENTIAL",
    "PRIVATE_KEY",
    "DATABASE_URL",
    "POSTGRES_URL",
    "MONGO_URL",
    "REDIS_URL",
    "AWS_ACCESS",
    "AWS_SECRET",
)

ChunkCallback = Callable[[str, str], Awaitable[None]]


def build_sanitized_env() -> dict[str, str]:
    cleaned: dict[str, str] = {}
    for key, value in os.environ.items():
        upper = key.upper()
        if any(kw in upper for kw in _SENSITIVE_ENV_KEYWORDS):
            continue
        cleaned[key] = value
    cleaned.setdefault("PYTHONIOENCODING", "utf-8")
    cleaned.setdefault("PYTHONUTF8", "1")
    return cleaned


def normalize_shell_name(shell: str | None) -> str:
    raw = (shell or "").strip().lower()
    if not raw or raw == "auto":
        return "auto"
    aliases = {
        "pwsh": "pwsh",
        "pwsh.exe": "pwsh",
        "powershell7": "pwsh",
        "powershell": "powershell",
        "powershell.exe": "powershell",
        "ps": "powershell",
        "cmd": "cmd",
        "cmd.exe": "cmd",
        "bash": "bash",
        "sh": "sh",
    }
    if raw not in aliases:
        raise ValueError(f"不支持的 shell `{shell}`，可选：auto / pwsh / powershell / cmd / bash / sh")
    return aliases[raw]


def encode_powershell_command(command: str) -> str:
    """将命令包装为 UTF-8 输出 + 透传 $LASTEXITCODE 的 UTF-16LE Base64 脚本。"""
    script = (
        "$OutputEncoding = [System.Text.UTF8Encoding]::new($false)\n"
        "[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)\n"
        "[Console]::InputEncoding = [System.Text.UTF8Encoding]::new($false)\n"
        "try { chcp 65001 > $null } catch {}\n"
        "$LASTEXITCODE = 0\n"
        f"{command}\n"
        "if ($null -ne $LASTEXITCODE -and $LASTEXITCODE -ne 0) { exit $LASTEXITCODE }\n"
    )
    return base64.b64encode(script.encode("utf-16-le")).decode("ascii")


def decode_shell_output(raw: bytes, *, prefer_gbk_fallback: bool = False) -> str:
    """优先 UTF-8 解码；CMD 模式下 UTF-8 异常或出现替换符时自动回退 GBK。"""
    if not raw:
        return ""
    try:
        decoded = raw.decode("utf-8")
        if prefer_gbk_fallback and "\ufffd" in decoded:
            gbk_try = raw.decode("gbk", errors="replace")
            if gbk_try.count("\ufffd") < decoded.count("\ufffd"):
                return gbk_try
        return decoded
    except UnicodeDecodeError:
        if prefer_gbk_fallback:
            try:
                return raw.decode("gbk")
            except UnicodeDecodeError:
                return raw.decode("gbk", errors="replace")
        return raw.decode("utf-8", errors="replace")


def _probe_shell_version(shell: str) -> str:
    try:
        if shell in ("pwsh", "powershell"):
            proc = subprocess.run(
                [shell, "-NoProfile", "-NonInteractive", "-Command", "$PSVersionTable.PSVersion.ToString()"],
                capture_output=True,
                text=True,
                timeout=3,
                check=False,
            )
            lines = (proc.stdout or "").strip().splitlines()
            if lines:
                return f"PowerShell {lines[0].strip()}"
            return "PowerShell"
        if shell == "cmd":
            proc = subprocess.run(["cmd.exe", "/d", "/c", "ver"], capture_output=True, timeout=3, check=False)
            text = decode_shell_output(proc.stdout or b"", prefer_gbk_fallback=True).strip()
            return text.splitlines()[0].strip() if text else "CMD"
        if shell == "bash":
            proc = subprocess.run(["bash", "--version"], capture_output=True, text=True, timeout=3, check=False)
            lines = (proc.stdout or "").strip().splitlines()
            return lines[0].strip() if lines else "bash"
    except Exception:  # noqa: BLE001
        pass
    return shell


def detect_available_shells(preferred: str = "auto") -> dict[str, Any]:
    """探测本机可用终端列表，并按优先级选出默认 Shell 及版本信息。"""
    is_win = sys.platform == "win32"
    candidates = ("pwsh", "powershell", "cmd", "bash") if is_win else ("bash", "sh", "pwsh")
    shells: list[str] = []
    for name in candidates:
        exe = f"{name}.exe" if (is_win and name in ("pwsh", "powershell", "cmd")) else name
        if shutil.which(exe) or shutil.which(name):
            shells.append(name)
    if not shells:
        shells = ["cmd"] if is_win else ["sh"]

    pref = normalize_shell_name(preferred)
    if pref != "auto" and pref in shells:
        default_shell = pref
    else:
        default_shell = shells[0]
    return {
        "shells": shells,
        "default_shell": default_shell,
        "shell_version": _probe_shell_version(default_shell),
    }


def build_shell_argv(command: str, shell: str, *, default_shell: str) -> tuple[list[str], str, bool]:
    """按目标 Shell 构造执行参数，返回 (argv, resolved_shell, gbk_fallback)。"""
    norm = normalize_shell_name(shell)
    resolved = default_shell if norm == "auto" else norm
    if resolved == "pwsh":
        return (
            ["pwsh", "-NoProfile", "-NonInteractive", "-EncodedCommand", encode_powershell_command(command)],
            "pwsh",
            False,
        )
    if resolved == "powershell":
        return (
            ["powershell", "-NoProfile", "-NonInteractive", "-EncodedCommand", encode_powershell_command(command)],
            "powershell",
            False,
        )
    if resolved == "cmd":
        return (
            ["cmd.exe", "/d", "/s", "/c", f"chcp 65001 >nul & {command}"],
            "cmd",
            True,
        )
    if resolved == "sh":
        return (["sh", "-lc", command], "sh", False)
    return (["bash", "-lc", command], "bash", False)


def resolve_confined_cwd(cwd: str | None, allowed_root: Path) -> Path:
    """强制校验工作目录位于 allowed_root 之内，禁止路径穿越和符号链接逃逸。"""
    root = allowed_root.expanduser().resolve()
    raw = (cwd or "").strip()
    if not raw or raw in (".", "./"):
        return root

    candidate = Path(raw).expanduser()
    if not candidate.is_absolute():
        candidate = root / candidate
    resolved = candidate.resolve()

    try:
        inside = resolved == root or resolved.is_relative_to(root)
    except ValueError:
        inside = False
    if not inside:
        raise PermissionError(f"本地目录越界：`{resolved}` 不在允许目录 `{root}` 范围内。")
    if not resolved.exists() or not resolved.is_dir():
        raise FileNotFoundError(f"目标工作目录不存在：`{resolved}`。")
    return resolved


def build_ws_url(server_url: str, token: str) -> str:
    raw = server_url.strip().rstrip("/")
    if not raw:
        raise ValueError("--server 不能为空")
    if "://" not in raw:
        raw = f"http://{raw}"
    parsed = urlsplit(raw)
    if parsed.scheme in ("http", "ws"):
        ws_scheme = "ws"
    elif parsed.scheme in ("https", "wss"):
        ws_scheme = "wss"
    else:
        raise ValueError(f"不支持的服务器协议: {parsed.scheme}")
    base_path = parsed.path.rstrip("/")
    ws_path = f"{base_path}/ws/runner" if not base_path.endswith("/ws/runner") else base_path
    query = urlencode({"token": token})
    return f"{ws_scheme}://{parsed.netloc}{ws_path}?{query}"


def load_saved_runner_config(config_path: Path = DEFAULT_CONFIG_PATH) -> dict[str, Any]:
    if not config_path.exists():
        return {}
    try:
        data = json.loads(config_path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:  # noqa: BLE001
        return {}


def save_runner_config(payload: dict[str, Any], config_path: Path = DEFAULT_CONFIG_PATH) -> None:
    config_path.parent.mkdir(parents=True, exist_ok=True)
    config_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    if sys.platform != "win32":
        try:
            os.chmod(config_path, 0o600)
        except OSError:
            pass


class WebSocketClosedError(Exception):
    def __init__(self, code: int = 1000, reason: str = "") -> None:
        super().__init__(f"WebSocket closed ({code}): {reason}")
        self.code = code
        self.reason = reason


class StdlibAsyncWebSocket:
    """纯标准库实现的异步 RFC 6455 WebSocket 客户端（含写帧 asyncio.Lock 并发保护）。"""

    def __init__(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self._reader = reader
        self._writer = writer
        self._write_lock = asyncio.Lock()
        self._closed = False

    @classmethod
    async def connect(cls, ws_url: str, *, timeout: float = 15.0) -> StdlibAsyncWebSocket:
        parsed = urlsplit(ws_url)
        use_ssl = parsed.scheme == "wss"
        host = parsed.hostname or ""
        if not host:
            raise ValueError(f"无效的 WebSocket 地址: {ws_url}")
        port = parsed.port or (443 if use_ssl else 80)
        path = parsed.path or "/"
        if parsed.query:
            path = f"{path}?{parsed.query}"

        ssl_ctx = ssl.create_default_context() if use_ssl else None
        reader, writer = await asyncio.wait_for(
            asyncio.open_connection(host, port, ssl=ssl_ctx, server_hostname=host if use_ssl else None),
            timeout=timeout,
        )

        key = base64.b64encode(secrets.token_bytes(16)).decode("ascii")
        host_header = f"{host}:{port}" if (use_ssl and port != 443) or (not use_ssl and port != 80) else host
        request_lines = [
            f"GET {path} HTTP/1.1",
            f"Host: {host_header}",
            "Upgrade: websocket",
            "Connection: Upgrade",
            f"Sec-WebSocket-Key: {key}",
            "Sec-WebSocket-Version: 13",
            f"User-Agent: myagent-runner/{RUNNER_VERSION}",
            "",
            "",
        ]
        writer.write("\r\n".join(request_lines).encode("ascii"))
        await writer.drain()

        status_line = (await asyncio.wait_for(reader.readline(), timeout=timeout)).decode("latin1").strip()
        if " 101 " not in status_line:
            body_hint = ""
            try:
                rest = await asyncio.wait_for(reader.read(512), timeout=2.0)
                body_hint = rest.decode("utf-8", errors="replace").strip()
            except Exception:  # noqa: BLE001
                pass
            writer.close()
            raise ConnectionError(f"WebSocket 握手失败: {status_line} {body_hint}".strip())

        headers: dict[str, str] = {}
        while True:
            line = await asyncio.wait_for(reader.readline(), timeout=timeout)
            if line in (b"\r\n", b"\n", b""):
                break
            decoded = line.decode("latin1").strip()
            if ":" in decoded:
                k, v = decoded.split(":", 1)
                headers[k.strip().lower()] = v.strip()

        expected_accept = base64.b64encode(hashlib.sha1((key + _WS_GUID).encode("ascii")).digest()).decode("ascii")
        if headers.get("sec-websocket-accept") != expected_accept:
            writer.close()
            raise ConnectionError("WebSocket Sec-WebSocket-Accept 校验失败。")

        return cls(reader, writer)

    @staticmethod
    def encode_client_frame(opcode: int, payload: bytes) -> bytes:
        mask_key = secrets.token_bytes(4)
        length = len(payload)
        header = bytearray([0x80 | (opcode & 0x0F)])
        if length < 126:
            header.append(0x80 | length)
        elif length < 65536:
            header.append(0x80 | 126)
            header.extend(struct.pack("!H", length))
        else:
            header.append(0x80 | 127)
            header.extend(struct.pack("!Q", length))
        header.extend(mask_key)
        masked = bytes(b ^ mask_key[i & 3] for i, b in enumerate(payload))
        return bytes(header) + masked

    async def _send_frame(self, opcode: int, payload: bytes) -> None:
        if self._closed:
            return
        frame = self.encode_client_frame(opcode, payload)
        async with self._write_lock:
            if self._closed:
                return
            self._writer.write(frame)
            await self._writer.drain()

    async def send_json(self, data: dict[str, Any]) -> None:
        raw = json.dumps(data, ensure_ascii=False).encode("utf-8")
        await self._send_frame(0x1, raw)

    async def send_pong(self, payload: bytes = b"") -> None:
        await self._send_frame(0xA, payload[:125])

    async def close(self, code: int = 1000, reason: str = "") -> None:
        if self._closed:
            return
        payload = struct.pack("!H", code) + reason.encode("utf-8")[:120]
        frame = self.encode_client_frame(0x8, payload)
        async with self._write_lock:
            if self._closed:
                return
            self._closed = True
            try:
                self._writer.write(frame)
                await self._writer.drain()
            except Exception:  # noqa: BLE001
                pass
            try:
                self._writer.close()
                await asyncio.wait_for(self._writer.wait_closed(), timeout=2.0)
            except Exception:  # noqa: BLE001
                pass

    async def recv_json(self) -> dict[str, Any]:
        fragments: list[bytes] = []
        while True:
            head = await self._reader.readexactly(2)
            b1, b2 = head[0], head[1]
            fin = bool(b1 & 0x80)
            opcode = b1 & 0x0F
            masked = bool(b2 & 0x80)
            length = b2 & 0x7F

            if length == 126:
                length = struct.unpack("!H", await self._reader.readexactly(2))[0]
            elif length == 127:
                length = struct.unpack("!Q", await self._reader.readexactly(8))[0]

            mask_key = await self._reader.readexactly(4) if masked else b""
            payload = await self._reader.readexactly(length) if length else b""
            if masked:
                payload = bytes(b ^ mask_key[i & 3] for i, b in enumerate(payload))

            if opcode == 0x8:  # Close
                code = struct.unpack("!H", payload[:2])[0] if len(payload) >= 2 else 1000
                reason = payload[2:].decode("utf-8", errors="replace") if len(payload) > 2 else ""
                await self.close(code=code)
                raise WebSocketClosedError(code, reason)
            if opcode == 0x9:  # Ping
                await self.send_pong(payload)
                continue
            if opcode == 0xA:  # Pong
                continue
            if opcode in (0x1, 0x0):  # Text or Continuation
                fragments.append(payload)
                if fin:
                    text = b"".join(fragments).decode("utf-8", errors="replace")
                    fragments.clear()
                    parsed = json.loads(text)
                    if isinstance(parsed, dict):
                        return parsed
                    raise ValueError("期望 JSON 对象帧")


async def _kill_process_tree(proc: asyncio.subprocess.Process) -> None:
    if proc.returncode is not None:
        return
    try:
        if sys.platform == "win32":
            killer = await asyncio.create_subprocess_exec(
                "taskkill",
                "/PID",
                str(proc.pid),
                "/T",
                "/F",
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
            )
            try:
                await asyncio.wait_for(killer.wait(), timeout=5.0)
            except TimeoutError:
                killer.kill()
        else:
            try:
                os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
            except ProcessLookupError:
                pass
            except PermissionError:
                proc.kill()
    except Exception:  # noqa: BLE001
        try:
            proc.kill()
        except ProcessLookupError:
            pass
    try:
        await asyncio.wait_for(proc.wait(), timeout=3.0)
    except Exception:  # noqa: BLE001
        pass


async def execute_local_command(
    command: str,
    *,
    allowed_root: Path,
    cwd: str | None = None,
    shell: str = "auto",
    default_shell: str | None = None,
    timeout: int = 30,
    on_chunk: ChunkCallback | None = None,
    cancel_event: asyncio.Event | None = None,
) -> dict[str, Any]:
    """在本地允许目录内异步流式执行单条命令，支持多 Shell、GBK 回退与单命令终止。"""
    try:
        work_dir = resolve_confined_cwd(cwd, allowed_root)
    except PermissionError as exc:
        return {
            "exit_code": -1,
            "stdout": "",
            "stderr": str(exc),
            "cwd": str(allowed_root.resolve()),
            "duration_ms": 0,
            "timed_out": False,
            "terminated_by_user": False,
            "rejected": True,
            "error": str(exc),
        }
    except Exception as exc:  # noqa: BLE001
        return {
            "exit_code": -1,
            "stdout": "",
            "stderr": str(exc),
            "cwd": str(allowed_root.resolve()),
            "duration_ms": 0,
            "timed_out": False,
            "terminated_by_user": False,
            "error": str(exc),
        }

    fallback_shell = default_shell or ("powershell" if sys.platform == "win32" else "bash")
    try:
        argv, resolved_shell, gbk_fallback = build_shell_argv(command, shell, default_shell=fallback_shell)
    except ValueError as exc:
        return {
            "exit_code": -1,
            "stdout": "",
            "stderr": str(exc),
            "cwd": str(work_dir),
            "duration_ms": 0,
            "timed_out": False,
            "terminated_by_user": False,
            "error": str(exc),
        }

    effective_timeout = max(1, min(int(timeout or 30), 300))
    env = build_sanitized_env()
    started = time.perf_counter()
    kwargs: dict[str, Any] = {} if sys.platform == "win32" else {"start_new_session": True}

    proc = await asyncio.create_subprocess_exec(
        *argv,
        cwd=str(work_dir),
        env=env,
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        **kwargs,
    )

    out_chunks: list[bytes] = []
    err_chunks: list[bytes] = []

    async def _pump(stream: asyncio.StreamReader | None, bucket: list[bytes], name: str) -> None:
        if stream is None:
            return
        while True:
            chunk = await stream.read(2048)
            if not chunk:
                break
            bucket.append(chunk)
            if on_chunk is not None:
                text = decode_shell_output(chunk, prefer_gbk_fallback=gbk_fallback)
                if text:
                    try:
                        await on_chunk(name, text)
                    except Exception:  # noqa: BLE001
                        pass

    pump_task = asyncio.gather(
        _pump(proc.stdout, out_chunks, "stdout"),
        _pump(proc.stderr, err_chunks, "stderr"),
    )
    wait_task = asyncio.create_task(proc.wait())
    cancel_waiter = asyncio.create_task(cancel_event.wait()) if cancel_event is not None else None

    timed_out = False
    terminated_by_user = False
    try:
        waiters: set[asyncio.Task[Any]] = {wait_task}
        if cancel_waiter is not None:
            waiters.add(cancel_waiter)
        done, pending = await asyncio.wait(waiters, timeout=effective_timeout, return_when=asyncio.FIRST_COMPLETED)
        if not done:
            timed_out = True
            await _kill_process_tree(proc)
        elif cancel_waiter is not None and cancel_waiter in done and not wait_task.done():
            terminated_by_user = True
            await _kill_process_tree(proc)

        for p in pending:
            p.cancel()
            try:
                await p
            except asyncio.CancelledError:
                pass
        try:
            await asyncio.wait_for(pump_task, timeout=2.0)
        except Exception:  # noqa: BLE001
            pump_task.cancel()
    except asyncio.CancelledError:
        if cancel_waiter is not None and not cancel_waiter.done():
            cancel_waiter.cancel()
        if not wait_task.done():
            wait_task.cancel()
        await _kill_process_tree(proc)
        pump_task.cancel()
        raise

    stdout = decode_shell_output(b"".join(out_chunks), prefer_gbk_fallback=gbk_fallback)
    stderr = decode_shell_output(b"".join(err_chunks), prefer_gbk_fallback=gbk_fallback)
    if timed_out:
        note = f"本地命令执行超时（>{effective_timeout}s），已强杀进程树。"
        stderr = f"{stderr}\n{note}".strip() if stderr else note
    elif terminated_by_user:
        note = "命令已被用户手动终止。"
        stderr = f"{stderr}\n{note}".strip() if stderr else note

    duration_ms = int((time.perf_counter() - started) * 1000)
    exit_code = -1 if (timed_out or terminated_by_user) else int(proc.returncode or 0)
    return {
        "exit_code": exit_code,
        "stdout": stdout,
        "stderr": stderr,
        "cwd": str(work_dir),
        "shell": resolved_shell,
        "duration_ms": duration_ms,
        "timed_out": timed_out,
        "terminated_by_user": terminated_by_user,
        "error": "",
    }


def _should_stop_reconnecting(close_code: int, reason: str) -> bool:
    if close_code in (4401, 4403, 4503):
        return True
    lower = (reason or "").lower()
    if close_code == 1000 and any(kw in lower for kw in ("revoked", "disconnected by user", "replaced")):
        return True
    return False


async def run_connect(
    server: str,
    token: str,
    allowed_dir: Path,
    *,
    preferred_shell: str = "auto",
    save_config: bool = True,
    config_path: Path = DEFAULT_CONFIG_PATH,
    max_reconnect_attempts: int | None = None,
    connect_fn: Callable[[str], Awaitable[Any]] | None = None,
) -> None:
    root = allowed_dir.expanduser().resolve()
    if not root.exists() or not root.is_dir():
        raise SystemExit(f"错误：指定的允许目录不存在或不是目录：{root}")

    shell_info = detect_available_shells(preferred_shell)
    hostname = socket.gethostname()
    os_label = f"{platform.system()} {platform.release()}".strip()
    active_token = token
    attempt = 0
    ws_connect = connect_fn or StdlibAsyncWebSocket.connect

    print(f"[myagent-runner] 允许工作根目录: {root}", flush=True)
    print(
        f"[myagent-runner] 检测到终端: {','.join(shell_info['shells'])} | 默认: {shell_info['default_shell']} ({shell_info['shell_version']})",
        flush=True,
    )

    while True:
        ws_url = build_ws_url(server, active_token)
        ws: Any | None = None
        active_tasks: dict[str, asyncio.Task[None]] = {}
        cancel_events: dict[str, asyncio.Event] = {}
        hb_task: asyncio.Task[None] | None = None
        try:
            print(f"[myagent-runner] 正在连接服务器: {server}", flush=True)
            ws = await ws_connect(ws_url)
            await ws.send_json(
                {
                    "type": "hello",
                    "hostname": hostname,
                    "os": os_label,
                    "allowed_root": str(root),
                    "shells": shell_info["shells"],
                    "default_shell": shell_info["default_shell"],
                    "shell_version": shell_info["shell_version"],
                    "version": RUNNER_VERSION,
                }
            )

            async def _heartbeat_loop(conn_ws: Any) -> None:
                while True:
                    await asyncio.sleep(20)
                    await conn_ws.send_json({"type": "ping"})

            async def _handle_exec(conn_ws: Any, req_id: str, command: str, cwd: str, shell_req: str, timeout: int) -> None:
                ts = time.strftime("%H:%M:%S")
                print(f"\n[{ts}] >>> 执行命令 ({req_id} | shell={shell_req}): {command}", flush=True)
                if cwd:
                    print(f"[{ts}]     工作目录: {cwd}", flush=True)
                c_evt = asyncio.Event()
                cancel_events[req_id] = c_evt

                async def _emit_chunk(stream_name: str, chunk_text: str) -> None:
                    await conn_ws.send_json(
                        {
                            "type": "chunk",
                            "request_id": req_id,
                            "stream": stream_name,
                            "data": chunk_text,
                        }
                    )

                try:
                    res = await execute_local_command(
                        command,
                        allowed_root=root,
                        cwd=cwd,
                        shell=shell_req,
                        default_shell=shell_info["default_shell"],
                        timeout=timeout,
                        on_chunk=_emit_chunk,
                        cancel_event=c_evt,
                    )
                    status = (
                        "CANCELLED"
                        if res.get("terminated_by_user")
                        else ("TIMEOUT" if res["timed_out"] else ("REJECTED" if res.get("rejected") else f"exit={res['exit_code']}"))
                    )
                    print(f"[{ts}] <<< 完成 ({req_id}): {status} ({res['duration_ms']}ms)", flush=True)
                    await conn_ws.send_json({"type": "result", "request_id": req_id, **res})
                finally:
                    cancel_events.pop(req_id, None)
                    active_tasks.pop(req_id, None)

            hb_task = asyncio.create_task(_heartbeat_loop(ws))
            while True:
                msg = await ws.recv_json()
                msg_type = str(msg.get("type") or "").strip().lower()
                if msg_type == "welcome":
                    attempt = 0  # 连接成功，重置退避计数
                    uid = msg.get("user_id", "")
                    persistent = str(msg.get("persistent_token") or "").strip()
                    if persistent:
                        active_token = persistent
                        if save_config:
                            save_runner_config(
                                {
                                    "server": server,
                                    "persistent_token": persistent,
                                    "allowed_dir": str(root),
                                    "shell": preferred_shell,
                                },
                                config_path=config_path,
                            )
                    print(
                        f"[myagent-runner] 已上线！账号={uid} | 主机={hostname} | 默认Shell={shell_info['default_shell']} | 按 Ctrl+C 随时断开。",
                        flush=True,
                    )
                elif msg_type == "ping":
                    await ws.send_json({"type": "pong"})
                elif msg_type == "pong":
                    continue
                elif msg_type == "exec":
                    req_id = str(msg.get("request_id") or "").strip()
                    cmd = str(msg.get("command") or "")
                    cwd = str(msg.get("cwd") or "")
                    shell_req = str(msg.get("shell") or "auto")
                    timeout = int(msg.get("timeout") or 30)
                    if req_id:
                        active_tasks[req_id] = asyncio.create_task(
                            _handle_exec(ws, req_id, cmd, cwd, shell_req, timeout)
                        )
                elif msg_type == "cancel":
                    req_id = str(msg.get("request_id") or "").strip()
                    evt = cancel_events.get(req_id)
                    if evt is not None:
                        evt.set()
                    else:
                        task = active_tasks.get(req_id)
                        if task is not None and not task.done():
                            task.cancel()
        except WebSocketClosedError as exc:
            print(f"\n[myagent-runner] 连接已关闭: {exc}", flush=True)
            if _should_stop_reconnecting(exc.code, exc.reason):
                print("[myagent-runner] 服务端已吊销或主动断开当前凭证，停止自动重连。", flush=True)
                return
        except (OSError, ConnectionError, asyncio.IncompleteReadError, TimeoutError) as exc:
            print(f"\n[myagent-runner] 连接中断: {exc}", flush=True)
        finally:
            if hb_task is not None:
                hb_task.cancel()
            for evt in list(cancel_events.values()):
                evt.set()
            for task in list(active_tasks.values()):
                if not task.done():
                    task.cancel()
            if active_tasks:
                await asyncio.gather(*active_tasks.values(), return_exceptions=True)
            if ws is not None:
                await ws.close()

        if max_reconnect_attempts is not None and attempt >= max_reconnect_attempts:
            return
        delay = RECONNECT_BACKOFF_SECONDS[min(attempt, len(RECONNECT_BACKOFF_SECONDS) - 1)]
        attempt += 1
        print(f"[myagent-runner] {delay} 秒后自动重连（第 {attempt} 次）…", flush=True)
        await asyncio.sleep(delay)


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="myagent-runner",
        description="MyAgent 本地反向隧道执行代理（零依赖，支持多 Shell 与自动重连）",
    )
    sub = parser.add_subparsers(dest="subcommand", required=True)
    conn = sub.add_parser("connect", help="反向连接 MyAgent 服务器并监听本地命令请求")
    conn.add_argument("--server", default="", help="MyAgent 服务器地址，如 http://10.13.3.148:8000（已保存配置时可省略）")
    conn.add_argument("--token", default="", help="配对令牌或持久令牌（已保存 ~/.myagent/runner.json 时可省略）")
    conn.add_argument("--dir", default="", dest="allowed_dir", help="允许 Agent 操作的本地根目录")
    conn.add_argument(
        "--shell",
        default="auto",
        choices=["auto", "powershell", "pwsh", "cmd", "bash", "sh"],
        help="首选本地终端类型（默认 auto 自动探测）",
    )
    conn.add_argument(
        "--no-save",
        action="store_true",
        help="不将服务端下发的持久重连凭证写入 ~/.myagent/runner.json",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> None:
    args = parse_args(argv)
    if args.subcommand == "connect":
        saved = load_saved_runner_config()
        server = (args.server or str(saved.get("server") or "")).strip()
        token = (args.token or str(saved.get("persistent_token") or "")).strip()
        allowed_dir = (args.allowed_dir or str(saved.get("allowed_dir") or "")).strip()
        preferred_shell = args.shell if args.shell != "auto" else str(saved.get("shell") or "auto")
        if not server or not token or not allowed_dir:
            raise SystemExit("缺少必要参数：首次连接请提供 --server、--token 与 --dir。")
        try:
            asyncio.run(
                run_connect(
                    server,
                    token,
                    Path(allowed_dir),
                    preferred_shell=preferred_shell,
                    save_config=not args.no_save,
                )
            )
        except KeyboardInterrupt:
            print("\n[myagent-runner] 收到 Ctrl+C，已安全断开连接。", flush=True)


if __name__ == "__main__":
    main()
