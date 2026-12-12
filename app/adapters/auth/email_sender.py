"""邮件发送适配层：Gmail SMTP SSL 验证码发送器 + 内存测试发送器。

默认使用 Google 邮箱 SMTP SSL（`smtp.gmail.com:465`），自动读取 `.env` 中的：
- `SMTP_USER` / `GMAIL_USER`（默认 `yhy20050216@gmail.com`）
- `SMTP_PASSWORD` / `GMAIL_PASSWORD` / `gmail_password`（Gmail 应用专用密码）
"""

from __future__ import annotations

import asyncio
import logging
import smtplib
from dataclasses import dataclass
from email.header import Header
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from email.utils import formataddr

from app.domain import VerificationPurpose

logger = logging.getLogger(__name__)


def build_verification_email_message(
    *,
    from_email: str,
    from_name: str,
    to_email: str,
    code: str,
    purpose: VerificationPurpose,
    expires_minutes: int,
) -> MIMEMultipart:
    """构造同时包含纯文本与 HTML 的中文验证码邮件（注册 / 重置密码）。"""
    if purpose == VerificationPurpose.REGISTER:
        action_title = "邮箱注册验证码"
        action_desc = "你正在注册 MyAgent 账号，请使用下方 6 位验证码完成邮箱验证："
    else:
        action_title = "重置密码验证码"
        action_desc = "你正在申请重置 MyAgent 登录密码，请使用下方 6 位验证码完成身份验证："

    subject = f"[MyAgent] {action_title}：{code}"
    plain_body = (
        f"{action_desc}\n\n"
        f"验证码：{code}\n"
        f"有效期：{expires_minutes} 分钟（仅限单次使用）。\n\n"
        "如果这不是你本人操作，请直接忽略此邮件。"
    )
    html_body = f"""
    <div style="font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', sans-serif; max-width: 520px; margin: 0 auto; padding: 24px; color: #18181b;">
      <h2 style="margin: 0 0 12px; font-size: 20px;">MyAgent · {action_title}</h2>
      <p style="margin: 0 0 20px; line-height: 1.6; color: #3f3f46;">{action_desc}</p>
      <div style="background: #f4f4f5; border: 1px solid #e4e4e7; border-radius: 10px; padding: 18px; text-align: center; margin-bottom: 20px;">
        <span style="font-size: 32px; font-weight: 700; letter-spacing: 8px; color: #111827;">{code}</span>
      </div>
      <p style="margin: 0; font-size: 13px; color: #71717a;">
        验证码有效期为 <strong>{expires_minutes} 分钟</strong>，仅限单次使用。如非本人操作，请忽略此邮件。
      </p>
    </div>
    """.strip()

    msg = MIMEMultipart("alternative")
    msg["Subject"] = str(Header(subject, "utf-8"))
    msg["From"] = formataddr((str(Header(from_name, "utf-8")), from_email))
    msg["To"] = to_email
    msg.attach(MIMEText(plain_body, "plain", "utf-8"))
    msg.attach(MIMEText(html_body, "html", "utf-8"))
    return msg


class GmailSmtpEmailSender:
    """基于 Python 标准库 `smtplib.SMTP_SSL` 的 Gmail 邮件发送器（零额外依赖）。"""

    def __init__(
        self,
        *,
        smtp_user: str,
        smtp_password: str,
        smtp_host: str = "smtp.gmail.com",
        smtp_port: int = 465,
        from_name: str = "MyAgent",
        timeout: float = 15.0,
    ) -> None:
        self.smtp_host = smtp_host.strip() or "smtp.gmail.com"
        self.smtp_port = int(smtp_port)
        self.smtp_user = smtp_user.strip()
        self.smtp_password = smtp_password.strip()
        self.from_name = from_name.strip() or "MyAgent"
        self.timeout = float(timeout)

    @property
    def is_configured(self) -> bool:
        return bool(self.smtp_user and self.smtp_password)

    def _send_sync(self, to_email: str, msg: MIMEMultipart) -> None:
        if not self.is_configured:
            raise RuntimeError("未配置 Gmail 发件邮箱或应用专用密码（gmail_password / SMTP_PASSWORD）。")
        if self.smtp_port == 465:
            with smtplib.SMTP_SSL(self.smtp_host, self.smtp_port, timeout=self.timeout) as server:
                server.login(self.smtp_user, self.smtp_password)
                server.sendmail(self.smtp_user, [to_email], msg.as_string())
        else:
            with smtplib.SMTP(self.smtp_host, self.smtp_port, timeout=self.timeout) as server:
                server.ehlo()
                server.starttls()
                server.ehlo()
                server.login(self.smtp_user, self.smtp_password)
                server.sendmail(self.smtp_user, [to_email], msg.as_string())

    async def send_verification_email(
        self,
        *,
        to_email: str,
        code: str,
        purpose: VerificationPurpose,
        expires_minutes: int,
    ) -> None:
        msg = build_verification_email_message(
            from_email=self.smtp_user,
            from_name=self.from_name,
            to_email=to_email,
            code=code,
            purpose=purpose,
            expires_minutes=expires_minutes,
        )
        await asyncio.to_thread(self._send_sync, to_email, msg)
        logger.info("[Auth:Email] 已通过 %s 发送 %s 验证码至 %s", self.smtp_host, purpose.value, to_email)


@dataclass
class SentEmailRecord:
    to_email: str
    code: str
    purpose: VerificationPurpose
    expires_minutes: int


class InMemoryEmailSender:
    """内存邮件记录器（用于离线单元测试，不发出真实 SMTP 请求）。"""

    def __init__(self) -> None:
        self.sent: list[SentEmailRecord] = []

    async def send_verification_email(
        self,
        *,
        to_email: str,
        code: str,
        purpose: VerificationPurpose,
        expires_minutes: int,
    ) -> None:
        self.sent.append(
            SentEmailRecord(
                to_email=to_email,
                code=code,
                purpose=purpose,
                expires_minutes=expires_minutes,
            )
        )
