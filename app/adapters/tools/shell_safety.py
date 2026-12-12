"""命令执行安全底线：环境变量净化、输出脱敏、灾难级命令硬拦截、只读判定与前缀匹配。

此模块中的硬底线（环境变量净化、输出密钥脱敏、灾难级命令拦截）在所有模式（含 Turbo）下均强制生效。
"""

from __future__ import annotations

import base64
import os
import re
import shlex
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any, Iterable, Mapping

# 子进程环境变量剔除关键词（防止将宿主 .env 中的密钥泄露给模型或子进程）
_SENSITIVE_ENV_KEYWORDS: tuple[str, ...] = (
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
    "MILVUS_URL",
    "ALIOSS_",
    "ALIYUN_",
    "OSS_ACCESS",
    "SMTP_",
    "GMAIL_",
    "QQMAIL_",
    "JWT_",
    "AWS_ACCESS",
    "AWS_SECRET",
    "DASHSCOPE_",
    "DEEPSEEK_",
    "OPENAI_",
    "GEMINI_",
    "GLM_",
    "TAVILY_",
    "AMAP_",
    "GAODE_",
    "MINERU_",
    "GITHUB_",
    "MYAGENT_MCP_TOKEN",
)

# 输出脱敏规则（回传给大模型前自动抹除常见密钥与连接串凭据）
_SECRET_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"\bsk-[A-Za-z0-9_-]{12,}\b"), "[REDACTED_API_KEY]"),
    (re.compile(r"\bgh[pousr]_[A-Za-z0-9_]{16,}\b"), "[REDACTED_GITHUB_TOKEN]"),
    (re.compile(r"\bAIza[0-9A-Za-z\-_]{20,}\b"), "[REDACTED_GOOGLE_KEY]"),
    (re.compile(r"(?i)\b(Bearer\s+)[A-Za-z0-9._\-]{16,}"), r"\1[REDACTED_TOKEN]"),
    (
        re.compile(r"\b((?:postgres(?:ql)?|mysql(?:\+\w+)?|mongodb(?:\+srv)?|redis|amqp)://[^:\s/@]+:)([^@\s/]+)(@)"),
        r"\1[REDACTED]\3",
    ),
    (
        re.compile(
            r"(?im)\b([A-Z0-9_]*(?:API_KEY|SECRET|PASSWORD|PASSWD|TOKEN|PRIVATE_KEY)[A-Z0-9_]*\s*[=:]\s*)([^\s'\"`]+|['\"][^'\"]+['\"])"
        ),
        r"\1[REDACTED]",
    ),
)

# 灾难级命令硬拦截（即使在 Turbo 模式下也不可绕过）
_CATASTROPHIC_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (
        re.compile(r"(?i)(?:^|[;&|]\s*)rm\s+(?:-[^\n]*\s+)?(?:--no-preserve-root\b|/(?:\*|\s|$)|~(?:/\*|\s|$))"),
        "命中高危根目录/主目录递归删除指令（rm）",
    ),
    (
        re.compile(r"(?i)\brm\s+-[a-z]*r[a-z]*f[a-z]*\s+(?:/\s*$|/\*|/\s|~\s*$|~/\*)"),
        "命中 rm -rf 根路径/主目录删除指令",
    ),
    (
        re.compile(r"(?i)\brm\s+-[a-z]*f[a-z]*r[a-z]*\s+(?:/\s*$|/\*|/\s|~\s*$|~/\*)"),
        "命中 rm -fr 根路径/主目录删除指令",
    ),
    (
        re.compile(r"(?i)\b(?:mkfs(?:\.\w+)?|fdisk|parted|wipefs|diskpart)\b"),
        "命中磁盘分区/格式化指令",
    ),
    (
        re.compile(r"(?i)\bformat\s+[a-z]:"),
        "命中 Windows 磁盘格式化指令",
    ),
    (
        re.compile(r"(?i)\bdd\s+[^\n]*\bof=/dev/(?:sd[a-z]|nvme\d+n\d+|vd[a-z]|hd[a-z]|xvd[a-z])"),
        "命中块设备覆写指令（dd of=/dev/...）",
    ),
    (
        re.compile(r":\(\)\s*\{\s*:\s*\|\s*:\s*&\s*\}\s*;\s*:"),
        "命中 Fork 炸弹指令",
    ),
    (
        re.compile(r"(?i)(?:^|[;&|]\s*)(?:shutdown|reboot|poweroff|halt|init\s+[06]|stop-computer|restart-computer)\b"),
        "命中系统关机/重启指令",
    ),
    (
        re.compile(r"(?i)\b(?:remove-item|ri|rd|rmdir|del|erase)\b[^\n]*\b[a-z]:\\+(?:\s|$|\*|windows|system32)"),
        "命中 Windows 系统盘根路径删除指令",
    ),
    (
        re.compile(r"(?i)(?:^|[;&|]\s*)(?:rd|rmdir)\s+(?:(?:/[sq]\s+){1,2})['\"]?[a-z]:\\+(?:\*|windows|system32|\s|['\"]|$)"),
        "命中 CMD 递归强制删除系统盘根目录指令（rd /s /q）",
    ),
    (
        re.compile(r"(?i)(?:^|[;&|]\s*)(?:del|erase)\s+(?:(?:/[fsq]\s+){1,3})['\"]?[a-z]:\\+(?:\*|windows|system32|\s|['\"]|$)"),
        "命中 CMD 强制删除系统盘文件指令（del /f /s /q）",
    ),
)

# 宿主机/本地模式下禁止直接读取敏感凭据文件
_HOST_SENSITIVE_FILE_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (
        re.compile(r"(?i)(?:^|[\s'\"/\\])\.env(?:\.local|\.prod|\.production)?(?:$|[\s'\"])"),
        "禁止直接读取或外泄宿主机 .env 密钥文件",
    ),
    (
        re.compile(r"(?i)(?:~|/root|/home/[^/\s]+|%userprofile%|\$env:userprofile)[/\\]\.ssh[/\\]id_"),
        "禁止直接读取宿主机 SSH 私钥文件",
    ),
)

# 禁止链式拼接/重定向/子命令替换的元字符（用于只读判定和前缀白名单匹配）
_SHELL_CHAIN_METACHARS = re.compile(r"(?:&&|\|\||[;|><`\n\r]|\$\(|(?<!\w)&(?!\w))")

# 严格只读单命令白名单（无链式拼接、无重定向时放行）
_SAFE_READONLY_FIRST_TOKENS: frozenset[str] = frozenset(
    {
        "ls",
        "ll",
        "dir",
        "pwd",
        "echo",
        "printf",
        "cat",
        "head",
        "tail",
        "wc",
        "stat",
        "file",
        "whoami",
        "hostname",
        "date",
        "uname",
        "uptime",
        "df",
        "du",
        "free",
        "which",
        "where",
        "type",
        "rg",
        "grep",
        "egrep",
        "fgrep",
        "findstr",
        "tree",
        "ipconfig",
        "tasklist",
        "systeminfo",
        "ver",
        "vol",
        "netstat",
        "get-childitem",
        "gci",
        "get-location",
        "gl",
        "get-content",
        "gc",
        "select-string",
        "get-date",
        "get-process",
        "gps",
        "get-service",
        "gsv",
        "get-item",
        "gi",
        "test-path",
        "get-computerinfo",
        "get-netipaddress",
    }
)

_SAFE_READONLY_TWO_TOKEN_PREFIXES: frozenset[tuple[str, str]] = frozenset(
    {
        ("git", "status"),
        ("git", "diff"),
        ("git", "log"),
        ("git", "show"),
        ("git", "branch"),
        ("git", "rev-parse"),
        ("git", "ls-files"),
        ("python", "--version"),
        ("python3", "--version"),
        ("py", "--version"),
        ("node", "--version"),
        ("npm", "--version"),
        ("uv", "--version"),
        ("docker", "--version"),
    }
)

# 具有有意义二级子命令的工具，提取前缀时保留两段（如 git status / python -m unittest）
_SUBCOMMAND_TOOLS: frozenset[str] = frozenset(
    {
        "git",
        "npm",
        "pnpm",
        "yarn",
        "uv",
        "pip",
        "pip3",
        "poetry",
        "cargo",
        "go",
        "docker",
        "kubectl",
        "dotnet",
    }
)


def build_sanitized_env(base_env: Mapping[str, str] | None = None) -> dict[str, str]:
    """构造过滤后的安全子进程环境变量，移除所有已知密钥与数据库连接串。"""
    source = os.environ if base_env is None else base_env
    cleaned: dict[str, str] = {}
    for key, value in source.items():
        upper = key.upper()
        if any(kw in upper for kw in _SENSITIVE_ENV_KEYWORDS):
            continue
        cleaned[key] = value
    cleaned.setdefault("PYTHONIOENCODING", "utf-8")
    cleaned.setdefault("PYTHONUTF8", "1")
    return cleaned


def redact_secrets(text: str) -> str:
    """对命令标准输出/错误输出进行常见密钥与凭据脱敏。"""
    if not text:
        return ""
    masked = text
    for pattern, repl in _SECRET_PATTERNS:
        masked = pattern.sub(repl, masked)
    return masked


def check_catastrophic_command(command: str, *, is_sandbox: bool = False) -> str | None:
    """检查命令是否命中不可绕过的灾难级硬拦截规则；命中返回拒绝原因，否则返回 None。"""
    raw = (command or "").strip()
    if not raw:
        return "命令不能为空。"
    for pattern, reason in _CATASTROPHIC_PATTERNS:
        if pattern.search(raw):
            return f"安全硬底线拦截：{reason}（即使在 Turbo 模式下也禁止执行）。"
    if not is_sandbox:
        for pattern, reason in _HOST_SENSITIVE_FILE_PATTERNS:
            if pattern.search(raw):
                return f"安全硬底线拦截：{reason}。"
    return None


def _tokenize_command(command: str) -> list[str]:
    """跨平台安全分词：保留 Windows 路径中的反斜杠，不被 POSIX 转义吞掉。"""
    raw = (command or "").strip()
    if not raw:
        return []
    try:
        tokens = shlex.split(raw, posix=False)
    except ValueError:
        tokens = raw.split()
    cleaned: list[str] = []
    for tok in tokens:
        if len(tok) >= 2 and tok[0] == tok[-1] and tok[0] in ("'", '"'):
            cleaned.append(tok[1:-1])
        else:
            cleaned.append(tok)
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
        raise ValueError(f"不支持的 shell 类型 `{shell}`，可选：auto / pwsh / powershell / cmd / bash / sh")
    return aliases[raw]


def encode_powershell_command(command: str) -> str:
    """将命令包装为 UTF-8 编码 + 透传原生退出码的 PowerShell UTF-16LE Base64 脚本。"""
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
    """优先按 UTF-8 解码；若启用 CMD 回退且 UTF-8 异常或出现替换符，则自动回退 GBK。"""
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


def build_shell_argv(command: str, shell: str) -> tuple[list[str], str, bool]:
    """根据目标 Shell 构造最稳妥的子进程参数列表，返回 (argv, normalized_shell, gbk_fallback)。"""
    norm = normalize_shell_name(shell)
    if norm == "auto":
        norm = "powershell" if sys.platform == "win32" else "bash"
    if norm == "pwsh":
        return (
            ["pwsh", "-NoProfile", "-NonInteractive", "-EncodedCommand", encode_powershell_command(command)],
            "pwsh",
            False,
        )
    if norm == "powershell":
        return (
            ["powershell", "-NoProfile", "-NonInteractive", "-EncodedCommand", encode_powershell_command(command)],
            "powershell",
            False,
        )
    if norm == "cmd":
        return (
            ["cmd.exe", "/d", "/s", "/c", f"chcp 65001 >nul & {command}"],
            "cmd",
            True,
        )
    if norm == "sh":
        return (["sh", "-lc", command], "sh", False)
    return (["bash", "-lc", command], "bash", False)


def detect_available_shells(platform_name: str | None = None) -> dict[str, Any]:
    """探测当前主机可用终端列表、默认 Shell 与版本信息。"""
    plat = (platform_name or sys.platform).lower()
    is_win = plat.startswith("win")
    candidates = ("pwsh", "powershell", "cmd", "bash") if is_win else ("bash", "sh", "pwsh")
    shells: list[str] = []
    for name in candidates:
        exe = f"{name}.exe" if (is_win and name in ("pwsh", "powershell", "cmd")) else name
        if shutil.which(exe) or shutil.which(name):
            shells.append(name)
    if not shells:
        shells = ["cmd"] if is_win else ["sh"]
    default_shell = shells[0]
    version = _probe_shell_version(default_shell)
    return {
        "shells": shells,
        "default_shell": default_shell,
        "shell_version": version,
    }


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
            ver = (proc.stdout or "").strip().splitlines()
            if ver:
                return f"PowerShell {ver[0].strip()}"
            return "PowerShell"
        if shell == "cmd":
            proc = subprocess.run(
                ["cmd.exe", "/d", "/c", "ver"],
                capture_output=True,
                timeout=3,
                check=False,
            )
            text = decode_shell_output(proc.stdout or b"", prefer_gbk_fallback=True).strip()
            return text.splitlines()[0].strip() if text else "CMD"
        if shell == "bash":
            proc = subprocess.run(
                ["bash", "--version"],
                capture_output=True,
                text=True,
                timeout=3,
                check=False,
            )
            first = (proc.stdout or "").strip().splitlines()
            return first[0].strip() if first else "bash"
    except Exception:  # noqa: BLE001
        pass
    return shell


def is_safe_readonly_command(command: str) -> bool:
    """严格判断是否为无副作用的纯只读命令（用于本地 Auto 模式自动放行）。"""
    raw = (command or "").strip()
    if not raw:
        return False
    if check_catastrophic_command(raw, is_sandbox=False) is not None:
        return False
    if _SHELL_CHAIN_METACHARS.search(raw):
        return False
    tokens = _tokenize_command(raw)
    if not tokens:
        return False
    first = Path(tokens[0]).name.lower()
    if first.endswith(".exe"):
        first = first[:-4]
    if first in _SAFE_READONLY_FIRST_TOKENS:
        return True
    if len(tokens) >= 2:
        second = tokens[1].lower()
        if (first, second) in _SAFE_READONLY_TWO_TOKEN_PREFIXES:
            return True
    return False


def extract_command_prefix(command: str) -> str:
    """提取用于「本会话信任此类命令」的规范前缀。"""
    tokens = _tokenize_command(command)
    if not tokens:
        return ""
    first = Path(tokens[0]).name.lower()
    if first.endswith(".exe"):
        first = first[:-4]
    if first in ("python", "python3", "py") and len(tokens) >= 3 and tokens[1] == "-m":
        return f"{first} -m {tokens[2].lower()}"
    if first in _SUBCOMMAND_TOOLS and len(tokens) >= 2 and not tokens[1].startswith("-"):
        return f"{first} {tokens[1].lower()}"
    return first


def matches_allowed_prefixes(command: str, prefixes: Iterable[str]) -> str | None:
    """判断命令是否匹配本会话已信任的前缀列表（严禁链式拼接绕过）。命中返回匹配的前缀。"""
    raw = (command or "").strip()
    if not raw or _SHELL_CHAIN_METACHARS.search(raw):
        return None
    normalized_prefixes = [str(p or "").strip().lower() for p in prefixes if str(p or "").strip()]
    if not normalized_prefixes:
        return None
    cmd_prefix = extract_command_prefix(raw).lower()
    tokens = _tokenize_command(raw)
    first_token = Path(tokens[0]).name.lower() if tokens else ""
    if first_token.endswith(".exe"):
        first_token = first_token[:-4]
    for allowed in normalized_prefixes:
        if cmd_prefix == allowed or first_token == allowed:
            return allowed
    return None


def truncate_text_head_tail(text: str, max_chars: int) -> tuple[str, bool]:
    """保留头尾的截断工具，防止超长日志撑爆模型上下文。"""
    if max_chars <= 0 or len(text) <= max_chars:
        return text, False
    head_len = max(100, int(max_chars * 0.35))
    tail_len = max(100, max_chars - head_len - 80)
    omitted = len(text) - head_len - tail_len
    if omitted <= 0:
        return text[:max_chars], True
    snippet = f"{text[:head_len]}\n\n... [已省略中间 {omitted} 字符] ...\n\n{text[-tail_len:]}"
    return snippet, True


def truncate_command_output(stdout: str, stderr: str, *, max_chars: int = 8000) -> tuple[str, str, bool]:
    """按总字符上限联合截断 stdout 与 stderr。"""
    total = len(stdout) + len(stderr)
    if total <= max_chars:
        return stdout, stderr, False
    if not stderr:
        s_out, trunc = truncate_text_head_tail(stdout, max_chars)
        return s_out, "", trunc
    if not stdout:
        s_err, trunc = truncate_text_head_tail(stderr, max_chars)
        return "", s_err, trunc
    err_budget = min(len(stderr), max(600, int(max_chars * 0.35)))
    out_budget = max(400, max_chars - err_budget)
    s_out, t1 = truncate_text_head_tail(stdout, out_budget)
    s_err, t2 = truncate_text_head_tail(stderr, err_budget)
    return s_out, s_err, (t1 or t2)


def resolve_confined_cwd(cwd: str | None, allowed_roots: Iterable[Path | str]) -> Path:
    """解析并强制校验工作目录不越出允许根目录列表（防路径穿越与符号链接逃逸）。"""
    roots = [Path(r).expanduser().resolve() for r in allowed_roots if str(r).strip()]
    if not roots:
        roots = [Path.cwd().resolve()]

    default_root = roots[0]
    raw = (cwd or "").strip()
    if not raw or raw in (".", "./"):
        return default_root

    candidate = Path(raw).expanduser()
    if not candidate.is_absolute():
        candidate = default_root / candidate
    resolved = candidate.resolve()

    for root in roots:
        try:
            if resolved == root or resolved.is_relative_to(root):
                return resolved
        except ValueError:
            continue

    roots_display = ", ".join(str(r) for r in roots)
    raise PermissionError(f"工作目录越界：`{resolved}` 不在允许目录范围内（允许：{roots_display}）。")
