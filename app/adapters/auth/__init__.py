"""认证适配层：PostgreSQL / 内存用户存储与 Gmail SMTP 邮件发送器。"""

from .email_sender import (
    GmailSmtpEmailSender,
    InMemoryEmailSender,
    SentEmailRecord,
    build_verification_email_message,
)
from .store import POSTGRES_AUTH_DDL, InMemoryAuthStore, PostgresAuthStore

__all__ = [
    "POSTGRES_AUTH_DDL",
    "InMemoryAuthStore",
    "PostgresAuthStore",
    "GmailSmtpEmailSender",
    "InMemoryEmailSender",
    "SentEmailRecord",
    "build_verification_email_message",
]
