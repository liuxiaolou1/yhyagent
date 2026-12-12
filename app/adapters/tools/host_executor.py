"""受限宿主机命令执行器（可选回退，默认严格关闭，开启后也仅限管理员 is_admin=True 使用）。

支持多 Shell 封装（pwsh / powershell -EncodedCommand / cmd + GBK 回退 / bash）、
实时流式分片输出与单命令强制终止（进程树强杀）。
"""

from __future__ import annotations

import asyncio
import os
import signal
import sys
import time
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Iterable

from app.domain import CommandResult, ExecutionTarget

from .shell_safety import (
    build_sanitized_env,
    build_shell_argv,
    decode_shell_output,
    detect_available_shells,
    normalize_shell_name,
    resolve_confined_cwd,
)

ChunkCallback = Callable[[str, str], Awaitable[None]]


async def _kill_process_tree(proc: asyncio.subprocess.Process) -> None:
    """跨平台强杀子进程树，防止超时或取消后留下孤儿进程。"""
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


class HostCommandExecutor:
    """宿主机回退执行器：严格受 enabled + is_admin + allowed_roots + 环境变量净化约束。"""

    def __init__(
        self,
        *,
        enabled: bool = False,
        allowed_roots: Iterable[Path | str] = (),
        default_timeout: int = 30,
    ) -> None:
        self.enabled = bool(enabled)
        self.allowed_roots = [Path(r).expanduser().resolve() for r in allowed_roots if str(r).strip()]
        if not self.allowed_roots:
            self.allowed_roots = [Path.cwd().resolve()]
        self.default_timeout = max(1, int(default_timeout))
        self._shell_info = detect_available_shells()

    @property
    def shell_info(self) -> dict:
        return dict(self._shell_info)

    async def execute(
        self,
        command: str,
        *,
        cwd: str | None = None,
        shell: str = "auto",
        timeout: int | None = None,
        is_admin: bool = False,
        on_chunk: ChunkCallback | None = None,
        cancel_event: asyncio.Event | None = None,
    ) -> CommandResult:
        if not self.enabled:
            raise PermissionError("宿主机命令执行默认关闭（SHELL_HOST_ENABLED=false）。")
        if not is_admin:
            raise PermissionError("普通用户禁止在宿主机执行命令，请使用云端 Docker 沙箱或个人本地 Runner。")

        work_dir = resolve_confined_cwd(cwd, self.allowed_roots)
        if not work_dir.exists() or not work_dir.is_dir():
            raise FileNotFoundError(f"工作目录不存在：{work_dir}")

        norm = normalize_shell_name(shell)
        resolved = self._shell_info["default_shell"] if norm == "auto" else norm
        argv, _, gbk_fallback = build_shell_argv(command, resolved)

        effective_timeout = max(1, int(timeout or self.default_timeout))
        env = build_sanitized_env()
        started = time.perf_counter()
        kwargs: dict = {} if sys.platform == "win32" else {"start_new_session": True}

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
            waiters = {wait_task}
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

        stdout_text = decode_shell_output(b"".join(out_chunks), prefer_gbk_fallback=gbk_fallback)
        stderr_text = decode_shell_output(b"".join(err_chunks), prefer_gbk_fallback=gbk_fallback)
        if timed_out:
            note = f"命令执行超时（>{effective_timeout}s），已终止进程树。"
            stderr_text = f"{stderr_text}\n{note}".strip() if stderr_text else note
        elif terminated_by_user:
            note = "命令已被用户手动终止。"
            stderr_text = f"{stderr_text}\n{note}".strip() if stderr_text else note

        duration_ms = int((time.perf_counter() - started) * 1000)
        exit_code = -1 if (timed_out or terminated_by_user) else int(proc.returncode or 0)
        return CommandResult(
            exit_code=exit_code,
            stdout=stdout_text,
            stderr=stderr_text,
            cwd=str(work_dir),
            duration_ms=duration_ms,
            target=ExecutionTarget.CLOUD.value,
            timed_out=timed_out,
            terminated_by_user=terminated_by_user,
        )
