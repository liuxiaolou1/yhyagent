"""命令执行路由器（CompositeCommandExecutor）与领域工具封装（RunCommandTool）。

统一实现应用层 CommandExecutor 端口，支持：
- 按 session.execution_target 路由至 `cloud`（Docker 沙箱 / 管理员宿主机回退）或 `local`（本地反向隧道 Runner）；
- 多 Shell 参数透传与动态环境上下文说明生成（供 AgentService 注入系统提示词）；
- 实时流式输出（SSE `event: tool_output`）与单命令终止（`cancel_command`）；
- 输出脱敏、8000 字截断与完整日志落盘 `FileStorage`。
"""

from __future__ import annotations

import asyncio
import json
import platform
import time
import uuid
from collections.abc import Awaitable, Callable
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from app.application.ports import CommandChunkCallback, CommandExecutor, FileStorage
from app.application.request_context import (
    current_approval_emitter,
    current_execution_target,
    current_session_artifacts,
    current_session_id,
    is_current_user_admin,
    resolve_active_user_id,
)
from app.config import Settings
from app.domain import (
    CommandPermissionMode,
    CommandResult,
    ExecutionTarget,
    FileAttachment,
    Tool,
    ToolRiskLevel,
    ToolSpec,
)

from .docker_sandbox import DockerSandboxExecutor
from .host_executor import HostCommandExecutor
from .runner_tunnel import RemoteLocalExecutor, RunnerRegistry
from .shell_safety import (
    check_catastrophic_command,
    normalize_shell_name,
    redact_secrets,
    truncate_command_output,
)


class CompositeCommandExecutor:
    """实现 application.ports.CommandExecutor 端口的组合执行器。"""

    def __init__(
        self,
        *,
        enabled: bool = True,
        sandbox: DockerSandboxExecutor | None = None,
        local_executor: RemoteLocalExecutor | None = None,
        host_executor: HostCommandExecutor | None = None,
        runner_registry: RunnerRegistry | None = None,
    ) -> None:
        self.enabled = bool(enabled)
        self.sandbox = sandbox
        self.runner_registry = runner_registry or (local_executor.registry if local_executor is not None else RunnerRegistry())
        self.local_executor = local_executor or RemoteLocalExecutor(self.runner_registry, enabled=True)
        self.host_executor = host_executor or HostCommandExecutor(enabled=False)
        # request_id -> (user_id, cancel_coroutine)
        self._active_commands: dict[str, tuple[str, Callable[[], Awaitable[None]]]] = {}

    @classmethod
    def from_settings(
        cls,
        settings: Settings,
        *,
        data_dir: Path | str = Path(".data"),
        runner_registry: RunnerRegistry | None = None,
    ) -> CompositeCommandExecutor:
        sh = settings.shell
        token_store = Path(data_dir) / "_runner_tokens.json"
        registry = runner_registry or RunnerRegistry(
            token_ttl_seconds=sh.runner_token_ttl_seconds,
            store_path=token_store,
        )
        sandbox = DockerSandboxExecutor(
            enabled=sh.enabled and sh.sandbox_enabled,
            base_dir=data_dir,
            image=sh.sandbox_image,
            memory=sh.sandbox_memory,
            cpus=sh.sandbox_cpus,
            pids_limit=sh.sandbox_pids_limit,
            tmpfs_size=sh.sandbox_tmpfs_size,
            network=sh.sandbox_network,
            max_containers=sh.sandbox_max_containers,
            max_per_user=sh.sandbox_max_per_user,
            idle_ttl_seconds=sh.sandbox_idle_ttl_seconds,
            default_timeout=sh.timeout_seconds,
        )
        local_exec = RemoteLocalExecutor(
            registry,
            enabled=sh.enabled and sh.local_runner_enabled,
            default_timeout=sh.timeout_seconds,
        )
        host_exec = HostCommandExecutor(
            enabled=sh.enabled and sh.host_enabled,
            allowed_roots=sh.host_allowed_roots,
            default_timeout=sh.timeout_seconds,
        )
        return cls(
            enabled=sh.enabled,
            sandbox=sandbox,
            local_executor=local_exec,
            host_executor=host_exec,
            runner_registry=registry,
        )

    async def startup(self) -> None:
        if self.sandbox is not None:
            await self.sandbox.startup()

    async def shutdown(self) -> None:
        if self.sandbox is not None:
            await self.sandbox.shutdown()
        await self.runner_registry.shutdown()

    async def is_cloud_sandbox_available(self, *, force: bool = False) -> bool:
        if not self.enabled or self.sandbox is None:
            return False
        ok, _ = await self.sandbox.probe_available(force=force)
        return ok

    async def cancel_command(self, request_id: str, *, user_id: str) -> bool:
        """终止当前用户正在执行的单条命令（严格校验 user_id 归属）。"""
        clean_uid = (user_id or "default").strip() or "default"
        entry = self._active_commands.get(request_id)
        if entry is None or entry[0] != clean_uid:
            return False
        await entry[1]()
        return True

    async def describe_session_environment(
        self,
        *,
        user_id: str,
        target: ExecutionTarget,
        is_admin: bool,
    ) -> str:
        """生成动态执行环境说明，注入系统指令，避免模型写错跨平台 Shell 语法。"""
        if not self.enabled:
            return ""
        if target == ExecutionTarget.LOCAL:
            st = self.runner_registry.status_for_user(user_id)
            if not st.get("connected"):
                return (
                    "目标环境=local（本地电脑） | 状态=未连接本地 Runner。"
                    "如需在本地执行命令，请提示用户先点击左下角「本会话环境与权限」生成连接命令并启动 myagent_runner.py。"
                )
            os_label = st.get("os") or "未知系统"
            shells = st.get("shells") or []
            default_shell = st.get("default_shell") or "auto"
            shell_ver = st.get("shell_version") or default_shell
            root_dir = st.get("allowed_root") or ""
            shells_str = ",".join(shells) if shells else default_shell
            hints: list[str] = []
            if default_shell == "powershell" and "5." in shell_ver:
                hints.append(
                    "注意：当前默认终端为 Windows PowerShell 5.1，不支持 `&&` 连接符（请改用 `;` 或换行）；"
                    "如需运行 `.bat` 脚本或 CMD 语法，可传入参数 `shell=\"cmd\"`。"
                )
            elif default_shell == "pwsh":
                hints.append("当前默认终端为 PowerShell 7+ (`pwsh`)；如需运行 `.bat` 或 CMD 语法可传入 `shell=\"cmd\"`。")
            elif default_shell == "cmd":
                hints.append("当前默认终端为 Windows CMD；如需 PowerShell 脚本可传入 `shell=\"powershell\"`。")
            elif default_shell in ("bash", "sh"):
                hints.append("当前为类 Unix Shell，请使用标准 POSIX/Bash 语法。")
            hint_line = f"\n{''.join(hints)}" if hints else ""
            return (
                f"目标环境=local | 主机={st.get('hostname') or 'local'} | OS={os_label} | "
                f"默认Shell={default_shell} ({shell_ver}) | 可用Shell={shells_str} | 允许根目录={root_dir}"
                f"{hint_line}"
            )

        # target == ExecutionTarget.CLOUD
        sandbox_ok = await self.is_cloud_sandbox_available()
        if sandbox_ok:
            return (
                "目标环境=cloud (Docker 隔离沙箱) | OS=Linux (Debian / Python 3.13) | "
                "默认Shell=bash | 可用Shell=bash,sh | 工作目录=/workspace\n"
                "注意：云端沙箱默认禁用外网；会话上传文件位于 `/workspace/inputs/`，"
                "将生成文件写入 `/workspace/outputs/` 将自动回流至附件列表；请使用 Linux Bash 语法（不要传 `shell=\"powershell\"` 或 `shell=\"cmd\"`）。"
            )
        if self.host_executor.enabled and is_admin:
            info = self.host_executor.shell_info
            os_label = f"{platform.system()} {platform.release()}".strip()
            roots = ", ".join(str(r) for r in self.host_executor.allowed_roots)
            return (
                f"目标环境=cloud (管理员宿主机回退) | OS={os_label} | "
                f"默认Shell={info['default_shell']} ({info['shell_version']}) | "
                f"可用Shell={','.join(info['shells'])} | 允许目录={roots}"
            )
        return "目标环境=cloud | 状态=云端 Docker 沙箱当前不可用，且宿主机执行已关闭。"

    async def probe_capabilities(self, *, user_id: str, is_admin: bool) -> dict[str, Any]:
        """向前端下发当前用户可用的执行环境、权限模式及不可用原因提示。"""
        if not self.enabled:
            return {
                "enabled": False,
                "default_target": ExecutionTarget.CLOUD.value,
                "default_mode": CommandPermissionMode.REQUEST_REVIEW.value,
                "targets": {
                    "cloud": {
                        "available": False,
                        "sandbox_available": False,
                        "host_fallback": False,
                        "label": "云环境 (Docker 沙箱)",
                        "reason": "服务端已关闭命令执行功能（SHELL_TOOL_ENABLED=false）。",
                    },
                    "local": {
                        "available": False,
                        "connected": False,
                        "hostname": "",
                        "os": "",
                        "allowed_root": "",
                        "shells": [],
                        "default_shell": "",
                        "shell_version": "",
                        "label": "本地环境",
                        "reason": "服务端已关闭命令执行功能。",
                    },
                },
                "modes_by_target": {
                    "cloud": {
                        "request_review": {"available": False, "default": True, "reason": "命令执行未启用。"},
                        "auto": {"available": False, "reason": "命令执行未启用。"},
                        "turbo": {"available": False, "reason": "命令执行未启用。"},
                    },
                    "local": {
                        "request_review": {"available": False, "default": True, "reason": "命令执行未启用。"},
                        "auto": {"available": False, "reason": "命令执行未启用。"},
                        "turbo": {"available": False, "reason": "命令执行未启用。"},
                    },
                },
                "notice": "服务端当前未启用命令行工具。",
            }

        sandbox_ok = False
        sandbox_reason = "服务端未启用云端 Docker 沙箱。"
        if self.sandbox is not None:
            sandbox_ok, sandbox_reason = await self.sandbox.probe_available()

        host_fallback = bool((not sandbox_ok) and self.host_executor.enabled and is_admin)
        cloud_available = sandbox_ok or host_fallback
        cloud_reason = ""
        if not cloud_available:
            cloud_reason = sandbox_reason or "当前宿主机未启用 Docker 沙箱，且宿主机执行已关闭。"
        elif host_fallback:
            cloud_reason = f"{sandbox_reason} 当前管理员已开启宿主机受限回退。"

        runner_status = self.runner_registry.status_for_user(user_id)
        local_enabled = bool(self.local_executor.enabled)
        local_connected = bool(local_enabled and runner_status.get("connected"))
        local_reason = ""
        if not local_enabled:
            local_reason = "服务端未启用本地反向隧道 Runner。"
        elif not local_connected:
            local_reason = "未连接本地电脑，请点击「生成本地连接命令」并在本机启动 myagent_runner.py。"

        cloud_modes = {
            "request_review": {
                "available": cloud_available,
                "default": True,
                "reason": "" if cloud_available else cloud_reason,
            },
            "auto": {
                "available": sandbox_ok,
                "reason": "" if sandbox_ok else (sandbox_reason or "Auto 模式需要终端沙箱，当前宿主机不可用。"),
            },
            "turbo": {
                "available": cloud_available,
                "reason": "" if cloud_available else cloud_reason,
            },
        }
        local_modes = {
            "request_review": {
                "available": local_connected,
                "default": True,
                "reason": "" if local_connected else local_reason,
            },
            "auto": {
                "available": local_connected,
                "readonly_only": True,
                "reason": (
                    "本地无终端沙箱：Auto 模式仅自动放行安全只读命令，其余仍需人工审批。"
                    if local_connected
                    else local_reason
                ),
            },
            "turbo": {
                "available": local_connected,
                "reason": "" if local_connected else local_reason,
            },
        }

        notices: list[str] = []
        if not sandbox_ok:
            notices.append(sandbox_reason or "Auto 模式需要终端沙箱，当前宿主机未启用 Docker 沙箱。")
        if local_enabled and not local_connected:
            notices.append("本地环境需先在本机运行连接命令后方可切换。")

        return {
            "enabled": True,
            "default_target": ExecutionTarget.CLOUD.value,
            "default_mode": CommandPermissionMode.REQUEST_REVIEW.value,
            "sandbox_available": sandbox_ok,
            "host_fallback_enabled": host_fallback,
            "targets": {
                "cloud": {
                    "available": cloud_available,
                    "sandbox_available": sandbox_ok,
                    "host_fallback": host_fallback,
                    "shells": ["bash", "sh"] if sandbox_ok else (self.host_executor.shell_info["shells"] if host_fallback else []),
                    "default_shell": "bash" if sandbox_ok else (self.host_executor.shell_info["default_shell"] if host_fallback else ""),
                    "label": "云环境 (Docker 沙箱)" if sandbox_ok else ("云环境 (宿主机回退)" if host_fallback else "云环境 (Docker 沙箱)"),
                    "reason": cloud_reason,
                },
                "local": {
                    "available": local_enabled,
                    "connected": local_connected,
                    "hostname": runner_status.get("hostname", ""),
                    "os": runner_status.get("os", ""),
                    "allowed_root": runner_status.get("allowed_root", ""),
                    "shells": runner_status.get("shells", []),
                    "default_shell": runner_status.get("default_shell", ""),
                    "shell_version": runner_status.get("shell_version", ""),
                    "connected_at": runner_status.get("connected_at"),
                    "label": "本地环境",
                    "reason": local_reason,
                },
            },
            "modes_by_target": {
                "cloud": cloud_modes,
                "local": local_modes,
            },
            "notice": " ".join(notices).strip(),
        }

    async def execute(
        self,
        command: str,
        *,
        user_id: str,
        session_id: str,
        target: ExecutionTarget,
        cwd: str | None = None,
        shell: str = "auto",
        timeout: int = 30,
        is_admin: bool = False,
        request_id: str | None = None,
        on_chunk: CommandChunkCallback | None = None,
        file_storage: FileStorage | None = None,
        session_artifacts: list[FileAttachment] | None = None,
    ) -> CommandResult:
        if not self.enabled:
            raise RuntimeError("服务端已关闭命令执行工具（SHELL_TOOL_ENABLED=false）。")

        clean_uid = (user_id or "default").strip() or "default"
        req_id = (request_id or "").strip() or f"cmd_{uuid.uuid4().hex[:12]}"

        if target == ExecutionTarget.LOCAL:
            async def _cancel_local() -> None:
                await self.runner_registry.cancel_request(req_id, user_id=clean_uid)

            self._active_commands[req_id] = (clean_uid, _cancel_local)
            try:
                return await self.local_executor.execute(
                    command,
                    user_id=clean_uid,
                    cwd=cwd,
                    shell=shell,
                    timeout=timeout,
                    request_id=req_id,
                    on_chunk=on_chunk,
                )
            finally:
                self._active_commands.pop(req_id, None)

        # target == ExecutionTarget.CLOUD
        sandbox_ok = False
        sandbox_reason = "云端 Docker 沙箱未配置。"
        if self.sandbox is not None:
            sandbox_ok, sandbox_reason = await self.sandbox.probe_available()

        if sandbox_ok and self.sandbox is not None:
            cancel_evt = asyncio.Event()

            async def _cancel_sandbox() -> None:
                cancel_evt.set()

            self._active_commands[req_id] = (clean_uid, _cancel_sandbox)
            try:
                return await self.sandbox.execute(
                    command,
                    user_id=clean_uid,
                    session_id=session_id,
                    cwd=cwd,
                    shell=shell,
                    timeout=timeout,
                    on_chunk=on_chunk,
                    cancel_event=cancel_evt,
                    file_storage=file_storage,
                    session_artifacts=session_artifacts,
                )
            finally:
                self._active_commands.pop(req_id, None)

        if self.host_executor.enabled and is_admin:
            cancel_evt = asyncio.Event()

            async def _cancel_host() -> None:
                cancel_evt.set()

            self._active_commands[req_id] = (clean_uid, _cancel_host)
            try:
                return await self.host_executor.execute(
                    command,
                    cwd=cwd,
                    shell=shell,
                    timeout=timeout,
                    is_admin=is_admin,
                    on_chunk=on_chunk,
                    cancel_event=cancel_evt,
                )
            finally:
                self._active_commands.pop(req_id, None)

        raise RuntimeError(
            sandbox_reason
            or "当前服务器未启用 Docker 沙箱，且宿主机执行已关闭。请构建沙箱镜像或切换至已连接的本地 Runner。"
        )


class RunCommandTool(Tool):
    """领域命令行执行工具：支持多 Shell、实时流式终端输出、单命令取消与大输出转存。"""

    def __init__(
        self,
        executor: CommandExecutor,
        *,
        file_storage: FileStorage | None = None,
        user_id: str = "default",
        default_timeout: int = 30,
        max_timeout: int = 120,
        max_output_chars: int = 8000,
        admin_only: bool = False,
    ) -> None:
        self._executor = executor
        self._file_storage = file_storage
        self._user_id = user_id
        self._default_timeout = max(1, int(default_timeout))
        self._max_timeout = max(self._default_timeout, int(max_timeout))
        self._max_output_chars = max(500, int(max_output_chars))
        self.admin_only = bool(admin_only)

    @property
    def spec(self) -> ToolSpec:
        return ToolSpec(
            name="run_command",
            description=(
                "在当前会话选定的工作环境（云端隔离 Docker 沙箱或用户已连接的本地电脑 Runner）中执行单条非交互命令行命令，"
                "支持实时流式输出，返回退出码、工作目录、标准输出、错误输出和耗时。严禁启动会一直阻塞的前台服务；"
                "可按需指定 `shell`（默认 `auto` 自动采用目标环境默认终端；云端 Linux 沙箱仅支持 `bash`/`sh`；"
                "Windows 本地环境支持 `powershell`/`pwsh`/`cmd`）。"
            ),
            parameters={
                "type": "object",
                "properties": {
                    "command": {
                        "type": "string",
                        "description": "要执行的单条非交互命令行命令（如 `python3 -c \"print(1+1)\"`、`ls -la`、`pytest`）",
                    },
                    "cwd": {
                        "type": "string",
                        "description": "可选工作目录（云端沙箱内限定 `/workspace` 子路径；本地环境限定在用户授权根目录内）",
                    },
                    "shell": {
                        "type": "string",
                        "enum": ["auto", "powershell", "pwsh", "cmd", "bash", "sh"],
                        "description": "可选终端类型（默认 auto 自动匹配目标环境默认 Shell；云端沙箱仅支持 bash/sh）",
                        "default": "auto",
                    },
                    "timeout": {
                        "type": "integer",
                        "description": f"可选超时秒数（1-{self._max_timeout}，默认 {self._default_timeout}）",
                        "default": self._default_timeout,
                    },
                },
                "required": ["command"],
            },
            risk_level=ToolRiskLevel.DANGEROUS,
        )

    async def execute(self, arguments: dict[str, Any]) -> str:
        command = str(arguments.get("command") or "").strip()
        if not command:
            raise ValueError("command 不能为空")
        cwd_raw = arguments.get("cwd")
        cwd = str(cwd_raw).strip() if cwd_raw is not None and str(cwd_raw).strip() else None
        shell = normalize_shell_name(str(arguments.get("shell") or "auto"))
        raw_timeout = arguments.get("timeout", self._default_timeout)
        try:
            timeout = max(1, min(int(raw_timeout or self._default_timeout), self._max_timeout))
        except (TypeError, ValueError):
            timeout = self._default_timeout

        user_id = resolve_active_user_id(self._user_id)
        session_id = current_session_id.get() or "default"
        target = current_execution_target.get()
        is_admin = is_current_user_admin()
        session_artifacts = current_session_artifacts.get()
        emitter = current_approval_emitter.get()

        # 纵深防御：灾难级命令硬拦截
        is_sandbox = False
        if target == ExecutionTarget.CLOUD:
            checker = getattr(self._executor, "is_cloud_sandbox_available", None)
            if callable(checker):
                is_sandbox = bool(await checker())
        hard_block = check_catastrophic_command(command, is_sandbox=is_sandbox)
        if hard_block is not None:
            raise PermissionError(hard_block)

        request_id = f"cmd_{uuid.uuid4().hex[:10]}"

        async def _emit_chunk(stream_name: str, chunk: str) -> None:
            if emitter is None or not chunk:
                return
            await emitter(
                {
                    "event": "tool_output",
                    "data": {
                        "request_id": request_id,
                        "phase": "chunk",
                        "command": command,
                        "target": target.value,
                        "shell": shell,
                        "stream": stream_name,
                        "chunk": redact_secrets(chunk),
                    },
                }
            )

        if emitter is not None:
            await emitter(
                {
                    "event": "tool_output",
                    "data": {
                        "request_id": request_id,
                        "phase": "start",
                        "command": command,
                        "cwd": cwd or "",
                        "target": target.value,
                        "shell": shell,
                    },
                }
            )

        try:
            res = await self._executor.execute(
                command,
                user_id=user_id,
                session_id=session_id,
                target=target,
                cwd=cwd,
                shell=shell,
                timeout=timeout,
                is_admin=is_admin,
                request_id=request_id,
                on_chunk=_emit_chunk if emitter is not None else None,
                file_storage=self._file_storage,
                session_artifacts=list(session_artifacts) if isinstance(session_artifacts, list) else None,
            )
        except BaseException:
            if emitter is not None:
                try:
                    await emitter(
                        {
                            "event": "tool_output",
                            "data": {
                                "request_id": request_id,
                                "phase": "end",
                                "command": command,
                                "target": target.value,
                                "exit_code": -1,
                                "duration_ms": 0,
                                "timed_out": False,
                                "terminated_by_user": False,
                                "error": True,
                            },
                        }
                    )
                except Exception:  # noqa: BLE001
                    pass
            raise

        if emitter is not None:
            await emitter(
                {
                    "event": "tool_output",
                    "data": {
                        "request_id": request_id,
                        "phase": "end",
                        "command": command,
                        "target": res.target,
                        "cwd": res.cwd,
                        "exit_code": res.exit_code,
                        "duration_ms": res.duration_ms,
                        "timed_out": res.timed_out,
                        "terminated_by_user": res.terminated_by_user,
                    },
                }
            )

        # 输出脱敏（所有模式强制生效）
        safe_stdout = redact_secrets(res.stdout)
        safe_stderr = redact_secrets(res.stderr)

        full_output_file_id = ""
        truncated = False
        if len(safe_stdout) + len(safe_stderr) > self._max_output_chars:
            if self._file_storage is not None:
                stamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
                full_log = (
                    f"$ {command}\n"
                    f"target={res.target} | shell={shell} | cwd={res.cwd} | exit_code={res.exit_code} | duration_ms={res.duration_ms}\n"
                    f"\n--- STDOUT ---\n{safe_stdout}\n"
                    f"\n--- STDERR ---\n{safe_stderr}\n"
                )
                saved = await self._file_storage.save_bytes(
                    user_id=user_id,
                    filename=f"cmd_output_{stamp}_{int(time.time() * 1000) % 1000:03d}.txt",
                    content=full_log.encode("utf-8"),
                    mime_type="text/plain",
                    kind_override="generated",
                )
                full_output_file_id = saved.id
            safe_stdout, safe_stderr, truncated = truncate_command_output(
                safe_stdout,
                safe_stderr,
                max_chars=self._max_output_chars,
            )

        payload: dict[str, Any] = {
            "request_id": request_id,
            "exit_code": res.exit_code,
            "target": res.target,
            "shell": shell,
            "cwd": res.cwd,
            "duration_ms": res.duration_ms,
            "timed_out": res.timed_out,
            "terminated_by_user": res.terminated_by_user,
            "stdout": safe_stdout,
            "stderr": safe_stderr,
            "truncated": truncated,
        }
        if full_output_file_id:
            payload["full_output_file_id"] = full_output_file_id
            payload["full_output_hint"] = (
                f"完整输出已保存至文件 `{full_output_file_id}`，如需查看省略部分请调用 "
                f"`read_uploaded_file(file_id=\"{full_output_file_id}\")`。"
            )
        if res.imported_files:
            payload["imported_files"] = res.imported_files
        return json.dumps(payload, ensure_ascii=False)
