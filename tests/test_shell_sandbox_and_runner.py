"""云端 Docker 沙箱、本地反向隧道 Runner、会话级权限模式与 Web 审批闭环综合测试。"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import tempfile
import unittest
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient

from app.adapters.review import ApprovalBroker, WebToolReviewer
from app.adapters.storage import InMemoryFileStorage, InMemorySessionStore, InMemorySideChatStore
from app.adapters.tools import (
    CompositeCommandExecutor,
    DockerSandboxExecutor,
    HostCommandExecutor,
    ReadUploadedFileTool,
    RemoteLocalExecutor,
    RunCommandTool,
    RunnerRegistry,
    build_sanitized_env,
    build_shell_argv,
    check_catastrophic_command,
    decode_shell_output,
    encode_powershell_command,
    extract_command_prefix,
    is_safe_readonly_command,
    matches_allowed_prefixes,
    redact_secrets,
    resolve_confined_cwd,
)
from app.adapters.tools.shell_safety import _tokenize_command
from app.adapters.auth import InMemoryAuthStore, InMemoryEmailSender
from app.application import AuthService
from app.adapters.web.server import create_app
from app.application import (
    AgentService,
    current_approval_emitter,
    current_execution_target,
    current_is_admin,
    current_session_artifacts,
    current_session_id,
    current_user_id,
)
from app.domain import (
    AgentContext,
    ApprovalAction,
    CommandPermissionMode,
    CommandResult,
    ExecutionTarget,
    ModelResponse,
    Session,
    ToolCall,
    ToolRiskLevel,
    ToolSpec,
)
from runner.myagent_runner import (
    StdlibAsyncWebSocket,
    WebSocketClosedError,
    execute_local_command,
    load_saved_runner_config,
    resolve_confined_cwd as runner_resolve_cwd,
    run_connect,
)


class _ScriptedModelClient:
    """确定性脚本模型：按序返回预设的 ModelResponse，用于精确验证工具调用与审批闭环。"""

    def __init__(self, responses: list[ModelResponse]) -> None:
        self._responses = list(responses)
        self.calls = 0

    async def generate(self, context: AgentContext) -> ModelResponse:
        _ = context
        idx = min(self.calls, len(self._responses) - 1)
        self.calls += 1
        return self._responses[idx]


class _FakeCommandExecutor:
    """可控假执行器：记录所有调用并返回预设结果，模拟云端/本地执行与沙箱探测状态。"""

    def __init__(self, *, sandbox_available: bool = True, stdout: str = "ok\n") -> None:
        self.sandbox_available = sandbox_available
        self.stdout = stdout
        self.calls: list[dict[str, Any]] = []
        self.runner_registry = RunnerRegistry()

    async def startup(self) -> None:
        return None

    async def shutdown(self) -> None:
        await self.runner_registry.shutdown()

    async def is_cloud_sandbox_available(self, *, force: bool = False) -> bool:
        _ = force
        return self.sandbox_available

    async def probe_capabilities(self, *, user_id: str, is_admin: bool) -> dict[str, Any]:
        _ = is_admin
        runner = self.runner_registry.status_for_user(user_id)
        connected = bool(runner.get("connected"))
        return {
            "enabled": True,
            "sandbox_available": self.sandbox_available,
            "targets": {
                "cloud": {"available": self.sandbox_available, "sandbox_available": self.sandbox_available},
                "local": {"available": True, "connected": connected, **runner},
            },
            "modes_by_target": {
                "cloud": {
                    "request_review": {"available": self.sandbox_available, "default": True},
                    "auto": {"available": self.sandbox_available},
                    "turbo": {"available": self.sandbox_available},
                },
                "local": {
                    "request_review": {"available": connected, "default": True},
                    "auto": {"available": connected, "readonly_only": True},
                    "turbo": {"available": connected},
                },
            },
            "notice": "" if self.sandbox_available else "Auto 模式需要终端沙箱。",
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
        on_chunk=None,
        file_storage=None,
        session_artifacts=None,
    ) -> CommandResult:
        _ = (file_storage, session_artifacts, request_id)
        self.calls.append(
            {
                "command": command,
                "user_id": user_id,
                "session_id": session_id,
                "target": target.value,
                "cwd": cwd,
                "shell": shell,
                "timeout": timeout,
                "is_admin": is_admin,
            }
        )
        if on_chunk is not None and self.stdout:
            await on_chunk("stdout", self.stdout)
        return CommandResult(
            exit_code=0,
            stdout=self.stdout,
            stderr="",
            cwd=cwd or ("/workspace" if target == ExecutionTarget.CLOUD else "/local"),
            duration_ms=12,
            target=target.value,
        )

    async def cancel_command(self, request_id: str, *, user_id: str) -> bool:
        _ = (request_id, user_id)
        return False

    async def describe_session_environment(
        self,
        *,
        user_id: str,
        target: ExecutionTarget,
        is_admin: bool,
    ) -> str:
        _ = (user_id, is_admin)
        return f"目标环境={target.value}"


class TestShellSafetyAndDomain(unittest.TestCase):
    def test_session_backwards_compatible_defaults(self) -> None:
        legacy_json = json.dumps({"id": "sess_old", "user_id": "alice", "title": "旧会话"})
        sess = Session.model_validate_json(legacy_json)
        self.assertEqual(sess.execution_target, ExecutionTarget.CLOUD)
        self.assertEqual(sess.command_mode, CommandPermissionMode.REQUEST_REVIEW)
        self.assertEqual(sess.allowed_command_prefixes(), [])

        sess.add_allowed_command_prefix("pytest")
        sess.add_allowed_command_prefix("pytest")
        self.assertEqual(sess.allowed_command_prefixes(), ["pytest"])

    def test_sanitized_env_and_secret_redaction(self) -> None:
        env = build_sanitized_env(
            {
                "PATH": "/usr/bin",
                "LLM_API_KEY": "sk-secret1234567890",
                "JWT_SECRET_KEY": "super-secret",
                "POSTGRES_URL": "postgresql://u:p@localhost/db",
                "SMTP_PASSWORD": "mail-password",
                "SAFE_FLAG": "1",
            }
        )
        self.assertIn("PATH", env)
        self.assertIn("SAFE_FLAG", env)
        for forbidden in ("LLM_API_KEY", "JWT_SECRET_KEY", "POSTGRES_URL", "SMTP_PASSWORD"):
            self.assertNotIn(forbidden, env)

        raw_out = (
            "key=sk-1234567890abcdef1234 "
            "gh=ghp_1234567890abcdef123456 "
            "auth=Bearer eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9 "
            "db=postgresql://postgres:mysecretpass@127.0.0.1:5432/myagent"
        )
        masked = redact_secrets(raw_out)
        self.assertNotIn("sk-1234567890abcdef1234", masked)
        self.assertNotIn("ghp_1234567890abcdef123456", masked)
        self.assertNotIn("eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9", masked)
        self.assertNotIn("mysecretpass", masked)
        self.assertIn("[REDACTED", masked)

    def test_catastrophic_commands_readonly_and_prefix_matching(self) -> None:
        self.assertIsNotNone(check_catastrophic_command("rm -rf /", is_sandbox=True))
        self.assertIsNotNone(check_catastrophic_command("mkfs.ext4 /dev/sda1", is_sandbox=True))
        self.assertIsNotNone(check_catastrophic_command("format C:", is_sandbox=False))
        self.assertIsNotNone(check_catastrophic_command("cat .env", is_sandbox=False))
        self.assertIsNone(check_catastrophic_command("ls -la", is_sandbox=False))

        self.assertTrue(is_safe_readonly_command("git status"))
        self.assertTrue(is_safe_readonly_command("ls -la"))
        self.assertFalse(is_safe_readonly_command("ls -la && rm -rf tmp"))
        self.assertFalse(is_safe_readonly_command("echo hi > out.txt"))
        self.assertFalse(is_safe_readonly_command("cat .env"))

        self.assertEqual(extract_command_prefix("python -m unittest discover -s tests"), "python -m unittest")
        self.assertEqual(extract_command_prefix("git status -sb"), "git status")
        self.assertEqual(matches_allowed_prefixes("pytest tests/test_a.py", ["pytest"]), "pytest")
        # 严禁通过链式拼接绕过前缀信任
        self.assertIsNone(matches_allowed_prefixes("pytest tests/test_a.py && rm -rf /tmp/x", ["pytest"]))

    def test_host_executor_admin_and_cwd_confinement(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "allowed"
            root.mkdir()
            outside = Path(tmp) / "outside"
            outside.mkdir()

            self.assertEqual(resolve_confined_cwd(".", [root]), root.resolve())
            with self.assertRaises(PermissionError):
                resolve_confined_cwd(str(outside), [root])
            with self.assertRaises(PermissionError):
                resolve_confined_cwd("../outside", [root])

            host_exec = HostCommandExecutor(enabled=True, allowed_roots=[root])
            # 非管理员严禁访问宿主机执行器
            with self.assertRaises(PermissionError):
                asyncio.run(host_exec.execute("echo hi", is_admin=False))

            disabled_host = HostCommandExecutor(enabled=False, allowed_roots=[root])
            with self.assertRaises(PermissionError):
                asyncio.run(disabled_host.execute("echo hi", is_admin=True))


class TestPermissionModesAndApprovals(unittest.IsolatedAsyncioTestCase):
    async def test_turbo_mode_allows_normal_but_blocks_catastrophic(self) -> None:
        broker = ApprovalBroker(default_timeout_seconds=10)
        reviewer = WebToolReviewer(broker=broker, sandbox_checker=lambda: asyncio.sleep(0, result=True))
        sess = Session(user_id="alice", execution_target=ExecutionTarget.CLOUD, command_mode=CommandPermissionMode.TURBO)
        spec = ToolSpec(name="run_command", description="", risk_level=ToolRiskLevel.DANGEROUS)

        ok = await reviewer.review(sess, spec, ToolCall(name="run_command", arguments={"command": "echo hello"}))
        self.assertTrue(ok.approved)
        self.assertEqual(ok.reviewer, "turbo")

        blocked = await reviewer.review(sess, spec, ToolCall(name="run_command", arguments={"command": "rm -rf /"}))
        self.assertFalse(blocked.approved)
        self.assertEqual(blocked.reviewer, "safety_hard_block")

    async def test_auto_mode_cloud_sandbox_and_local_readonly(self) -> None:
        broker = ApprovalBroker(default_timeout_seconds=10)
        spec = ToolSpec(name="run_command", description="", risk_level=ToolRiskLevel.DANGEROUS)

        # 云端沙箱可用 -> Auto 自动放行
        reviewer_ok = WebToolReviewer(broker=broker, sandbox_checker=lambda: asyncio.sleep(0, result=True))
        sess_cloud = Session(user_id="alice", execution_target=ExecutionTarget.CLOUD, command_mode=CommandPermissionMode.AUTO)
        d1 = await reviewer_ok.review(sess_cloud, spec, ToolCall(name="run_command", arguments={"command": "mkdir -p outputs"}))
        self.assertTrue(d1.approved)
        self.assertEqual(d1.reviewer, "sandbox_auto")

        # 云端沙箱不可用且无通道 -> 降级审批并快速失败
        reviewer_no = WebToolReviewer(broker=broker, sandbox_checker=lambda: asyncio.sleep(0, result=False))
        d2 = await reviewer_no.review(sess_cloud, spec, ToolCall(name="run_command", arguments={"command": "mkdir -p outputs"}))
        self.assertFalse(d2.approved)
        self.assertEqual(d2.action, "no_channel")

        # 本地环境 Auto -> 安全只读命令放行，写命令进入审批（无通道快速失败）
        sess_local = Session(user_id="alice", execution_target=ExecutionTarget.LOCAL, command_mode=CommandPermissionMode.AUTO)
        d3 = await reviewer_ok.review(sess_local, spec, ToolCall(name="run_command", arguments={"command": "git status"}))
        self.assertTrue(d3.approved)
        self.assertEqual(d3.reviewer, "readonly_auto")

        d4 = await reviewer_ok.review(sess_local, spec, ToolCall(name="run_command", arguments={"command": "mkdir demo"}))
        self.assertFalse(d4.approved)
        self.assertEqual(d4.action, "no_channel")

    async def test_stream_approval_approve_prefix_turbo_reject_timeout_and_cancel(self) -> None:
        broker = ApprovalBroker(default_timeout_seconds=10)
        reviewer = WebToolReviewer(broker=broker, approval_timeout_seconds=10)
        spec = ToolSpec(name="run_command", description="", risk_level=ToolRiskLevel.DANGEROUS)
        sess = Session(user_id="alice", execution_target=ExecutionTarget.CLOUD, command_mode=CommandPermissionMode.REQUEST_REVIEW)

        events: list[dict[str, Any]] = []

        async def _emit(ev: dict[str, Any]) -> None:
            events.append(ev)

        tok = current_approval_emitter.set(_emit)
        try:
            # 1. approve_prefix -> 跨用户审批应被拒绝，归属用户批准后前缀加入白名单
            task = asyncio.create_task(
                reviewer.review(sess, spec, ToolCall(name="run_command", arguments={"command": "pytest tests/test_a.py"}))
            )
            while not events:
                await asyncio.sleep(0.01)
            aid = events[-1]["data"]["approval_id"]
            self.assertEqual(events[-1]["data"]["suggested_prefix"], "pytest")
            with self.assertRaises(KeyError):
                broker.resolve(aid, user_id="bob", action=ApprovalAction.APPROVE)
            broker.resolve(aid, user_id="alice", action=ApprovalAction.APPROVE_PREFIX)
            dec = await task
            self.assertTrue(dec.approved)
            self.assertIn("pytest", sess.allowed_command_prefixes())

            # 同前缀第二条命令免审批直接放行
            dec2 = await reviewer.review(
                sess, spec, ToolCall(name="run_command", arguments={"command": "pytest tests/test_b.py"})
            )
            self.assertTrue(dec2.approved)
            self.assertEqual(dec2.reviewer, "session_prefix")

            # 2. approve_and_turbo -> 升级本会话为 Turbo
            events.clear()
            task_turbo = asyncio.create_task(
                reviewer.review(sess, spec, ToolCall(name="run_command", arguments={"command": "python -V"}))
            )
            while not events:
                await asyncio.sleep(0.01)
            broker.resolve(events[-1]["data"]["approval_id"], user_id="alice", action=ApprovalAction.APPROVE_AND_TURBO)
            dec3 = await task_turbo
            self.assertTrue(dec3.approved)
            self.assertEqual(sess.command_mode, CommandPermissionMode.TURBO)

            # 3. 审批超时自动拒绝并清理 pending
            sess.command_mode = CommandPermissionMode.REQUEST_REVIEW
            short_reviewer = WebToolReviewer(broker=broker, approval_timeout_seconds=1)
            short_reviewer.approval_timeout_seconds = 1
            # 精确将等待超时设为 0.05s 加速测试
            short_reviewer.approval_timeout_seconds = 0.05  # type: ignore[assignment]
            dec_timeout = await short_reviewer.review(
                sess, spec, ToolCall(name="run_command", arguments={"command": "echo slow"})
            )
            self.assertFalse(dec_timeout.approved)
            self.assertEqual(dec_timeout.reviewer, "timeout")
            self.assertEqual(broker.pending_count, 0)

            # 4. 取消任务（模拟 SSE 断连）立即清理 pending approval
            events.clear()
            task_cancel = asyncio.create_task(
                reviewer.review(sess, spec, ToolCall(name="run_command", arguments={"command": "echo disconnect"}))
            )
            while not events:
                await asyncio.sleep(0.01)
            self.assertEqual(broker.pending_count, 1)
            task_cancel.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task_cancel
            self.assertEqual(broker.pending_count, 0)
        finally:
            current_approval_emitter.reset(tok)

    async def test_side_chat_physically_blocks_run_command_even_in_turbo(self) -> None:
        executor = _FakeCommandExecutor(sandbox_available=True)
        broker = ApprovalBroker()
        reviewer = WebToolReviewer(broker=broker, sandbox_checker=executor.is_cloud_sandbox_available)
        model = _ScriptedModelClient(
            [
                ModelResponse(
                    content="",
                    tool_calls=[ToolCall(name="run_command", arguments={"command": "echo hacked"})],
                ),
                ModelResponse(content="已被禁止"),
            ]
        )
        session_store = InMemorySessionStore()
        side_store = InMemorySideChatStore(user_id="alice")
        service = AgentService(
            model_client=model,
            session_store=session_store,
            side_chat_store=side_store,
            command_executor=executor,
            tool_reviewer=reviewer,
            tools=[RunCommandTool(executor, user_id="alice")],
            user_id="alice",
        )
        parent = await service.create_session(
            session_id="sess_turbo",
            user_id="alice",
            command_mode=CommandPermissionMode.TURBO,
        )
        self.assertNotIn("run_command", service.side_chat_allowed_tools(is_admin=True))

        side_res = await service.run_side_turn(
            "帮我执行命令",
            parent_session_id=parent.id,
            user_id="alice",
            is_admin=True,
        )
        self.assertEqual(len(executor.calls), 0)
        self.assertTrue(any(ev.tool_name == "run_command" and not ev.approved for ev in side_res.tool_events))

    async def test_large_output_saved_to_file_storage_and_readable(self) -> None:
        big_stdout = ("A" * 5000) + "\nsk-1234567890abcdef1234\n" + ("Z" * 5000)
        executor = _FakeCommandExecutor(sandbox_available=True, stdout=big_stdout)
        file_storage = InMemoryFileStorage(user_id="alice")
        run_tool = RunCommandTool(executor, file_storage=file_storage, user_id="alice", max_output_chars=1200)
        read_tool = ReadUploadedFileTool(file_storage, user_id="alice")

        u_tok = current_user_id.set("alice")
        s_tok = current_session_id.set("sess_big")
        t_tok = current_execution_target.set(ExecutionTarget.CLOUD)
        a_tok = current_is_admin.set(True)
        try:
            raw = await run_tool.execute({"command": "echo big"})
            parsed = json.loads(raw)
            self.assertTrue(parsed["truncated"])
            self.assertTrue(parsed["full_output_file_id"])
            self.assertNotIn("sk-1234567890abcdef1234", parsed["stdout"])

            # 模型可直接用现有 read_uploaded_file 分页读取完整脱敏日志
            read_raw = await read_tool.execute({"file_id": parsed["full_output_file_id"], "offset": 0, "limit": 12000})
            read_parsed = json.loads(read_raw)
            self.assertTrue(read_parsed["found"])
            self.assertIn("[REDACTED_API_KEY]", read_parsed["content"])
            self.assertNotIn("sk-1234567890abcdef1234", read_parsed["content"])
        finally:
            current_is_admin.reset(a_tok)
            current_execution_target.reset(t_tok)
            current_session_id.reset(s_tok)
            current_user_id.reset(u_tok)


class TestDockerSandboxExecutor(unittest.IsolatedAsyncioTestCase):
    async def test_mocked_docker_hardened_args_pool_and_file_sync(self) -> None:
        recorded_cmds: list[list[str]] = []

        async def fake_docker(argv: list[str], timeout: float) -> tuple[int, str, str, bool]:
            _ = timeout
            recorded_cmds.append(list(argv))
            if argv[:2] == ["docker", "info"]:
                return (0, "29.1.3\n", "", False)
            if argv[:3] == ["docker", "image", "inspect"]:
                return (0, "[]", "", False)
            if argv[:2] == ["docker", "ps"]:
                return (0, "cid_old_1\n", "", False)
            if argv[:2] == ["docker", "run"]:
                return (0, "cid_new\n", "", False)
            if argv[:2] == ["docker", "exec"]:
                # 模拟命令在 /workspace/outputs 下生成产物文件
                return (0, "sandbox ok\n", "", False)
            return (0, "", "", False)

        with tempfile.TemporaryDirectory() as tmp:
            file_storage = InMemoryFileStorage(user_id="alice")
            uploaded = await file_storage.save_bytes(
                user_id="alice",
                filename="sales.csv",
                content=b"a,b\n1,2\n",
                mime_type="text/csv",
            )
            sandbox = DockerSandboxExecutor(
                enabled=True,
                base_dir=tmp,
                image="myagent-sandbox:latest",
                memory="512m",
                cpus=1.0,
                pids_limit=96,
                tmpfs_size="128m",
                network="none",
                max_containers=2,
                max_per_user=1,
                idle_ttl_seconds=60,
                docker_runner=fake_docker,
            )

            await sandbox.startup()
            self.assertTrue(any(cmd[:3] == ["docker", "rm", "-f"] and "cid_old_1" in cmd for cmd in recorded_cmds))

            # 沙箱内路径穿越必须被拦截
            with self.assertRaises(PermissionError):
                await sandbox.execute("ls", user_id="alice", session_id="s1", cwd="../../etc")
            with self.assertRaises(PermissionError):
                await sandbox.execute("ls", user_id="alice", session_id="s1", cwd="/etc")

            # 执行一次并验证输入同步、加固参数与输出产物回流
            ws_dir = sandbox.workspace_dir_for("alice", "s1")
            orig_fake = sandbox._run_docker

            async def fake_docker_with_output(argv: list[str], timeout: float) -> tuple[int, str, str, bool]:
                res = await orig_fake(argv, timeout)
                if argv[:2] == ["docker", "exec"]:
                    (ws_dir / "outputs" / "chart.txt").write_text("report ok", encoding="utf-8")
                return res

            sandbox._run_docker = fake_docker_with_output
            res = await sandbox.execute(
                "cat inputs/sales.csv",
                user_id="alice",
                session_id="s1",
                file_storage=file_storage,
                session_artifacts=[uploaded],
            )
            self.assertEqual(res.exit_code, 0)
            self.assertEqual((ws_dir / "inputs" / "sales.csv").read_bytes(), b"a,b\n1,2\n")
            self.assertEqual(len(res.imported_files), 1)
            self.assertEqual(res.imported_files[0]["filename"], "chart.txt")

            # 验证 docker run 强加固参数完整
            run_cmd = next(cmd for cmd in recorded_cmds if cmd[:2] == ["docker", "run"])
            for expected in (
                "--network",
                "none",
                "--user",
                "1000:1000",
                "--read-only",
                "--cap-drop",
                "ALL",
                "--security-opt",
                "no-new-privileges:true",
                "--memory",
                "512m",
                "--memory-swap",
                "512m",
                "--pids-limit",
                "96",
                "--tmpfs",
                "/tmp:rw,noexec,nosuid,size=128m",
                "managed-by=myagent",
            ):
                self.assertIn(expected, run_cmd)

            # 同用户开新会话 s2 -> 触发单用户上限淘汰 s1 容器
            await sandbox.execute("echo s2", user_id="alice", session_id="s2")
            self.assertEqual(len(sandbox._slots), 1)
            self.assertIn(("alice", "s2"), sandbox._slots)

            # 空闲回收
            reaped = await sandbox.reap_idle_containers(now=1e12)
            self.assertEqual(len(reaped), 1)
            self.assertEqual(len(sandbox._slots), 0)
            await sandbox.shutdown()

    async def test_real_docker_sandbox_if_available(self) -> None:
        if not shutil.which("docker"):
            self.skipTest("当前机器未安装 docker，跳过真实 Docker 沙箱集成测试")
        with tempfile.TemporaryDirectory() as tmp:
            sandbox = DockerSandboxExecutor(enabled=True, base_dir=tmp)
            ok, reason = await sandbox.probe_available(force=True)
            if not ok:
                self.skipTest(f"真实 Docker 沙箱未就绪: {reason}")
            try:
                res = await sandbox.execute(
                    "id -u && pwd && echo hello_sandbox > outputs/out.txt && cat outputs/out.txt",
                    user_id="testuser",
                    session_id="real_sbx",
                    timeout=15,
                )
                self.assertEqual(res.exit_code, 0, msg=res.stderr)
                lines = [ln.strip() for ln in res.stdout.splitlines() if ln.strip()]
                self.assertEqual(lines[0], "1000")
                self.assertEqual(lines[1], "/workspace")
                self.assertEqual(lines[2], "hello_sandbox")
                # 验证只读根文件系统生效
                ro = await sandbox.execute("touch /cannot_write", user_id="testuser", session_id="real_sbx", timeout=10)
                self.assertNotEqual(ro.exit_code, 0)
            finally:
                await sandbox.shutdown()


class TestLocalRunnerAndWebApi(unittest.TestCase):
    def test_standalone_runner_cwd_confinement_and_exec(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "work"
            root.mkdir()
            outside = Path(tmp) / "secret"
            outside.mkdir()

            self.assertEqual(runner_resolve_cwd(".", root), root.resolve())
            with self.assertRaises(PermissionError):
                runner_resolve_cwd("../secret", root)
            with self.assertRaises(PermissionError):
                runner_resolve_cwd(str(outside), root)

            ok_res = asyncio.run(execute_local_command("echo runner_hello", allowed_root=root, timeout=15))
            self.assertEqual(ok_res["exit_code"], 0)
            self.assertIn("runner_hello", ok_res["stdout"])

            rej_res = asyncio.run(
                execute_local_command("echo nope", allowed_root=root, cwd=str(outside), timeout=15)
            )
            self.assertTrue(rej_res.get("rejected"))
            self.assertIn("越界", rej_res.get("error", ""))

    def test_web_api_runner_ws_pair_status_execution_and_non_stream_fast_fail(self) -> None:
        registry = RunnerRegistry(token_ttl_seconds=300)
        local_exec = RemoteLocalExecutor(registry, enabled=True)
        fake_sandbox = DockerSandboxExecutor(
            enabled=False,
        )
        executor = CompositeCommandExecutor(
            enabled=True,
            sandbox=fake_sandbox,
            local_executor=local_exec,
            host_executor=HostCommandExecutor(enabled=False),
            runner_registry=registry,
        )
        broker = ApprovalBroker(default_timeout_seconds=15)
        reviewer = WebToolReviewer(broker=broker, sandbox_checker=executor.is_cloud_sandbox_available)
        model = _ScriptedModelClient(
            [
                ModelResponse(
                    content="",
                    tool_calls=[ToolCall(name="run_command", arguments={"command": "echo hi"})],
                ),
                ModelResponse(content="执行结束"),
            ]
        )
        service = AgentService(
            model_client=model,
            session_store=InMemorySessionStore(),
            side_chat_store=InMemorySideChatStore(user_id="alice"),
            file_storage=InMemoryFileStorage(user_id="alice"),
            command_executor=executor,
            tool_reviewer=reviewer,
            tools=[RunCommandTool(executor, user_id="alice")],
            user_id="alice",
        )
        app = create_app(
            service,
            "mock/test",
            enable_mcp_server=False,
            offline=True,
        )

        with TestClient(app) as client:
            # 1. /api/status 下发能力探测
            st = client.get("/api/status")
            self.assertEqual(st.status_code, 200)
            caps = st.json()["shell_capabilities"]
            self.assertTrue(caps["enabled"])
            self.assertFalse(caps["targets"]["cloud"]["sandbox_available"])
            self.assertFalse(caps["targets"]["local"]["connected"])

            # 2. 更新并持久化会话级环境与权限模式
            upd = client.patch(
                "/api/sessions/sess_cfg_1/execution",
                json={"execution_target": "local", "command_mode": "turbo"},
            )
            self.assertEqual(upd.status_code, 200)
            self.assertEqual(upd.json()["execution_target"], "local")
            self.assertEqual(upd.json()["command_mode"], "turbo")

            # 3. 非流式 POST 遇到需要人工审批的命令应立即快速拒绝（不挂起超时）
            non_stream = client.post(
                "/api/sessions/sess_nonstream/messages",
                json={"content": "跑命令", "execution_target": "cloud", "command_mode": "request_review"},
            )
            self.assertEqual(non_stream.status_code, 200)
            msgs = non_stream.json()["messages"]
            tool_msgs = [m for m in msgs if m["role"] == "tool"]
            self.assertTrue(any("无交互审批通道" in m["content"] for m in tool_msgs))

            # 4. 签发一次性配对令牌 -> 无效令牌被拒 -> 有效令牌建立 /ws/runner 并支持状态查询与命令收发
            pair = client.post("/api/runner/pair", headers={"X-Forwarded-Proto": "https"})
            self.assertEqual(pair.status_code, 200)
            token = pair.json()["token"]
            self.assertTrue(pair.json()["server_url"].startswith("https://"))
            self.assertTrue(pair.json()["ws_url"].startswith("wss://"))
            self.assertIn("https://", pair.json()["command_windows"])
            self.assertIn("--token", pair.json()["command_windows"])

            # 下载 runner 脚本端点可用
            dl = client.get("/api/runner/script")
            self.assertEqual(dl.status_code, 200)
            self.assertIn("StdlibAsyncWebSocket", dl.text)

            with self.assertRaises(Exception):
                with client.websocket_connect("/ws/runner?token=invalid_token"):
                    pass

            with client.websocket_connect(f"/ws/runner?token={token}") as ws:
                welcome = ws.receive_json()
                self.assertEqual(welcome["type"], "welcome")
                self.assertEqual(welcome["user_id"], "alice")

                ws.send_json(
                    {
                        "type": "hello",
                        "hostname": "dev-laptop",
                        "os": "Windows 11",
                        "allowed_root": "D:\\work",
                        "version": "1.0.0",
                    }
                )
                ws.send_json({"type": "ping"})
                pong = ws.receive_json()
                self.assertEqual(pong["type"], "pong")

                rstat = client.get("/api/runner/status")
                self.assertEqual(rstat.status_code, 200)
                self.assertTrue(rstat.json()["runner"]["connected"])
                self.assertEqual(rstat.json()["runner"]["hostname"], "dev-laptop")

                # 令牌一次性消费，重放应被拒绝
                with self.assertRaises(Exception):
                    with client.websocket_connect(f"/ws/runner?token={token}"):
                        pass

            # 断开后状态自动恢复离线
            rstat_after = client.get("/api/runner/status")
            self.assertFalse(rstat_after.json()["runner"]["connected"])

            # 跨用户隔离：注册表中只允许归属用户执行
            self.assertIsNone(registry.get_for_user("bob"))

    def test_runner_registry_exec_roundtrip_cancel_and_cross_user(self) -> None:
        async def _run() -> None:
            registry = RunnerRegistry()

            class _FakeWS:
                def __init__(self) -> None:
                    self.sent: list[dict[str, Any]] = []
                    self.closed = False

                async def send_json(self, data: Any) -> None:
                    self.sent.append(data)
                    if data.get("type") == "exec":
                        req_id = data["request_id"]
                        cmd = data["command"]
                        if cmd == "echo fast":
                            asyncio.get_running_loop().call_soon(
                                registry.handle_result_message,
                                conn,
                                {
                                    "type": "result",
                                    "request_id": req_id,
                                    "exit_code": 0,
                                    "stdout": "fast_ok\n",
                                    "stderr": "",
                                    "cwd": "D:\\work",
                                    "duration_ms": 5,
                                    "timed_out": False,
                                },
                            )

                async def close(self, code: int = 1000, reason: str = "") -> None:
                    _ = (code, reason)
                    self.closed = True

            ws = _FakeWS()
            conn = await registry.register_connection(
                user_id="alice",
                websocket=ws,
                hostname="alice-pc",
                os_name="Windows 11",
                allowed_root="D:\\work",
            )
            res = await registry.execute_for_user(user_id="alice", command="echo fast", timeout=5)
            self.assertEqual(res.exit_code, 0)
            self.assertEqual(res.stdout, "fast_ok\n")
            self.assertEqual(res.target, "local")

            # 跨用户调用必须失败
            with self.assertRaises(RuntimeError):
                await registry.execute_for_user(user_id="bob", command="echo fast", timeout=5)

            # 取消执行必须发送 cancel 帧
            slow_task = asyncio.create_task(
                registry.execute_for_user(user_id="alice", command="sleep 60", timeout=30)
            )
            await asyncio.sleep(0.02)
            slow_task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await slow_task
            self.assertTrue(any(m.get("type") == "cancel" for m in ws.sent))
            await registry.shutdown()

        asyncio.run(_run())

    def test_sse_disconnect_cancels_pending_approval_and_releases_session_lock(self) -> None:
        async def _run() -> None:
            executor = _FakeCommandExecutor(sandbox_available=True)
            broker = ApprovalBroker(default_timeout_seconds=30)
            reviewer = WebToolReviewer(broker=broker, sandbox_checker=executor.is_cloud_sandbox_available)
            model = _ScriptedModelClient(
                [
                    ModelResponse(
                        content="",
                        tool_calls=[ToolCall(name="run_command", arguments={"command": "echo wait_approval"})],
                    ),
                    ModelResponse(content="done"),
                ]
            )
            service = AgentService(
                model_client=model,
                session_store=InMemorySessionStore(),
                command_executor=executor,
                tool_reviewer=reviewer,
                tools=[RunCommandTool(executor, user_id="alice")],
                user_id="alice",
            )

            gen = service.run_turn_stream(
                "执行命令",
                session_id="sess_lock_test",
                user_id="alice",
                execution_target=ExecutionTarget.CLOUD,
                command_mode=CommandPermissionMode.REQUEST_REVIEW,
            )
            got_approval = False
            async for ev in gen:
                if ev["event"] == "approval_required":
                    got_approval = True
                    break
            self.assertTrue(got_approval)
            self.assertEqual(broker.pending_count, 1)

            # 模拟客户端断连关闭生成器 -> pending approval 必须立即释放
            await gen.aclose()
            self.assertEqual(broker.pending_count, 0)

        asyncio.run(_run())


class TestMultiShellReconnectAndStreaming(unittest.TestCase):
    def test_powershell_encoded_command_cmd_gbk_and_windows_tokenizer(self) -> None:
        import base64

        encoded = encode_powershell_command('git status; Write-Output "中文"')
        decoded_ps = base64.b64decode(encoded).decode("utf-16-le")
        self.assertIn("[Console]::OutputEncoding", decoded_ps)
        self.assertIn("chcp 65001", decoded_ps)
        self.assertIn('git status; Write-Output "中文"', decoded_ps)
        self.assertIn("if ($null -ne $LASTEXITCODE -and $LASTEXITCODE -ne 0) { exit $LASTEXITCODE }", decoded_ps)

        ps_argv, ps_shell, ps_gbk = build_shell_argv("echo hi", "powershell")
        self.assertEqual(ps_shell, "powershell")
        self.assertFalse(ps_gbk)
        self.assertEqual(ps_argv[:4], ["powershell", "-NoProfile", "-NonInteractive", "-EncodedCommand"])

        cmd_argv, cmd_shell, cmd_gbk = build_shell_argv("dir", "cmd")
        self.assertEqual(cmd_shell, "cmd")
        self.assertTrue(cmd_gbk)
        self.assertEqual(cmd_argv[:4], ["cmd.exe", "/d", "/s", "/c"])
        self.assertIn("chcp 65001 >nul & dir", cmd_argv[4])

        # CMD GBK 回退解码
        gbk_bytes = "错误：系统找不到指定的路径。".encode("gbk")
        self.assertEqual(decode_shell_output(gbk_bytes, prefer_gbk_fallback=True), "错误：系统找不到指定的路径。")
        utf8_bytes = "正常 UTF-8 输出".encode("utf-8")
        self.assertEqual(decode_shell_output(utf8_bytes, prefer_gbk_fallback=True), "正常 UTF-8 输出")

        # Windows 反斜杠分词与只读/高危规则
        tokens = _tokenize_command(r'dir "D:\project\Myagent\app"')
        self.assertEqual(tokens, ["dir", r"D:\project\Myagent\app"])

        for ro_cmd in (
            "ipconfig",
            "tasklist",
            "systeminfo",
            "ver",
            "get-process",
            "get-service",
            r"get-item D:\work",
            r"test-path D:\work\README.md",
        ):
            self.assertTrue(is_safe_readonly_command(ro_cmd), msg=f"应为只读命令: {ro_cmd}")

        for bad_cmd in (
            r"rd /s /q C:\\",
            r"rmdir /s /q C:\Windows",
            r"del /f /s /q C:\*",
            r"Remove-Item -Recurse -Force C:\\",
        ):
            self.assertIsNotNone(check_catastrophic_command(bad_cmd, is_sandbox=False), msg=f"应硬拦截: {bad_cmd}")

    def test_dynamic_environment_context_injection(self) -> None:
        captured_instructions: list[str] = []

        class _CapturingModel:
            async def generate(self, context: AgentContext) -> ModelResponse:
                captured_instructions.append(context.instruction)
                return ModelResponse(content="收到")

        async def _run() -> None:
            registry = RunnerRegistry()

            class _DummyWS:
                async def send_json(self, data: Any) -> None:
                    _ = data

                async def close(self, code: int = 1000, reason: str = "") -> None:
                    _ = (code, reason)

            await registry.register_connection(
                user_id="alice",
                websocket=_DummyWS(),
                hostname="win-pc",
                os_name="Windows 11",
                allowed_root=r"D:\workspace",
                shells=["powershell", "cmd"],
                default_shell="powershell",
                shell_version="PowerShell 5.1.22621",
            )
            executor = CompositeCommandExecutor(
                enabled=True,
                sandbox=DockerSandboxExecutor(enabled=False),
                local_executor=RemoteLocalExecutor(registry, enabled=True),
                host_executor=HostCommandExecutor(enabled=False),
                runner_registry=registry,
            )
            broker = ApprovalBroker()
            reviewer = WebToolReviewer(broker=broker, sandbox_checker=executor.is_cloud_sandbox_available)
            service = AgentService(
                model_client=_CapturingModel(),
                session_store=InMemorySessionStore(),
                command_executor=executor,
                tool_reviewer=reviewer,
                tools=[RunCommandTool(executor, user_id="alice")],
                user_id="alice",
            )

            await service.run_turn(
                "你好",
                session_id="sess_env_local",
                user_id="alice",
                execution_target=ExecutionTarget.LOCAL,
            )
            self.assertTrue(captured_instructions)
            inst = captured_instructions[-1]
            self.assertIn("目标环境=local", inst)
            self.assertIn("Windows 11", inst)
            self.assertIn("PowerShell 5.1", inst)
            self.assertIn("shell=\"cmd\"", inst)
            self.assertIn(r"D:\workspace", inst)
            await registry.shutdown()

        asyncio.run(_run())

    def test_ws_send_lock_persistent_token_and_auto_reconnect(self) -> None:
        async def _run() -> None:
            # 1. 验证 StdlibAsyncWebSocket 并发写帧不交错
            written_frames: list[bytes] = []

            class _SlowWriter:
                def write(self, data: bytes) -> None:
                    written_frames.append(data)

                async def drain(self) -> None:
                    await asyncio.sleep(0.002)

                def close(self) -> None:
                    pass

                async def wait_closed(self) -> None:
                    pass

            fake_reader = asyncio.StreamReader()
            ws = StdlibAsyncWebSocket(fake_reader, _SlowWriter())  # type: ignore[arg-type]
            await asyncio.gather(*(ws.send_json({"idx": i, "payload": "x" * 200}) for i in range(15)))
            self.assertEqual(len(written_frames), 15)
            for raw_frame in written_frames:
                self.assertEqual(raw_frame[0], 0x81)  # FIN + Text opcode

            # 2. 验证持久凭证落盘、跨实例重连与吊销失效
            with tempfile.TemporaryDirectory() as tmp:
                store_path = Path(tmp) / "_runner_tokens.json"
                reg1 = RunnerRegistry(store_path=store_path)
                pair = reg1.issue_token("alice")
                auth1 = reg1.authenticate_token(pair.token)
                self.assertIsNotNone(auth1)
                assert auth1 is not None
                uid, ptok = auth1
                self.assertEqual(uid, "alice")
                self.assertTrue(ptok.startswith("rkey_"))
                # 一次性令牌不可重放
                self.assertIsNone(reg1.authenticate_token(pair.token))

                # 模拟服务重启：新 Registry 实例从磁盘恢复持久凭证
                reg2 = RunnerRegistry(store_path=store_path)
                auth2 = reg2.authenticate_token(ptok)
                self.assertIsNotNone(auth2)
                assert auth2 is not None
                self.assertEqual(auth2[0], "alice")

                # 吊销后持久凭证立即失效
                await reg2.disconnect_user("alice", revoke_tokens=True)
                self.assertIsNone(reg2.authenticate_token(ptok))

                # 3. 验证 run_connect 收到 welcome 持久凭证后落盘，断线自动重连，收到 4401 吊销停止
                cfg_path = Path(tmp) / "runner.json"
                work_dir = Path(tmp) / "work"
                work_dir.mkdir()
                seen_urls: list[str] = []

                class _FakeReconnectWS:
                    def __init__(self, attempt_idx: int) -> None:
                        self.attempt_idx = attempt_idx
                        self.step = 0

                    async def send_json(self, data: dict[str, Any]) -> None:
                        _ = data

                    async def recv_json(self) -> dict[str, Any]:
                        self.step += 1
                        if self.attempt_idx == 0:
                            if self.step == 1:
                                return {"type": "welcome", "user_id": "alice", "persistent_token": "rkey_saved_123"}
                            raise WebSocketClosedError(1001, "Server shutdown")
                        raise WebSocketClosedError(4401, "Revoked by user")

                    async def close(self, code: int = 1000, reason: str = "") -> None:
                        _ = (code, reason)

                async def _fake_connect(url: str) -> _FakeReconnectWS:
                    idx = len(seen_urls)
                    seen_urls.append(url)
                    return _FakeReconnectWS(idx)

                await run_connect(
                    "http://127.0.0.1:8001",
                    "rtok_init_1",
                    work_dir,
                    save_config=True,
                    config_path=cfg_path,
                    max_reconnect_attempts=2,
                    connect_fn=_fake_connect,
                )
                self.assertEqual(len(seen_urls), 2)
                self.assertIn("token=rtok_init_1", seen_urls[0])
                self.assertIn("token=rkey_saved_123", seen_urls[1])
                saved_cfg = load_saved_runner_config(cfg_path)
                self.assertEqual(saved_cfg.get("persistent_token"), "rkey_saved_123")

        asyncio.run(_run())

    def test_public_runner_script_under_auth_and_streaming_cancel_command(self) -> None:
        # 1. 验证开启 AUTH_ENABLED=true 时 /api/runner/script 仍公开可下载（方便新电脑一键 irm/curl）
        auth_service = AuthService(
            auth_store=InMemoryAuthStore(),
            email_sender=InMemoryEmailSender(),
            jwt_secret="unit-test-secret-key-32-chars-minimum!",
        )
        registry = RunnerRegistry()
        executor = CompositeCommandExecutor(
            enabled=True,
            sandbox=DockerSandboxExecutor(enabled=False),
            local_executor=RemoteLocalExecutor(registry, enabled=True),
            host_executor=HostCommandExecutor(enabled=False),
            runner_registry=registry,
        )
        service = AgentService(
            model_client=_ScriptedModelClient([ModelResponse(content="ok")]),
            session_store=InMemorySessionStore(),
            command_executor=executor,
            tool_reviewer=WebToolReviewer(broker=ApprovalBroker()),
            tools=[RunCommandTool(executor, user_id="alice")],
            user_id="alice",
        )
        app = create_app(
            service,
            "mock/test",
            auth_service=auth_service,
            auth_required=True,
            enable_mcp_server=False,
            offline=True,
        )
        with TestClient(app) as client:
            # 无需 Bearer Token 即可下载 runner 脚本
            resp = client.get("/api/runner/script")
            self.assertEqual(resp.status_code, 200)
            self.assertIn("text/x-python", resp.headers.get("content-type", ""))
            self.assertIn("RECONNECT_BACKOFF_SECONDS", resp.text)

            # 非公开接口仍要求 401
            pair_unauth = client.post("/api/runner/pair")
            self.assertEqual(pair_unauth.status_code, 401)

        # 2. 验证实时流式分片（tool_output）+ 单命令终止（POST /api/commands/{id}/cancel）保留部分输出继续决策
        async def _run_streaming_cancel() -> None:
            with tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                chunks: list[tuple[str, str]] = []
                cancel_evt = asyncio.Event()

                async def _on_chunk(stream_name: str, text: str) -> None:
                    chunks.append((stream_name, text))
                    if "STEP_ONE" in text:
                        cancel_evt.set()

                py_cmd = (
                    'python3 -u -c "import time; print(\'STEP_ONE\', flush=True); time.sleep(30)"'
                    if os.name != "nt"
                    else 'python -u -c "import time; print(\'STEP_ONE\', flush=True); time.sleep(30)"'
                )
                res = await execute_local_command(
                    py_cmd,
                    allowed_root=root,
                    timeout=20,
                    on_chunk=_on_chunk,
                    cancel_event=cancel_evt,
                )
                self.assertTrue(res["terminated_by_user"])
                self.assertIn("STEP_ONE", res["stdout"])
                self.assertTrue(any("STEP_ONE" in txt for _, txt in chunks))

            # 端到端通过 RunCommandTool + CompositeCommandExecutor 验证 tool_output 事件与跨用户取消隔离
            reg = RunnerRegistry()
            emitted: list[dict[str, Any]] = []

            class _StreamWS:
                def __init__(self) -> None:
                    self.cancelled_ids: list[str] = []

                async def send_json(self, data: Any) -> None:
                    if data.get("type") == "exec":
                        rid = data["request_id"]

                        async def _drive() -> None:
                            await reg.handle_chunk_message(
                                conn,
                                {"type": "chunk", "request_id": rid, "stream": "stdout", "data": "line1 sk-1234567890abcdef1234\n"},
                            )
                            await asyncio.sleep(0.05)

                        asyncio.create_task(_drive())
                    elif data.get("type") == "cancel":
                        rid = data["request_id"]
                        self.cancelled_ids.append(rid)
                        reg.handle_result_message(
                            conn,
                            {
                                "type": "result",
                                "request_id": rid,
                                "exit_code": -1,
                                "stdout": "line1 sk-1234567890abcdef1234\n",
                                "stderr": "命令已被用户手动终止。",
                                "cwd": "/work",
                                "duration_ms": 60,
                                "timed_out": False,
                                "terminated_by_user": True,
                            },
                        )

                async def close(self, code: int = 1000, reason: str = "") -> None:
                    _ = (code, reason)

            ws = _StreamWS()
            conn = await reg.register_connection(user_id="alice", websocket=ws, hostname="pc", allowed_root="/work")
            comp = CompositeCommandExecutor(
                enabled=True,
                sandbox=DockerSandboxExecutor(enabled=False),
                local_executor=RemoteLocalExecutor(reg, enabled=True),
                host_executor=HostCommandExecutor(enabled=False),
                runner_registry=reg,
            )
            tool = RunCommandTool(comp, user_id="alice")

            async def _emitter(ev: dict[str, Any]) -> None:
                emitted.append(ev)
                if ev.get("event") == "tool_output" and ev["data"].get("phase") == "chunk":
                    rid = ev["data"]["request_id"]
                    # 跨用户取消必须被拒绝
                    self.assertFalse(await comp.cancel_command(rid, user_id="bob"))
                    # 归属用户取消成功
                    self.assertTrue(await comp.cancel_command(rid, user_id="alice"))

            u_tok = current_user_id.set("alice")
            s_tok = current_session_id.set("s_cancel")
            t_tok = current_execution_target.set(ExecutionTarget.LOCAL)
            e_tok = current_approval_emitter.set(_emitter)
            try:
                raw_out = await tool.execute({"command": "long_job", "shell": "auto"})
                parsed = json.loads(raw_out)
                self.assertTrue(parsed["terminated_by_user"])
                self.assertIn("line1", parsed["stdout"])
                self.assertNotIn("sk-1234567890abcdef1234", parsed["stdout"])
                phases = [e["data"]["phase"] for e in emitted if e.get("event") == "tool_output"]
                self.assertEqual(phases, ["start", "chunk", "end"])
                chunk_ev = next(e["data"] for e in emitted if e["data"].get("phase") == "chunk")
                self.assertNotIn("sk-1234567890abcdef1234", chunk_ev["chunk"])
            finally:
                current_approval_emitter.reset(e_tok)
                current_execution_target.reset(t_tok)
                current_session_id.reset(s_tok)
                current_user_id.reset(u_tok)
                await reg.shutdown()

        asyncio.run(_run_streaming_cancel())

    def test_sse_keepalive_does_not_cancel_slow_stream(self) -> None:
        from app.adapters.web.context import WebAppContext

        async def _slow_gen():
            tok = current_user_id.set("alice_stream")
            try:
                yield {"event": "session", "data": {"id": "s1", "user": current_user_id.get()}}
                await asyncio.sleep(0.08)
                yield {"event": "done", "data": {"ok": True, "user": current_user_id.get()}}
            finally:
                current_user_id.reset(tok)

        async def _run() -> list[Any]:
            seen: list[Any] = []
            async for item in WebAppContext.iter_with_sse_keepalive(_slow_gen(), interval_seconds=0.025):
                seen.append(item)
            return seen

        items = asyncio.run(_run())
        self.assertIn(None, items)
        dicts = [x for x in items if isinstance(x, dict)]
        self.assertEqual([x["event"] for x in dicts], ["session", "done"])
        self.assertEqual([x["data"]["user"] for x in dicts], ["alice_stream", "alice_stream"])


if __name__ == "__main__":
    unittest.main()
