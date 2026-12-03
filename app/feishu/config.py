import os
from dataclasses import dataclass, field
from math import isfinite
from typing import Literal, overload
from urllib.parse import urlparse

DEFAULT_FEISHU_DOMAIN = "https://open.feishu.cn"
DEFAULT_FEISHU_TIMEOUT = 30.0


@dataclass(frozen=True)
class FeishuAppConfig:
    """飞书自建应用配置，对应环境变量 FEISHU_APP_ID / FEISHU_APP_SECRET 等。"""

    app_id: str
    app_secret: str = field(repr=False)
    domain: str = DEFAULT_FEISHU_DOMAIN
    timeout: float = DEFAULT_FEISHU_TIMEOUT

    def __post_init__(self) -> None:
        app_id = self.app_id.strip()
        app_secret = self.app_secret.strip()
        domain = self.domain.strip().rstrip("/")
        if not app_id:
            raise ValueError("Set FEISHU_APP_ID to your Feishu app ID")
        if not app_secret:
            raise ValueError("Set FEISHU_APP_SECRET to your Feishu app secret")

        parsed = urlparse(domain)
        if parsed.scheme not in ("http", "https") or not parsed.netloc:
            raise ValueError("FEISHU_DOMAIN must be a valid http(s) URL")

        if not isfinite(self.timeout) or self.timeout <= 0:
            raise ValueError("FEISHU_TIMEOUT must be a positive number")

        object.__setattr__(self, "app_id", app_id)
        object.__setattr__(self, "app_secret", app_secret)
        object.__setattr__(self, "domain", domain)

    @overload
    @classmethod
    def from_env(cls, *, optional: Literal[False] = False) -> "FeishuAppConfig": ...

    @overload
    @classmethod
    def from_env(cls, *, optional: Literal[True]) -> "FeishuAppConfig | None": ...

    @classmethod
    def from_env(cls, *, optional: bool = False) -> "FeishuAppConfig | None":
        app_id = (os.environ.get("FEISHU_APP_ID") or "").strip()
        app_secret = (os.environ.get("FEISHU_APP_SECRET") or "").strip()

        if not app_id and not app_secret and optional:
            return None

        domain = (os.environ.get("FEISHU_DOMAIN") or DEFAULT_FEISHU_DOMAIN).strip()
        raw_timeout = (os.environ.get("FEISHU_TIMEOUT") or "").strip()
        timeout = float(raw_timeout) if raw_timeout else DEFAULT_FEISHU_TIMEOUT

        return cls(
            app_id=app_id,
            app_secret=app_secret,
            domain=domain,
            timeout=timeout,
        )
