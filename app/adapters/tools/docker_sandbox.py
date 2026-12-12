"""云端 Docker 终端沙箱执行器（适配服务器 3.5 GiB 可用内存约束与多用户物理隔离）。

特性：
- 按 (user_id, session_id) 挂载独立隔离目录 `.data/<user_id>/sandbox/<session_id>:/workspace:rw`
- 强加固启动参数：--network none / --user 1000:1000 / --read-only / --cap-drop ALL /
  --security-opt no-new-privileges:true / --memory 512m / --memory-swap 512m /
  --cpus 1.0 / --pids-limit 96 / --tmpfs /tmp:rw,noexec,nosuid,size=128m
- 容器池治理：全局最多 4 个并发、单用户最多 1 个活跃、空闲 10 分钟自动回收，
  启动与退出时按 `--label managed-by=myagent` 清理残留容器
- 文件库联动：自动将当前会话上传附件同步到 `/workspace/inputs/`，
  并将 `/workspace/outputs/` 中新增或更新的产物回流到 `FileStorage`
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import posixpath
import re
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from app.adapters.storage.file_storage import sanitize_filename
from app.application.ports import CommandChunkCallback, FileStorage
from app.application.request_context import record_generated_attachment
from app.domain import CommandResult, ExecutionTarget, FileAttachment

from .shell_safety import normalize_shell_name

logger = logging.getLogger(__name__)

_SAFE_SEGMENT_RE = re.compile(r"[^A-Za-z0-9_.-]+")
_MAX_IMPORT_FILE_BYTES = 20 * 1024 * 1024

DockerSubprocessFn = Callable[[list[str], float], Awaitable[tuple[int, str, str, bool]]]


def _safe_segment(raw: str, fallback: str) -> str:
    cleaned = _SAFE_SEGMENT_RE.sub("_", (raw or "").strip()).strip("._-")
    return (cleaned[:48] or fallback)


def _container_name_for(user_id: str, session_id: str) -> str:
    digest = hashlib.sha256(f"{user_id}:{session_id}".encode("utf-8")).hexdigest()[:12]
    return f"myagent-sbx-{digest}"


def _resolve_sandbox_cwd(cwd: str | None) -> str:
    """将用户/模型传入的 cwd 归一化并严格约束在容器 `/workspace` 目录内。"""
    raw = (cwd or "").strip().replace("\\", "/")
    if not raw or raw in (".", "./", "/workspace", "/workspace/"):
        return "/workspace"
    if raw.startswith("/workspace/"):
        joined = raw
    elif raw.startswith("/"):
        raise PermissionError(f"云端沙箱禁止访问 `/workspace` 以外的绝对路径：`{raw}`。")
    else:
        joined = f"/workspace/{raw}"
    normalized = posixpath.normpath(joined)
    if normalized != "/workspace" and not normalized.startswith("/workspace/"):
        raise PermissionError(f"云端沙箱工作目录越界：`{cwd}`。")
    return normalized


async def _default_run_docker(argv: list[str], timeout: float) -> tuple[int, str, str, bool]:
    """异步调用本机 docker CLI，绝不阻塞 FastAPI 事件循环。"""
    proc = await asyncio.create_subprocess_exec(
        *argv,
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        stdout_b, stderr_b = await asyncio.wait_for(proc.communicate(), timeout=timeout)
        return (
            int(proc.returncode or 0),
            stdout_b.decode("utf-8", errors="replace"),
            stderr_b.decode("utf-8", errors="replace"),
            False,
        )
    except TimeoutError:
        try:
            proc.kill()
        except ProcessLookupError:
            pass
        try:
            await asyncio.wait_for(proc.wait(), timeout=3.0)
        except Exception:  # noqa: BLE001
            pass
        return (-1, "", f"Docker 命令执行超时（>{int(timeout)}s）。", True)
    except asyncio.CancelledError:
        try:
            proc.kill()
        except ProcessLookupError:
            pass
        try:
            await asyncio.wait_for(proc.wait(), timeout=2.0)
        except Exception:  # noqa: BLE001
            pass
        raise


@dataclass
class _SandboxSlot:
    key: tuple[str, str]
    user_id: str
    session_id: str
    container_name: str
    workspace_dir: Path
    created_at: float = field(default_factory=time.monotonic)
    last_used: float = field(default_factory=time.monotonic)
    busy_count: int = 0


class DockerSandboxExecutor:
    """云端 Docker 容器池沙箱执行器。"""

    MANAGED_LABEL = "managed-by=myagent"

    def __init__(
        self,
        *,
        enabled: bool = True,
        base_dir: Path | str = Path(".data"),
        image: str = "myagent-sandbox:latest",
        memory: str = "512m",
        cpus: float = 1.0,
        pids_limit: int = 96,
        tmpfs_size: str = "128m",
        network: str = "none",
        max_containers: int = 4,
        max_per_user: int = 1,
        idle_ttl_seconds: int = 600,
        default_timeout: int = 30,
        docker_runner: DockerSubprocessFn | None = None,
    ) -> None:
        self.enabled = bool(enabled)
        self.base_dir = Path(base_dir).resolve()
        self.image = image
        self.memory = memory
        self.cpus = float(cpus)
        self.pids_limit = int(pids_limit)
        self.tmpfs_size = tmpfs_size
        self.network = network or "none"
        self.max_containers = max(1, int(max_containers))
        self.max_per_user = max(1, int(max_per_user))
        self.idle_ttl_seconds = max(30, int(idle_ttl_seconds))
        self.default_timeout = max(1, int(default_timeout))
        self._run_docker: DockerSubprocessFn = docker_runner or _default_run_docker
        self._custom_runner: bool = docker_runner is not None

        self._lock = asyncio.Lock()
        self._slots: dict[tuple[str, str], _SandboxSlot] = {}
        self._reaper_task: asyncio.Task[None] | None = None
        self._probe_cache: tuple[float, bool, str] | None = None

    def workspace_dir_for(self, user_id: str, session_id: str) -> Path:
        safe_user = _safe_segment(user_id, "default")
        safe_session = _safe_segment(session_id, "default")
        ws = (self.base_dir / safe_user / "sandbox" / safe_session).resolve()
        ws.mkdir(parents=True, exist_ok=True)
        (ws / "inputs").mkdir(parents=True, exist_ok=True)
        (ws / "outputs").mkdir(parents=True, exist_ok=True)
        return ws

    def build_run_args(self, *, container_name: str, user_id: str, session_id: str, workspace_dir: Path) -> list[str]:
        """构造强加固的 docker run 启动参数（方便审计与单元测试验证）。"""
        return [
            "docker",
            "run",
            "-d",
            "--rm",
            "--name",
            container_name,
            "--label",
            self.MANAGED_LABEL,
            "--label",
            f"myagent-user={_safe_segment(user_id, 'default')}",
            "--label",
            f"myagent-session={_safe_segment(session_id, 'default')}",
            "--network",
            self.network,
            "--user",
            "1000:1000",
            "--read-only",
            "--cap-drop",
            "ALL",
            "--security-opt",
            "no-new-privileges:true",
            "--memory",
            self.memory,
            "--memory-swap",
            self.memory,
            "--cpus",
            str(self.cpus),
            "--pids-limit",
            str(self.pids_limit),
            "--tmpfs",
            f"/tmp:rw,noexec,nosuid,size={self.tmpfs_size}",
            "-v",
            f"{workspace_dir.resolve()}:/workspace:rw",
            "-w",
            "/workspace",
            self.image,
            "sleep",
            "infinity",
        ]

    async def probe_available(self, *, force: bool = False) -> tuple[bool, str]:
        """通过 `docker info` 和镜像检查探测云端沙箱是否可用。"""
        if not self.enabled:
            return False, "服务端未启用云端 Docker 沙箱（SHELL_SANDBOX_ENABLED=false）。"

        now = time.monotonic()
        if not force and self._probe_cache is not None and (now - self._probe_cache[0]) < 15.0:
            return self._probe_cache[1], self._probe_cache[2]

        try:
            code, stdout, stderr, timed_out = await self._run_docker(
                ["docker", "info", "--format", "{{.ServerVersion}}"],
                4.0,
            )
        except FileNotFoundError:
            res = (False, "当前宿主机未安装 Docker，无法启用云端沙箱（Auto 模式不可用）。")
            self._probe_cache = (now, *res)
            return res
        except Exception as exc:  # noqa: BLE001
            res = (False, f"检测 Docker 沙箱异常：{exc}")
            self._probe_cache = (now, *res)
            return res

        if timed_out or code != 0 or not stdout.strip():
            detail = (stderr or stdout).strip()[:160]
            msg = "当前宿主机 Docker 守护进程不可用，云端沙箱与 Auto 模式已自动降级。"
            if detail:
                msg = f"{msg} ({detail})"
            self._probe_cache = (now, False, msg)
            return False, msg

        # 检查沙箱镜像是否已构建
        try:
            img_code, _, img_err, img_timeout = await self._run_docker(
                ["docker", "image", "inspect", self.image],
                4.0,
            )
        except Exception as exc:  # noqa: BLE001
            res = (False, f"检查沙箱镜像 `{self.image}` 失败：{exc}")
            self._probe_cache = (now, *res)
            return res

        if img_timeout or img_code != 0:
            detail = img_err.strip()[:140]
            msg = f"未找到沙箱镜像 `{self.image}`，请先执行 `docker build -f Dockerfile.sandbox -t {self.image} .`。"
            if detail:
                msg = f"{msg} ({detail})"
            self._probe_cache = (now, False, msg)
            return False, msg

        self._probe_cache = (now, True, "")
        return True, ""

    async def cleanup_managed_containers(self) -> int:
        """按 `--label managed-by=myagent` 清理所有历史或残留的 MyAgent 沙箱容器。"""
        if not self.enabled:
            return 0
        try:
            code, stdout, _, timed_out = await self._run_docker(
                ["docker", "ps", "-aq", "--filter", f"label={self.MANAGED_LABEL}"],
                5.0,
            )
        except Exception:  # noqa: BLE001
            return 0
        if timed_out or code != 0:
            return 0
        ids = [line.strip() for line in stdout.splitlines() if line.strip()]
        if not ids:
            return 0
        try:
            await self._run_docker(["docker", "rm", "-f", *ids], 10.0)
        except Exception as exc:  # noqa: BLE001
            logger.warning("[DockerSandbox] 清理残留容器异常: %s", exc)
        return len(ids)

    async def startup(self) -> None:
        """FastAPI lifespan 启动时清理遗留容器并开启空闲容器后台回收协程。"""
        if not self.enabled:
            return
        available, reason = await self.probe_available(force=True)
        if available:
            cleaned = await self.cleanup_managed_containers()
            if cleaned:
                logger.info("[DockerSandbox] 启动时已清理 %d 个残留沙箱容器。", cleaned)
            if self._reaper_task is None or self._reaper_task.done():
                self._reaper_task = asyncio.create_task(self._reaper_loop(), name="myagent-sandbox-reaper")
        else:
            logger.info("[DockerSandbox] 探测未就绪，自动降级: %s", reason)

    async def shutdown(self) -> None:
        """FastAPI lifespan 关闭时停止回收任务并清理全部托管沙箱容器。"""
        if self._reaper_task is not None and not self._reaper_task.done():
            self._reaper_task.cancel()
            try:
                await self._reaper_task
            except asyncio.CancelledError:
                pass
        self._reaper_task = None
        async with self._lock:
            self._slots.clear()
        await self.cleanup_managed_containers()

    async def _reaper_loop(self) -> None:
        while True:
            await asyncio.sleep(min(60, max(10, self.idle_ttl_seconds // 4)))
            try:
                await self.reap_idle_containers()
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                logger.warning("[DockerSandbox] 空闲容器回收异常: %s", exc)

    async def reap_idle_containers(self, *, now: float | None = None) -> list[str]:
        """回收空闲超过 idle_ttl_seconds 的非执行中容器。"""
        ts = time.monotonic() if now is None else now
        to_remove: list[_SandboxSlot] = []
        async with self._lock:
            for key, slot in list(self._slots.items()):
                if slot.busy_count == 0 and (ts - slot.last_used) >= self.idle_ttl_seconds:
                    to_remove.append(slot)
                    del self._slots[key]
        removed: list[str] = []
        for slot in to_remove:
            await self._remove_container(slot.container_name)
            removed.append(slot.container_name)
        return removed

    async def _remove_container(self, container_name: str) -> None:
        try:
            await self._run_docker(["docker", "rm", "-f", container_name], 8.0)
        except Exception as exc:  # noqa: BLE001
            logger.warning("[DockerSandbox] 删除容器 %s 异常: %s", container_name, exc)

    async def _acquire_slot(self, *, user_id: str, session_id: str) -> _SandboxSlot:
        key = (user_id, session_id)
        evict_names: list[str] = []

        async with self._lock:
            existing = self._slots.get(key)
            if existing is not None:
                existing.last_used = time.monotonic()
                existing.busy_count += 1
                return existing

            # 1. 先检查单用户并发上限（淘汰该用户最久未用的空闲容器）
            user_slots = [s for s in self._slots.values() if s.user_id == user_id]
            if len(user_slots) >= self.max_per_user:
                idle_user_slots = sorted(
                    (s for s in user_slots if s.busy_count == 0),
                    key=lambda s: s.last_used,
                )
                if not idle_user_slots:
                    raise RuntimeError(
                        f"当前账号已有 {len(user_slots)} 个沙箱容器正在执行命令（单用户上限 {self.max_per_user}），请稍后重试。"
                    )
                victim = idle_user_slots[0]
                del self._slots[victim.key]
                evict_names.append(victim.container_name)

            # 2. 再检查全局并发上限（淘汰全局最久未用的空闲容器）
            while len(self._slots) >= self.max_containers:
                idle_global = sorted(
                    (s for s in self._slots.values() if s.busy_count == 0),
                    key=lambda s: s.last_used,
                )
                if not idle_global:
                    raise RuntimeError(
                        f"云端沙箱并发已满（全局上限 {self.max_containers} 个容器），请稍后再试。"
                    )
                victim = idle_global[0]
                del self._slots[victim.key]
                evict_names.append(victim.container_name)

            workspace_dir = self.workspace_dir_for(user_id, session_id)
            container_name = _container_name_for(user_id, session_id)
            slot = _SandboxSlot(
                key=key,
                user_id=user_id,
                session_id=session_id,
                container_name=container_name,
                workspace_dir=workspace_dir,
                busy_count=1,
            )
            self._slots[key] = slot

        for old_name in evict_names:
            await self._remove_container(old_name)

        # 启动前先保险清理同名容器，避免名称冲突
        await self._remove_container(slot.container_name)
        run_args = self.build_run_args(
            container_name=slot.container_name,
            user_id=user_id,
            session_id=session_id,
            workspace_dir=slot.workspace_dir,
        )
        code, stdout, stderr, timed_out = await self._run_docker(run_args, 15.0)
        if timed_out or code != 0:
            async with self._lock:
                self._slots.pop(key, None)
            detail = (stderr or stdout).strip() or "未知错误"
            raise RuntimeError(f"启动云端沙箱容器失败：{detail}")

        return slot

    async def _release_slot(self, slot: _SandboxSlot) -> None:
        async with self._lock:
            slot.busy_count = max(0, slot.busy_count - 1)
            slot.last_used = time.monotonic()

    async def _sync_inputs(
        self,
        *,
        workspace_dir: Path,
        user_id: str,
        file_storage: FileStorage | None,
        session_artifacts: list[FileAttachment] | None,
    ) -> None:
        """将会话上传文件同步到 `/workspace/inputs/`，方便沙箱内脚本直接分析。"""
        if file_storage is None or not session_artifacts:
            return
        inputs_dir = workspace_dir / "inputs"
        inputs_dir.mkdir(parents=True, exist_ok=True)
        seen_names: set[str] = set()
        for att in reversed(session_artifacts):
            clean_name = sanitize_filename(att.filename)
            if not clean_name or clean_name in seen_names:
                continue
            seen_names.add(clean_name)
            target_path = inputs_dir / clean_name
            if target_path.exists() and target_path.stat().st_size == att.size:
                continue
            loaded = await file_storage.read_bytes(att.id, user_id=user_id)
            if loaded is None:
                continue
            _, raw = loaded
            target_path.write_bytes(raw)

    def _snapshot_outputs(self, workspace_dir: Path) -> dict[str, tuple[int, int]]:
        outputs_dir = workspace_dir / "outputs"
        if not outputs_dir.exists():
            return {}
        snap: dict[str, tuple[int, int]] = {}
        for path in outputs_dir.rglob("*"):
            if path.is_file():
                try:
                    st = path.stat()
                    rel = path.relative_to(outputs_dir).as_posix()
                    snap[rel] = (st.st_mtime_ns, st.st_size)
                except OSError:
                    continue
        return snap

    async def _import_new_outputs(
        self,
        *,
        workspace_dir: Path,
        before_snap: dict[str, tuple[int, int]],
        user_id: str,
        file_storage: FileStorage | None,
    ) -> list[dict[str, Any]]:
        """将 `/workspace/outputs/` 中新增或更新的产物自动导入 FileStorage 并挂到本轮附件。"""
        if file_storage is None:
            return []
        outputs_dir = workspace_dir / "outputs"
        if not outputs_dir.exists():
            return []

        imported: list[dict[str, Any]] = []
        for path in sorted(outputs_dir.rglob("*")):
            if not path.is_file() or path.is_symlink():
                continue
            try:
                st = path.stat()
                rel = path.relative_to(outputs_dir).as_posix()
            except OSError:
                continue
            if before_snap.get(rel) == (st.st_mtime_ns, st.st_size):
                continue
            if st.st_size <= 0 or st.st_size > _MAX_IMPORT_FILE_BYTES:
                continue
            raw = path.read_bytes()
            clean_name = sanitize_filename(path.name)
            att = await file_storage.save_bytes(
                user_id=user_id,
                filename=clean_name,
                content=raw,
                kind_override="generated",
            )
            record_generated_attachment(att)
            imported.append(
                {
                    "file_id": att.id,
                    "filename": att.filename,
                    "size": att.size,
                    "download_url": f"/api/files/{att.id}",
                }
            )
        return imported

    async def _stream_docker_exec(
        self,
        argv: list[str],
        *,
        timeout: float,
        on_chunk: CommandChunkCallback | None = None,
        cancel_event: asyncio.Event | None = None,
    ) -> tuple[int, str, str, bool, bool]:
        """流式执行 `docker exec`，支持实时分片输出与用户单命令终止。"""
        if self._custom_runner:
            code, stdout, stderr, timed_out = await self._run_docker(argv, timeout)
            if on_chunk is not None:
                if stdout:
                    await on_chunk("stdout", stdout)
                if stderr:
                    await on_chunk("stderr", stderr)
            return code, stdout, stderr, timed_out, False

        proc = await asyncio.create_subprocess_exec(
            *argv,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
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
                    text = chunk.decode("utf-8", errors="replace")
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
            done, pending = await asyncio.wait(waiters, timeout=timeout, return_when=asyncio.FIRST_COMPLETED)
            if not done:
                timed_out = True
                try:
                    proc.kill()
                except ProcessLookupError:
                    pass
            elif cancel_waiter is not None and cancel_waiter in done and not wait_task.done():
                terminated_by_user = True
                try:
                    proc.kill()
                except ProcessLookupError:
                    pass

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
            try:
                proc.kill()
            except ProcessLookupError:
                pass
            pump_task.cancel()
            raise

        stdout_text = b"".join(out_chunks).decode("utf-8", errors="replace")
        stderr_text = b"".join(err_chunks).decode("utf-8", errors="replace")
        if timed_out:
            note = f"Docker 命令执行超时（>{int(timeout)}s）。"
            stderr_text = f"{stderr_text}\n{note}".strip() if stderr_text else note
        elif terminated_by_user:
            note = "云端沙箱命令已被用户手动终止。"
            stderr_text = f"{stderr_text}\n{note}".strip() if stderr_text else note
        code = -1 if (timed_out or terminated_by_user) else int(proc.returncode or 0)
        return code, stdout_text, stderr_text, timed_out, terminated_by_user

    async def execute(
        self,
        command: str,
        *,
        user_id: str,
        session_id: str,
        cwd: str | None = None,
        shell: str = "auto",
        timeout: int | None = None,
        on_chunk: CommandChunkCallback | None = None,
        cancel_event: asyncio.Event | None = None,
        file_storage: FileStorage | None = None,
        session_artifacts: list[FileAttachment] | None = None,
    ) -> CommandResult:
        available, reason = await self.probe_available()
        if not available:
            raise RuntimeError(reason)

        norm_shell = normalize_shell_name(shell)
        if norm_shell == "auto":
            sandbox_shell = "bash"
        elif norm_shell in ("bash", "sh"):
            sandbox_shell = norm_shell
        else:
            raise ValueError(f"云端 Linux Docker 沙箱仅支持 `bash` 或 `sh`，不支持 `{shell}`。")

        container_cwd = _resolve_sandbox_cwd(cwd)
        effective_timeout = max(1, int(timeout or self.default_timeout))
        slot = await self._acquire_slot(user_id=user_id, session_id=session_id)
        try:
            await self._sync_inputs(
                workspace_dir=slot.workspace_dir,
                user_id=user_id,
                file_storage=file_storage,
                session_artifacts=session_artifacts,
            )
            before_outputs = self._snapshot_outputs(slot.workspace_dir)

            exec_argv = [
                "docker",
                "exec",
                "-i",
                "-w",
                container_cwd,
                slot.container_name,
                sandbox_shell,
                "-lc",
                command,
            ]
            started = time.perf_counter()
            code, stdout, stderr, timed_out, terminated_by_user = await self._stream_docker_exec(
                exec_argv,
                timeout=float(effective_timeout),
                on_chunk=on_chunk,
                cancel_event=cancel_event,
            )
            duration_ms = int((time.perf_counter() - started) * 1000)

            # 超时或用户手动终止时销毁容器，确保容器内无残留失控子进程
            if timed_out or terminated_by_user:
                async with self._lock:
                    self._slots.pop(slot.key, None)
                await self._remove_container(slot.container_name)

            imported = await self._import_new_outputs(
                workspace_dir=slot.workspace_dir,
                before_snap=before_outputs,
                user_id=user_id,
                file_storage=file_storage,
            )
            return CommandResult(
                exit_code=code,
                stdout=stdout,
                stderr=stderr,
                cwd=container_cwd,
                duration_ms=duration_ms,
                target=ExecutionTarget.CLOUD.value,
                timed_out=timed_out,
                terminated_by_user=terminated_by_user,
                imported_files=imported,
            )
        except asyncio.CancelledError:
            async with self._lock:
                self._slots.pop(slot.key, None)
            await self._remove_container(slot.container_name)
            raise
        finally:
            await self._release_slot(slot)
