"""通用 OAuth2 生效配置解析。

取值优先级（逐字段）：OAUTH2_* > LINUXDO_* > 内置 LinuxDO 默认值。
字段均在 Settings 中声明，由 pydantic-settings 从 .env / 环境变量读取。
"""
from dataclasses import dataclass
from functools import lru_cache
from typing import Optional, Tuple
from urllib.parse import urlparse

from app.config import settings
from app.logger import get_logger

logger = get_logger(__name__)

# LinuxDO 内置默认值
DEFAULT_PROVIDER_KEY = "linuxdo"
DEFAULT_PROVIDER_NAME = "LinuxDO"
DEFAULT_AUTHORIZE_URL = "https://connect.linux.do/oauth2/authorize"
DEFAULT_TOKEN_URL = "https://connect.linux.do/oauth2/token"
DEFAULT_USERINFO_URL = "https://connect.linux.do/api/user"
DEFAULT_SCOPE = "read"
DEFAULT_FIELD_IDENTIFIER = "id"
DEFAULT_FIELD_USERNAME = "username"
DEFAULT_FIELD_DISPLAY_NAME = "name"
DEFAULT_FIELD_AVATAR = "avatar_url"
DEFAULT_FIELD_TRUST_LEVEL = "trust_level"
DEFAULT_REDIRECT_URI = "http://localhost:8000/api/auth/callback"

SOURCE_OAUTH2 = "OAUTH2"
SOURCE_LINUXDO = "LINUXDO"
SOURCE_DEFAULT = "默认值"


def _clean(value: Optional[str]) -> Optional[str]:
    """空白字符串视为未填。"""
    if value is None:
        return None
    stripped = str(value).strip()
    return stripped or None


def _pick(
    oauth2_value: Optional[str],
    linuxdo_value: Optional[str],
    default: Optional[str],
) -> Tuple[Optional[str], str]:
    """按优先级取值，并返回来源标识。"""
    v = _clean(oauth2_value)
    if v:
        return v, SOURCE_OAUTH2
    v = _clean(linuxdo_value)
    if v:
        return v, SOURCE_LINUXDO
    return default, SOURCE_DEFAULT


def _split_chain(value: Optional[str], default: str) -> Tuple[str, ...]:
    """拆分逗号回退链，如 'name,preferred_username' -> ('name', 'preferred_username')。"""
    raw = _clean(value) or default
    chain = tuple(part.strip() for part in raw.split(",") if part.strip())
    return chain or (default,)


@dataclass(frozen=True)
class OAuthProviderConfig:
    """OAuth 登录入口的生效配置（单槽：同一部署只启用一个外部提供方）。"""

    provider_key: str
    name: str
    client_id: Optional[str]
    client_secret: Optional[str]
    redirect_uri: str
    proxy_url: Optional[str]
    authorize_url: str
    token_url: str
    userinfo_url: str
    scope: str
    field_identifier: str
    field_username: str
    field_display_name: Tuple[str, ...]
    field_avatar: Optional[str]
    field_email: Optional[str]
    field_trust_level: Optional[str]
    client_id_source: str = SOURCE_DEFAULT
    client_secret_source: str = SOURCE_DEFAULT

    @property
    def enabled(self) -> bool:
        """生效后的 client_id 与 client_secret 都非空时启用。"""
        return bool(self.client_id and self.client_secret)


def _build_config() -> OAuthProviderConfig:
    provider_key, _ = _pick(settings.OAUTH2_PROVIDER_KEY, None, DEFAULT_PROVIDER_KEY)
    name, _ = _pick(settings.OAUTH2_NAME, None, DEFAULT_PROVIDER_NAME)
    client_id, client_id_source = _pick(
        settings.OAUTH2_CLIENT_ID, settings.LINUXDO_CLIENT_ID, None
    )
    client_secret, client_secret_source = _pick(
        settings.OAUTH2_CLIENT_SECRET, settings.LINUXDO_CLIENT_SECRET, None
    )
    redirect_uri, _ = _pick(
        settings.OAUTH2_REDIRECT_URI, settings.LINUXDO_REDIRECT_URI, DEFAULT_REDIRECT_URI
    )
    proxy_url, _ = _pick(settings.OAUTH2_PROXY_URL, settings.LINUXDO_PROXY_URL, None)
    authorize_url, _ = _pick(settings.OAUTH2_AUTHORIZE_URL, None, DEFAULT_AUTHORIZE_URL)
    token_url, _ = _pick(settings.OAUTH2_TOKEN_URL, None, DEFAULT_TOKEN_URL)
    userinfo_url, _ = _pick(settings.OAUTH2_USERINFO_URL, None, DEFAULT_USERINFO_URL)
    scope, _ = _pick(settings.OAUTH2_SCOPE, None, DEFAULT_SCOPE)
    field_identifier, _ = _pick(
        settings.OAUTH2_FIELD_IDENTIFIER, None, DEFAULT_FIELD_IDENTIFIER
    )
    field_username, _ = _pick(settings.OAUTH2_FIELD_USERNAME, None, DEFAULT_FIELD_USERNAME)
    field_display_name = _split_chain(settings.OAUTH2_FIELD_DISPLAY_NAME, DEFAULT_FIELD_DISPLAY_NAME)
    field_avatar, _ = _pick(settings.OAUTH2_FIELD_AVATAR, None, DEFAULT_FIELD_AVATAR)
    field_email = _clean(settings.OAUTH2_FIELD_EMAIL)
    field_trust_level, _ = _pick(
        settings.OAUTH2_FIELD_TRUST_LEVEL, None, DEFAULT_FIELD_TRUST_LEVEL
    )

    # provider_key 规范化：小写，仅保留安全字符（用于 user_id 前缀）
    provider_key = "".join(
        ch for ch in provider_key.lower() if ch.isalnum() or ch in ("_", "-")
    ) or DEFAULT_PROVIDER_KEY

    cfg = OAuthProviderConfig(
        provider_key=provider_key,
        name=name,
        client_id=client_id,
        client_secret=client_secret,
        redirect_uri=redirect_uri,
        proxy_url=proxy_url,
        authorize_url=authorize_url,
        token_url=token_url,
        userinfo_url=userinfo_url,
        scope=scope,
        field_identifier=field_identifier,
        field_username=field_username,
        field_display_name=field_display_name,
        field_avatar=field_avatar,
        field_email=field_email,
        field_trust_level=field_trust_level,
        client_id_source=client_id_source,
        client_secret_source=client_secret_source,
    )
    _log_config_summary(cfg)
    return cfg


def _log_config_summary(cfg: OAuthProviderConfig) -> None:
    """启动日志摘要（不打印 secret）。"""
    def host_of(url: str) -> str:
        try:
            return urlparse(url).netloc or url
        except Exception:
            return url

    logger.info(
        "OAuth 提供方: %s (%s) | client_id 来源: %s | client_secret 来源: %s | 端点域名: %s",
        cfg.name,
        cfg.provider_key,
        cfg.client_id_source,
        cfg.client_secret_source,
        host_of(cfg.authorize_url),
    )

    # 检测混合配置：已切换提供方但凭据仍来自 LINUXDO_*
    custom_endpoints = (
        cfg.authorize_url != DEFAULT_AUTHORIZE_URL
        or cfg.token_url != DEFAULT_TOKEN_URL
        or cfg.userinfo_url != DEFAULT_USERINFO_URL
    )
    custom_identity = cfg.provider_key != DEFAULT_PROVIDER_KEY
    if (custom_endpoints or custom_identity) and (
        cfg.client_id_source == SOURCE_LINUXDO
        or cfg.client_secret_source == SOURCE_LINUXDO
    ):
        logger.warning(
            "混合配置：OAuth 提供方为 %s (%s)，但 client_id 或 client_secret 来自 LINUXDO_*；"
            "请补充 OAUTH2_CLIENT_ID / OAUTH2_CLIENT_SECRET。",
            cfg.name,
            cfg.provider_key,
        )

    if not cfg.enabled:
        logger.info("OAuth 登录未启用（client_id 与 client_secret 未同时配置）")


@lru_cache(maxsize=1)
def get_oauth_provider_config() -> OAuthProviderConfig:
    """获取生效的 OAuth 提供方配置（进程内缓存）。"""
    return _build_config()
