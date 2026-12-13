from collections.abc import Generator
from datetime import datetime, timezone
from hashlib import sha256
from hmac import digest
from urllib.parse import quote

import httpx

from .base import ProviderError


class VikingKnowledgeAuth(httpx.Auth):
    """火山引擎 V4 签名，仅用于知识库服务的无查询参数 JSON POST。"""

    requires_request_body = True

    def __init__(self, access_key: str, secret_key: str, region: str) -> None:
        self._access_key = access_key
        self._secret_key = secret_key.encode()
        self._region = region

    def auth_flow(self, request: httpx.Request) -> Generator[httpx.Request, httpx.Response, None]:
        if request.method != "POST" or request.url.query:
            raise ProviderError("知识库签名仅支持不含查询参数的 POST 请求")

        # 直接对 httpx 即将发送的字节签名，避免两次序列化导致摘要不一致。
        timestamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        body_hash = sha256(request.content).hexdigest()
        request.headers["X-Date"] = timestamp
        request.headers["X-Content-Sha256"] = body_hash
        names = ("content-type", "host", "x-content-sha256", "x-date")
        signed_headers = ";".join(names)
        headers = "".join(f"{name}:{request.headers[name]}\n" for name in names)
        canonical = "\n".join((request.method, quote(request.url.path), "", headers, signed_headers, body_hash))

        scope = (timestamp[:8], self._region, "air", "request")
        credential_scope = "/".join(scope)
        to_sign = "\n".join(("HMAC-SHA256", timestamp, credential_scope, sha256(canonical.encode()).hexdigest()))
        key = self._secret_key
        for part in scope:
            key = digest(key, part.encode(), "sha256")
        signature = digest(key, to_sign.encode(), "sha256").hex()
        request.headers["Authorization"] = (
            f"HMAC-SHA256 Credential={self._access_key}/{credential_scope}, "
            f"SignedHeaders={signed_headers}, Signature={signature}"
        )
        yield request
