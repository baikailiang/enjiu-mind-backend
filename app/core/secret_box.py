"""渠道密钥的对称加密。

只用于服务端需要回用的外部凭据（目前是钉钉 Client Secret）。密钥由
`SECRET_KEY` 派生：修改 SECRET_KEY 后旧密文无法解密，需要管理员重新填写。
"""
from __future__ import annotations

import base64
import hashlib

from cryptography.fernet import Fernet, InvalidToken

from app.core.config import settings


class SecretDecryptError(ValueError):
    """密文无法解密（SECRET_KEY 变了或数据损坏）。"""


def _fernet() -> Fernet:
    digest = hashlib.sha256(
        f"enjiu:channel-secret:{settings.SECRET_KEY}".encode("utf-8")
    ).digest()
    return Fernet(base64.urlsafe_b64encode(digest))


def encrypt_secret(value: str) -> str:
    raw = str(value or "")
    if not raw:
        raise ValueError("密钥不能为空")
    return _fernet().encrypt(raw.encode("utf-8")).decode("ascii")


def decrypt_secret(value: str) -> str:
    try:
        return _fernet().decrypt(str(value or "").encode("ascii")).decode("utf-8")
    except (InvalidToken, ValueError, TypeError) as exc:
        raise SecretDecryptError("密钥无法解密，请重新保存") from exc


def mask_secret(value: str) -> str:
    raw = str(value or "")
    if not raw:
        return ""
    if len(raw) <= 4:
        return "****"
    return f"****{raw[-4:]}"
