"""项目全局配置：按分组读取 .env，集中管理多模型、外部中间件与循环预算参数。"""

from __future__ import annotations

import os
from pathlib import Path
from pydantic import BaseModel, Field


def _load_dotenv(env_path: Path = Path(".env")) -> None:
    """零依赖读取本地 .env 文件（已存在的系统环境变量优先）。"""
    if not env_path.exists():
        return
    for raw_line in env_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


class ProviderEndpoint(BaseModel):
    """单个 OpenAI 兼容模型提供方的连接配置。"""

    name: str
    api_key: str = ""
    base_url: str = ""
    default_model: str = ""

    @property
    def is_configured(self) -> bool:
        return bool(self.api_key and self.api_key != "your_api_key_here" and self.base_url)


class InfraSettings(BaseModel):
    """外部存储与中间件地址（Mongo / Redis / Milvus / MySQL / OSS）。"""

    mongo_url: str = ""
    mongo_db: str = "myagent"
    redis_url: str = ""
    milvus_url: str = ""
    database_url: str = ""

    oss_endpoint: str = ""
    oss_bucket: str = ""
    oss_access_key_id: str = ""
    oss_access_key_secret: str = ""


class ToolSettings(BaseModel):
    """外部工具与检索服务配置。"""

    searxng_base_url: str = ""
    tavily_api_key: str = ""
    web_search_cache_ttl: int = Field(default=900, ge=0)
    web_fetch_timeout: float = Field(default=15.0, gt=0)
    web_fetch_max_bytes: int = Field(default=2 * 1024 * 1024, ge=4096)
    jina_reader_enabled: bool = True
    builtin_eager_tools: str = "web_search,fetch_webpage"
    amap_api_key: str = ""
    amap_mcp_url: str = ""
    amap_eager_tools: str = "maps_weather"
    mcp_timeout: float = Field(default=20.0, gt=0)
    myagent_mcp_token: str = ""
    mcp_dashscope_base_url: str = ""
    mineru_api_key: str = ""
    github_token: str = ""
    commerce_api_base_url: str = ""


class LoopSettings(BaseModel):
    """循环决策链预算与防死循环守卫阈值。"""

    max_cycles: int = Field(default=12, ge=1)
    max_backtracks: int = Field(default=3, ge=0)
    max_repeat_actions: int = Field(default=2, ge=2)
    max_stagnant_steps: int = Field(default=3, ge=2)


class ContextSettings(BaseModel):
    """本地按用户/日期记忆、上下文滚动压缩与自定义扩展预算配置。"""

    default_user_id: str = "default"
    compress_trigger_messages: int = Field(default=24, ge=4)
    compress_trigger_chars: int = Field(default=12000, ge=500)
    compress_keep_recent: int = Field(default=10, ge=2)
    memory_recent_days: int = Field(default=2, ge=0)
    customization_token_budget: int = Field(default=20000, ge=100)


class GatewaySettings(BaseModel):
    """模型网关资源限额（参考 model-gateway：并发信号量、每分钟频率、超时）。"""

    max_concurrent: int = Field(default=4, ge=1)
    requests_per_minute: int = Field(default=60, ge=1)
    max_output_tokens: int = Field(default=8192, ge=1)
    upstream_timeout: float = Field(default=60.0, gt=0)


class AuthSettings(BaseModel):
    """用户认证、JWT 令牌、PostgreSQL 用户库与 SMTP 邮件验证码配置。"""

    enabled: bool = False
    invite_code_required: bool = True
    admin_emails: list[str] = Field(default_factory=list)
    postgres_url: str = ""
    jwt_secret: str = ""
    jwt_expire_minutes: int = Field(default=1440, ge=5)
    code_expire_minutes: int = Field(default=10, ge=1)
    code_cooldown_seconds: int = Field(default=60, ge=0)
    smtp_host: str = "smtp.gmail.com"
    smtp_port: int = Field(default=465, ge=1, le=65535)
    smtp_user: str = "yhy20050216@gmail.com"
    smtp_password: str = ""
    smtp_from_name: str = "MyAgent"

    def is_admin_email(self, email: str) -> bool:
        target = email.strip().lower()
        return bool(target and target in {e.strip().lower() for e in self.admin_emails if e.strip()})


class ShellSettings(BaseModel):
    """命令执行、云端 Docker 沙箱与本地反向隧道 Runner 配置。"""

    enabled: bool = True
    sandbox_enabled: bool = True
    sandbox_image: str = "myagent-sandbox:latest"
    sandbox_memory: str = "512m"
    sandbox_cpus: float = Field(default=1.0, gt=0)
    sandbox_pids_limit: int = Field(default=96, ge=16)
    sandbox_tmpfs_size: str = "128m"
    sandbox_max_containers: int = Field(default=4, ge=1)
    sandbox_max_per_user: int = Field(default=1, ge=1)
    sandbox_idle_ttl_seconds: int = Field(default=600, ge=30)
    sandbox_network: str = "none"

    local_runner_enabled: bool = True
    runner_token_ttl_seconds: int = Field(default=600, ge=30)

    # 宿主机回退默认严格关闭，开启后也仅允许管理员（is_admin=True）使用
    host_enabled: bool = False
    host_allowed_roots: list[str] = Field(default_factory=list)

    timeout_seconds: int = Field(default=30, ge=1, le=300)
    max_output_chars: int = Field(default=8000, ge=500)
    approval_timeout_seconds: int = Field(default=120, ge=5, le=600)


class WebSettings(BaseModel):
    """Web 服务对外暴露面与公网防刷限流配置。"""

    docs_enabled: bool = True
    auth_rate_limit_window_seconds: int = Field(default=60, ge=5, le=3600)
    auth_code_ip_limit: int = Field(default=6, ge=1, le=1000)
    auth_submit_ip_limit: int = Field(default=20, ge=1, le=5000)


class Settings(BaseModel):
    # 默认模型配置（向后兼容旧字段名）
    llm_api_key: str = ""
    llm_base_url: str = "https://dashscope.aliyuncs.com/compatible-mode/v1"
    llm_model: str = "qwen-flash"
    llm_timeout: float = 60.0

    # 多模型提供方映射：可按节点分别指定（如 Planner 用 deepseek，Actor 用 dashscope/qwen-flash）
    providers: dict[str, ProviderEndpoint] = Field(default_factory=dict)

    # 外部组件 / 工具 / 循环预算 / 上下文与记忆 / 模型网关 / 用户认证 / 命令沙箱 / Web 安全
    infra: InfraSettings = Field(default_factory=InfraSettings)
    tools: ToolSettings = Field(default_factory=ToolSettings)
    loop: LoopSettings = Field(default_factory=LoopSettings)
    context: ContextSettings = Field(default_factory=ContextSettings)
    gateway: GatewaySettings = Field(default_factory=GatewaySettings)
    auth: AuthSettings = Field(default_factory=AuthSettings)
    shell: ShellSettings = Field(default_factory=ShellSettings)
    web: WebSettings = Field(default_factory=WebSettings)

    # 便捷属性，兼容旧代码直接访问 settings.max_cycles 等
    @property
    def max_cycles(self) -> int:
        return self.loop.max_cycles

    @property
    def max_backtracks(self) -> int:
        return self.loop.max_backtracks

    @property
    def max_repeat_actions(self) -> int:
        return self.loop.max_repeat_actions

    @property
    def max_stagnant_steps(self) -> int:
        return self.loop.max_stagnant_steps

    def get_provider(self, name: str = "default") -> ProviderEndpoint:
        if name not in self.providers:
            supported = ", ".join(sorted(self.providers.keys()))
            raise KeyError(f"未知模型提供方 '{name}'，可选: {supported}")
        return self.providers[name]

    @classmethod
    def from_env(cls, env_path: Path = Path(".env")) -> Settings:
        _load_dotenv(env_path)

        default_model = os.getenv("LLM_MODEL") or os.getenv("LLM_DEFAULT_MODEL") or "qwen3.8-flash"
        default_base_url = (
            os.getenv("LLM_BASE_URL")
            or os.getenv("DASHSCOPE_BASE_URL")
            or "https://dashscope.aliyuncs.com/compatible-mode/v1"
        )
        default_api_key = os.getenv("LLM_API_KEY") or os.getenv("DASHSCOPE_API_KEY") or ""

        providers = {
            "default": ProviderEndpoint(
                name="default",
                api_key=default_api_key,
                base_url=default_base_url,
                default_model=default_model,
            ),
            "dashscope": ProviderEndpoint(
                name="dashscope",
                api_key=os.getenv("DASHSCOPE_API_KEY", ""),
                base_url=os.getenv("DASHSCOPE_BASE_URL", "https://dashscope.aliyuncs.com/compatible-mode/v1"),
                default_model=os.getenv("LLM_DEFAULT_MODEL", "qwen3.8-flash"),
            ),
            "deepseek": ProviderEndpoint(
                name="deepseek",
                api_key=os.getenv("DEEPSEEK_API_KEY", ""),
                base_url=os.getenv("DEEPSEEK_BASE_URL", "https://api.deepseek.com/v1"),
                default_model=os.getenv("DEEPSEEK_MODEL", "deepseek-v4-pro"),
            ),
            "glm": ProviderEndpoint(
                name="glm",
                api_key=os.getenv("GLM_API_KEY", ""),
                base_url=os.getenv("GLM_BASE_URL", "https://open.bigmodel.cn/api/paas/v4"),
                default_model=os.getenv("GLM_MODEL", "glm-5.4"),
            ),
            "gemini": ProviderEndpoint(
                name="gemini",
                api_key=os.getenv("GEMINI_API_KEY", ""),
                base_url=os.getenv(
                    "GEMINI_BASE_URL",
                    "https://generativelanguage.googleapis.com/v1beta/openai",
                ),
                default_model=os.getenv("GEMINI_MODEL", "gemini-4-neon"),
            ),
            "openai": ProviderEndpoint(
                name="openai",
                api_key=os.getenv("OPENAI_API_KEY", ""),
                base_url=os.getenv("OPENAI_BASE_URL", "https://api.openai.com/v1"),
                default_model=os.getenv("OPENAI_MODEL", "gpt-4o-mini"),
            ),
        }

        infra = InfraSettings(
            mongo_url=os.getenv("MONGO_URL", ""),
            mongo_db=os.getenv("MONGO_DB", "myagent"),
            redis_url=os.getenv("REDIS_URL", ""),
            milvus_url=os.getenv("MILVUS_URL", ""),
            database_url=os.getenv("DATABASE_URL", ""),
            oss_endpoint=os.getenv("ALIOSS_ENDPOINT", ""),
            oss_bucket=os.getenv("ALIOSS_BUCKET_NAME") or os.getenv("ALIYUN_OSS_BUCKET", ""),
            oss_access_key_id=os.getenv("ALIOSS_ACCESS_KEY_ID") or os.getenv("ALIYUN_OSS_API_ID", ""),
            oss_access_key_secret=os.getenv("ALIOSS_ACCESS_KEY_SECRET") or os.getenv("ALIYUN_OSS_API_KEY", ""),
        )

        def _env_bool(name: str, default: bool) -> bool:
            raw = os.getenv(name)
            if raw is None or not raw.strip():
                return default
            return raw.strip().lower() in ("1", "true", "yes", "on")

        tools = ToolSettings(
            searxng_base_url=os.getenv("SEARXNG_BASE_URL", "").strip().rstrip("/"),
            tavily_api_key=os.getenv("TAVILY_API_KEY", ""),
            web_search_cache_ttl=int(os.getenv("WEB_SEARCH_CACHE_TTL", "900")),
            web_fetch_timeout=float(os.getenv("WEB_FETCH_TIMEOUT", "15.0")),
            web_fetch_max_bytes=int(os.getenv("WEB_FETCH_MAX_BYTES", str(2 * 1024 * 1024))),
            jina_reader_enabled=_env_bool("JINA_READER_ENABLED", True),
            builtin_eager_tools=os.getenv(
                "BUILTIN_EAGER_TOOLS",
                "web_search,fetch_webpage",
            ).strip(),
            amap_api_key=os.getenv("AMAP_API_KEY") or os.getenv("GAODE_API_KEY", ""),
            amap_mcp_url=os.getenv("AMAP_MCP_URL", ""),
            amap_eager_tools=os.getenv("AMAP_EAGER_TOOLS", "maps_weather").strip(),
            mcp_timeout=float(os.getenv("MCP_TIMEOUT", "20.0")),
            myagent_mcp_token=os.getenv("MYAGENT_MCP_TOKEN", "").strip(),
            mcp_dashscope_base_url=os.getenv("MCP_DASHSCOPE_BASE_URL", ""),
            mineru_api_key=os.getenv("MINERU_API_KEY", ""),
            github_token=os.getenv("GITHUB_TOKEN", ""),
            commerce_api_base_url=os.getenv("COMMERCE_API_BASE_URL", ""),
        )

        loop = LoopSettings(
            max_cycles=int(os.getenv("MAX_CYCLES", "12")),
            max_backtracks=int(os.getenv("MAX_BACKTRACKS", "3")),
            max_repeat_actions=int(os.getenv("MAX_REPEAT_ACTIONS", "2")),
            max_stagnant_steps=int(os.getenv("MAX_STAGNANT_STEPS", "3")),
        )

        context = ContextSettings(
            default_user_id=os.getenv("DEFAULT_USER_ID", "default"),
            compress_trigger_messages=int(os.getenv("COMPRESS_TRIGGER_MESSAGES", "24")),
            compress_trigger_chars=int(os.getenv("COMPRESS_TRIGGER_CHARS", "12000")),
            compress_keep_recent=int(os.getenv("COMPRESS_KEEP_RECENT", "10")),
            memory_recent_days=int(os.getenv("MEMORY_RECENT_DAYS", "2")),
            customization_token_budget=int(os.getenv("CUSTOMIZATION_TOKEN_BUDGET", "20000")),
        )

        llm_timeout = float(os.getenv("LLM_TIMEOUT", "60.0"))
        gateway = GatewaySettings(
            max_concurrent=int(os.getenv("GATEWAY_MAX_CONCURRENT", "4")),
            requests_per_minute=int(os.getenv("GATEWAY_REQUESTS_PER_MINUTE", "60")),
            max_output_tokens=int(os.getenv("GATEWAY_MAX_OUTPUT_TOKENS", "8192")),
            upstream_timeout=float(os.getenv("GATEWAY_UPSTREAM_TIMEOUT_SECONDS", str(llm_timeout))),
        )

        raw_db_url = os.getenv("DATABASE_URL", "").strip()
        pg_url = (
            os.getenv("AUTH_DATABASE_URL", "").strip()
            or os.getenv("POSTGRES_URL", "").strip()
            or (raw_db_url if raw_db_url.startswith(("postgres://", "postgresql://", "postgresql+")) else "")
        )
        auth_enabled = os.getenv("AUTH_ENABLED", "").strip().lower() in ("1", "true", "yes", "on")
        qq_user = os.getenv("QQMAIL_USER", "").strip() or os.getenv("QQ_EMAIL", "").strip()
        qq_password = (
            os.getenv("QQMAIL_PASSWORD", "").strip()
            or os.getenv("QQ_SMTP_PASSWORD", "").strip()
            or os.getenv("qqmail_password", "").strip()
        )
        explicit_smtp_host = os.getenv("SMTP_HOST", "").strip()
        explicit_smtp_user = os.getenv("SMTP_USER", "").strip()
        explicit_smtp_password = os.getenv("SMTP_PASSWORD", "").strip()

        if explicit_smtp_password:
            smtp_user = explicit_smtp_user or qq_user or os.getenv("GMAIL_USER", "").strip() or "yhy20050216@gmail.com"
            smtp_password = explicit_smtp_password
            smtp_host = explicit_smtp_host or ("smtp.qq.com" if smtp_user.lower().endswith("@qq.com") else "smtp.gmail.com")
        elif qq_password:
            smtp_user = qq_user or explicit_smtp_user
            smtp_password = qq_password
            smtp_host = explicit_smtp_host or "smtp.qq.com"
        else:
            smtp_user = explicit_smtp_user or os.getenv("GMAIL_USER", "").strip() or "yhy20050216@gmail.com"
            smtp_password = os.getenv("GMAIL_PASSWORD", "").strip() or os.getenv("gmail_password", "").strip()
            smtp_host = explicit_smtp_host or "smtp.gmail.com"

        raw_admin_emails = os.getenv("ADMIN_EMAILS", "").strip()
        admin_emails = sorted(
            {item.strip().lower() for item in raw_admin_emails.split(",") if item.strip()}
        )

        auth = AuthSettings(
            enabled=auth_enabled,
            invite_code_required=_env_bool("AUTH_INVITE_CODE_REQUIRED", True),
            admin_emails=admin_emails,
            postgres_url=pg_url,
            jwt_secret=os.getenv("JWT_SECRET_KEY", "").strip(),
            jwt_expire_minutes=int(os.getenv("JWT_EXPIRE_MINUTES", "1440")),
            code_expire_minutes=int(os.getenv("AUTH_CODE_EXPIRE_MINUTES", "10")),
            code_cooldown_seconds=int(os.getenv("AUTH_CODE_COOLDOWN_SECONDS", "60")),
            smtp_host=smtp_host,
            smtp_port=int(os.getenv("SMTP_PORT", "465")),
            smtp_user=smtp_user,
            smtp_password=smtp_password,
            smtp_from_name=os.getenv("SMTP_FROM_NAME", "MyAgent").strip() or "MyAgent",
        )

        raw_host_roots = os.getenv("SHELL_HOST_ALLOWED_ROOTS", "").strip()
        host_allowed_roots = [
            item.strip() for item in raw_host_roots.split(",") if item.strip()
        ]
        shell = ShellSettings(
            enabled=_env_bool("SHELL_TOOL_ENABLED", True),
            sandbox_enabled=_env_bool("SHELL_SANDBOX_ENABLED", True),
            sandbox_image=os.getenv("SHELL_SANDBOX_IMAGE", "myagent-sandbox:latest").strip()
            or "myagent-sandbox:latest",
            sandbox_memory=os.getenv("SHELL_SANDBOX_MEMORY", "512m").strip() or "512m",
            sandbox_cpus=float(os.getenv("SHELL_SANDBOX_CPUS", "1.0")),
            sandbox_pids_limit=int(os.getenv("SHELL_SANDBOX_PIDS_LIMIT", "96")),
            sandbox_tmpfs_size=os.getenv("SHELL_SANDBOX_TMPFS_SIZE", "128m").strip() or "128m",
            sandbox_max_containers=int(os.getenv("SHELL_SANDBOX_MAX_CONTAINERS", "4")),
            sandbox_max_per_user=int(os.getenv("SHELL_SANDBOX_MAX_PER_USER", "1")),
            sandbox_idle_ttl_seconds=int(os.getenv("SHELL_SANDBOX_IDLE_TTL_SECONDS", "600")),
            sandbox_network=os.getenv("SHELL_SANDBOX_NETWORK", "none").strip() or "none",
            local_runner_enabled=_env_bool("SHELL_LOCAL_RUNNER_ENABLED", True),
            runner_token_ttl_seconds=int(os.getenv("RUNNER_TOKEN_TTL_SECONDS", "600")),
            host_enabled=_env_bool("SHELL_HOST_ENABLED", False),
            host_allowed_roots=host_allowed_roots,
            timeout_seconds=int(os.getenv("SHELL_TIMEOUT_SECONDS", "30")),
            max_output_chars=int(os.getenv("SHELL_MAX_OUTPUT_CHARS", "8000")),
            approval_timeout_seconds=int(os.getenv("SHELL_APPROVAL_TIMEOUT_SECONDS", "120")),
        )

        web = WebSettings(
            docs_enabled=_env_bool("WEB_DOCS_ENABLED", True),
            auth_rate_limit_window_seconds=int(os.getenv("AUTH_RATE_LIMIT_WINDOW_SECONDS", "60")),
            auth_code_ip_limit=int(os.getenv("AUTH_CODE_IP_LIMIT", "6")),
            auth_submit_ip_limit=int(os.getenv("AUTH_SUBMIT_IP_LIMIT", "20")),
        )

        return cls(
            llm_api_key=default_api_key,
            llm_base_url=default_base_url,
            llm_model=default_model,
            llm_timeout=llm_timeout,
            providers=providers,
            infra=infra,
            tools=tools,
            loop=loop,
            context=context,
            gateway=gateway,
            auth=auth,
            shell=shell,
            web=web,
        )

    def masked_summary(self) -> dict[str, dict[str, str]]:
        """返回完全脱敏的配置体检摘要（绝不输出明文密钥）。"""
        return {
            "providers": {
                name: (f"ready (model={ep.default_model})" if ep.is_configured else "not configured")
                for name, ep in self.providers.items()
            },
            "infra": {
                "mongo": self.infra.mongo_url or "not configured",
                "redis": self.infra.redis_url or "not configured",
                "milvus": self.infra.milvus_url or "not configured",
                "mysql": "configured" if self.infra.database_url else "not configured",
                "oss": f"{self.infra.oss_endpoint}/{self.infra.oss_bucket}"
                if self.infra.oss_endpoint
                else "not configured",
            },
            "tools": {
                "searxng": self.tools.searxng_base_url or "not configured",
                "tavily": "configured" if self.tools.tavily_api_key else "not configured",
                "jina_reader": "enabled" if self.tools.jina_reader_enabled else "disabled",
                "builtin_eager_tools": self.tools.builtin_eager_tools or "*",
                "amap_mcp": "configured"
                if (
                    (self.tools.amap_api_key and self.tools.amap_api_key != "your_amap_api_key_here")
                    or self.tools.amap_mcp_url
                )
                else "not configured",
                "myagent_mcp_auth": "bearer token configured" if self.tools.myagent_mcp_token else "open (localhost)",
                "mcp_websearch": self.tools.mcp_dashscope_base_url or "not configured",
                "mineru": "configured" if self.tools.mineru_api_key else "not configured",
                "github": "configured" if self.tools.github_token else "not configured",
                "commerce_api": self.tools.commerce_api_base_url or "not configured",
            },
            "auth": {
                "enabled": "true" if self.auth.enabled else "false",
                "invite_code_required": "true" if self.auth.invite_code_required else "false",
                "admin_count": str(len(self.auth.admin_emails)),
                "postgres": "configured" if self.auth.postgres_url else "not configured",
                "jwt_secret": "configured" if self.auth.jwt_secret else "ephemeral (set JWT_SECRET_KEY in prod)",
                "smtp": f"configured ({self.auth.smtp_host} / {self.auth.smtp_user or 'missing SMTP_USER'})"
                if self.auth.smtp_password
                else "not configured",
            },
            "shell": {
                "enabled": "true" if self.shell.enabled else "false",
                "docker_sandbox": f"enabled ({self.shell.sandbox_image}, mem={self.shell.sandbox_memory}, max={self.shell.sandbox_max_containers})"
                if self.shell.sandbox_enabled
                else "disabled",
                "local_runner": "enabled" if self.shell.local_runner_enabled else "disabled",
                "host_fallback": "enabled (admin only)" if self.shell.host_enabled else "disabled",
            },
            "web": {
                "docs_enabled": "true" if self.web.docs_enabled else "false",
                "auth_rate_limit": f"code={self.web.auth_code_ip_limit}/submit={self.web.auth_submit_ip_limit} per {self.web.auth_rate_limit_window_seconds}s",
            },
        }
