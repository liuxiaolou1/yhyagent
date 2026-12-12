"""命令行入口适配器：只负责参数解析、装配组合根与终端展示，不包含核心编排逻辑。"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
from pathlib import Path

from app.adapters.mcp import McpClientManager
from app.application import AgentService, TurnResult
from app.bootstrap import build_agent_service as assemble_agent_service
from app.config import Settings
from app.domain import CommandPermissionMode, ExecutionTarget


def setup_logging() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s | %(levelname)-7s | %(message)s",
        datefmt="%H:%M:%S",
    )


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="MyAgent 三层架构 CLI（支持工具审核与会话续聊）")
    parser.add_argument("prompt", nargs="?", default="", help="单轮对话输入内容")
    parser.add_argument("--user", "-u", default=None, help="用户标识（默认读取 DEFAULT_USER_ID 或 default）")
    parser.add_argument("--session", "-s", default=None, help="指定 session_id 继续历史对话")
    parser.add_argument("--interactive", "-i", action="store_true", help="进入多轮交互对话模式")
    parser.add_argument("--list-sessions", action="store_true", help="列出已保存的历史会话")
    parser.add_argument("--rollback", default=None, help="配合 --session 使用，回滚到指定快照 ID（如 cp_001）")
    parser.add_argument("--check-config", action="store_true", help="脱敏检查 .env 中模型与外部组件状态")
    parser.add_argument("--offline", action="store_true", help="使用离线 Mock 模型跑通审核与循环闭环")
    parser.add_argument(
        "--provider",
        default="default",
        choices=["default", "dashscope", "deepseek", "glm", "gemini"],
        help="选择模型提供方",
    )
    parser.add_argument(
        "--storage",
        default="file",
        choices=["file", "memory", "mongo"],
        help="选择会话存储实现（默认 file 本地持久化）",
    )
    parser.add_argument(
        "--approve-interactive",
        action="store_true",
        help="遇到高危工具时在终端交互式 y/N 审批（默认策略自动拒绝）",
    )
    parser.add_argument(
        "--command-mode",
        default=None,
        choices=["request_review", "auto", "turbo"],
        help="指定本会话命令权限模式（默认 request_review）",
    )
    parser.add_argument(
        "--execution-target",
        default=None,
        choices=["cloud", "local"],
        help="指定本会话命令执行目标环境（默认 cloud 云端 Docker 沙箱）",
    )
    return parser.parse_args()


def build_agent_service(settings: Settings, args: argparse.Namespace) -> tuple[AgentService, str]:
    return assemble_agent_service(
        settings,
        offline=args.offline,
        provider=args.provider,
        storage=args.storage,
        user_id=args.user,
        approve_interactive=args.approve_interactive,
    )


def _print_turn(result: TurnResult) -> None:
    if result.tool_events:
        print("\n--- 工具审核与执行轨迹 ---")
        for ev in result.tool_events:
            status = "APPROVED+OK" if (ev.approved and ev.success) else ("REJECTED" if not ev.approved else "ERROR")
            print(f"  [Cycle {ev.cycle}] {ev.tool_name}({ev.arguments}) -> {status}: {ev.summary}")
    print("\n--- 助手回复 ---")
    print(result.reply)
    print(
        f"\n[session_id={result.session_id} | snapshot={result.snapshot_id} | "
        f"cycles={result.cycles} | stopped={result.stopped_reason}]"
    )


async def _async_main(args: argparse.Namespace) -> None:
    settings = Settings.from_env()
    if args.check_config:
        print(json.dumps(settings.masked_summary(), ensure_ascii=False, indent=2))
        return

    service, model_label = build_agent_service(settings, args)

    if args.list_sessions:
        sessions = await service.list_sessions()
        if not sessions:
            print("暂无历史会话。")
            return
        for s in sessions:
            print(
                f"- {s.id} | user={s.user_id} | msgs={len(s.messages)} | "
                f"summaries={len(s.summaries)} | snapshots={len(s.snapshots)} | title={s.title}"
            )
        return

    if args.rollback:
        if not args.session:
            raise SystemExit("使用 --rollback 时必须同时指定 --session <session_id>")
        snap = await service.rollback_session(args.session, args.rollback)
        print(f"会话 {args.session} 已回滚至快照 {snap.id}（剩余消息数: {snap.message_count}）")
        return

    print(f"=== MyAgent 启动 | 用户: {service.user_id} | 模型: {model_label} | 存储: {args.storage} ===")

    mcp_manager = None if args.offline else McpClientManager(base_dir=Path(".data"), user_id=service.user_id)
    registered_mcp_tools: list[str] = []
    cmd_mode = CommandPermissionMode(args.command_mode) if args.command_mode else None
    exec_target = ExecutionTarget(args.execution_target) if args.execution_target else None
    try:
        if service.command_executor is not None:
            await service.command_executor.startup()
        if mcp_manager is not None:
            mcp_tools = await mcp_manager.startup()
            registered_mcp_tools = service.register_tools(mcp_tools)

        if args.interactive:
            session_id = args.session
            print("进入交互模式，输入 exit/quit 退出。")
            while True:
                user_input = (await asyncio.to_thread(input, "\n你> ")).strip()
                if not user_input:
                    continue
                if user_input.lower() in ("exit", "quit"):
                    print(f"已退出，下次可用 --session {session_id} 继续对话。")
                    break
                result = await service.run_turn(
                    user_input,
                    session_id=session_id,
                    execution_target=exec_target,
                    command_mode=cmd_mode,
                )
                session_id = result.session_id
                _print_turn(result)
            return

        prompt = args.prompt.strip() or "帮我处理异常订单 ORD-1001"
        result = await service.run_turn(
            prompt,
            session_id=args.session,
            execution_target=exec_target,
            command_mode=cmd_mode,
        )
        _print_turn(result)
    finally:
        if service.command_executor is not None:
            await service.command_executor.shutdown()
        if registered_mcp_tools:
            service.unregister_tools(registered_mcp_tools)
        if mcp_manager is not None:
            await mcp_manager.shutdown()


def run_cli() -> None:
    setup_logging()
    args = parse_args()
    asyncio.run(_async_main(args))
