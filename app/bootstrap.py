"""为命令行和 Web 入口装配 Agent 服务与统一模型网关。"""

from pathlib import Path

from app.adapters.auth import (
    GmailSmtpEmailSender,
    InMemoryAuthStore,
    InMemoryEmailSender,
    PostgresAuthStore,
)
from app.adapters.context import HeuristicContextCompressor, LLMContextCompressor
from app.adapters.gateway import (
    InMemoryModelRegistry,
    InMemoryUsageStore,
    LocalFileModelRegistry,
    LocalFileUsageStore,
    ModelGateway,
)
from app.adapters.mcp import build_default_mcp_providers
from app.adapters.review import ApprovalBroker, WebToolReviewer
from app.adapters.storage import (
    InMemoryCustomizationStore,
    InMemoryFileStorage,
    InMemoryMemoryStore,
    InMemorySessionStore,
    InMemorySideChatStore,
    JsonFileSessionStore,
    JsonFileSideChatStore,
    LocalFileCustomizationStore,
    LocalFileMemoryStore,
    LocalFileStorage,
    MongoSessionStore,
)
from app.adapters.tools import CompositeCommandExecutor, build_default_tools
from app.application import (
    AgentService,
    AuthService,
    AuthStore,
    ContextCompressor,
    CustomizationStore,
    EmailSender,
    FileStorage,
    MemoryStore,
    SessionStore,
    SideChatStore,
)
from app.config import Settings


def build_agent_service(
    settings: Settings,
    *,
    offline: bool = False,
    provider: str = "default",
    storage: str = "file",
    user_id: str | None = None,
    approve_interactive: bool = False,
    data_dir: Path | str = Path(".data"),
) -> tuple[AgentService, str]:
    active_user = (user_id or settings.context.default_user_id or "default").strip() or "default"

    session_store: SessionStore
    side_chat_store: SideChatStore
    file_storage: FileStorage
    memory_store: MemoryStore
    customization_store: CustomizationStore
    if storage == "memory":
        session_store = InMemorySessionStore()
        side_chat_store = InMemorySideChatStore(user_id=active_user)
        file_storage = InMemoryFileStorage(user_id=active_user)
        memory_store = InMemoryMemoryStore(user_id=active_user)
        customization_store = InMemoryCustomizationStore(user_id=active_user)
        usage_store = InMemoryUsageStore(user_id=active_user)
        model_registry = InMemoryModelRegistry(user_id=active_user)
    elif storage == "mongo":
        session_store = MongoSessionStore(
            mongo_url=settings.infra.mongo_url,
            db_name=settings.infra.mongo_db,
        )
        side_chat_store = JsonFileSideChatStore(base_dir=data_dir, user_id=active_user)
        file_storage = LocalFileStorage(base_dir=data_dir, user_id=active_user)
        memory_store = LocalFileMemoryStore(base_dir=data_dir, user_id=active_user)
        customization_store = LocalFileCustomizationStore(base_dir=data_dir, user_id=active_user)
        usage_store = LocalFileUsageStore(base_dir=data_dir, user_id=active_user)
        model_registry = LocalFileModelRegistry(base_dir=data_dir, user_id=active_user)
    else:
        session_store = JsonFileSessionStore(base_dir=data_dir, user_id=active_user)
        side_chat_store = JsonFileSideChatStore(base_dir=data_dir, user_id=active_user)
        file_storage = LocalFileStorage(base_dir=data_dir, user_id=active_user)
        memory_store = LocalFileMemoryStore(base_dir=data_dir, user_id=active_user)
        customization_store = LocalFileCustomizationStore(base_dir=data_dir, user_id=active_user)
        usage_store = LocalFileUsageStore(base_dir=data_dir, user_id=active_user)
        model_registry = LocalFileModelRegistry(base_dir=data_dir, user_id=active_user)

    has_any_provider = any(ep.is_configured for ep in settings.providers.values()) or bool(model_registry.list_all())
    use_offline = offline or not has_any_provider
    gateway = ModelGateway(
        settings=settings,
        default_provider=provider,
        offline=use_offline,
        usage_store=usage_store,
        model_registry=model_registry,
        file_storage=file_storage,
    )
    model_label = gateway.default_label if not (not offline and not has_any_provider) else "mock/offline (未检测到有效 API Key)"

    context_compressor: ContextCompressor
    if use_offline:
        context_compressor = HeuristicContextCompressor()
    else:
        context_compressor = LLMContextCompressor(model_client=gateway)

    command_executor = CompositeCommandExecutor.from_settings(settings, data_dir=data_dir)
    approval_broker = ApprovalBroker(default_timeout_seconds=settings.shell.approval_timeout_seconds)
    reviewer = WebToolReviewer(
        broker=approval_broker,
        sandbox_checker=command_executor.is_cloud_sandbox_available,
        cli_interactive=approve_interactive,
        approval_timeout_seconds=settings.shell.approval_timeout_seconds,
    )

    service = AgentService(
        model_client=gateway,
        session_store=session_store,
        side_chat_store=side_chat_store,
        file_storage=file_storage,
        command_executor=command_executor,
        tool_reviewer=reviewer,
        tools=build_default_tools(
            settings,
            memory_store=memory_store,
            customization_store=customization_store,
            file_storage=file_storage,
            command_executor=command_executor,
            user_id=active_user,
        ),
        user_id=active_user,
        memory_store=memory_store,
        customization_store=customization_store,
        customization_token_budget=settings.context.customization_token_budget,
        mcp_providers=build_default_mcp_providers(settings, offline=offline),
        context_compressor=context_compressor,
        max_cycles=settings.max_cycles,
        max_repeat_calls=settings.max_repeat_actions,
        compress_trigger_messages=settings.context.compress_trigger_messages,
        compress_trigger_chars=settings.context.compress_trigger_chars,
        compress_keep_recent=settings.context.compress_keep_recent,
        memory_recent_days=settings.context.memory_recent_days,
    )
    return service, model_label


def build_auth_service(
    settings: Settings,
    *,
    offline: bool = False,
    auth_store: AuthStore | None = None,
    email_sender: EmailSender | None = None,
) -> AuthService | None:
    """按配置装配 JWT + PostgreSQL + Gmail SMTP 认证服务。

    - 显式传入 `auth_store` 或 `settings.auth.postgres_url` 时优先使用 PostgreSQL 存储；
    - 仅开启 `AUTH_ENABLED=true` 且未配 PostgreSQL（或 `--offline`）时退化为内存存储，便于无库验证。
    """
    if auth_store is None and not settings.auth.enabled and not settings.auth.postgres_url:
        return None

    active_store: AuthStore
    if auth_store is not None:
        active_store = auth_store
    elif settings.auth.postgres_url and not offline:
        active_store = PostgresAuthStore(settings.auth.postgres_url)
    else:
        active_store = InMemoryAuthStore()

    active_sender: EmailSender
    if email_sender is not None:
        active_sender = email_sender
    elif offline or not settings.auth.smtp_password:
        active_sender = InMemoryEmailSender()
    else:
        active_sender = GmailSmtpEmailSender(
            smtp_user=settings.auth.smtp_user,
            smtp_password=settings.auth.smtp_password,
            smtp_host=settings.auth.smtp_host,
            smtp_port=settings.auth.smtp_port,
            from_name=settings.auth.smtp_from_name,
        )

    return AuthService(
        auth_store=active_store,
        email_sender=active_sender,
        jwt_secret=settings.auth.jwt_secret,
        access_token_expire_minutes=settings.auth.jwt_expire_minutes,
        code_expire_minutes=settings.auth.code_expire_minutes,
        code_cooldown_seconds=settings.auth.code_cooldown_seconds,
        invite_code_required=settings.auth.invite_code_required,
    )
