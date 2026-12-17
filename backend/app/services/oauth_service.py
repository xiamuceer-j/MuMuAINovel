"""OAuth2 登录服务。

端点、scope、字段映射读取生效配置（app.oauth_config），默认 LinuxDO。
"""
import httpx
import secrets
from typing import Any, Dict, Optional, Sequence
from urllib.parse import parse_qs, urlencode, urlsplit, urlunsplit

from app.config import settings
from app.logger import get_logger, safe_json_preview, safe_preview
from app.oauth_config import (
    DEFAULT_REDIRECT_URI,
    OAuthProviderConfig,
    get_oauth_provider_config,
)

logger = get_logger(__name__)


class LinuxDOOAuthService:
    """通用 OAuth2 服务类（默认提供方为 LinuxDO）"""

    def __init__(self):
        self.cfg: OAuthProviderConfig = get_oauth_provider_config()

        self.client_id = self.cfg.client_id
        self.client_secret = self.cfg.client_secret
        self.redirect_uri = self.cfg.redirect_uri
        self.proxy_url = self.cfg.proxy_url
        self.authorize_url = self.cfg.authorize_url
        self.token_url = self.cfg.token_url
        self.userinfo_url = self.cfg.userinfo_url
        self.scope = self.cfg.scope

        # token 端点客户端认证方式（记录首次成功的方式）
        self._token_auth_style: Optional[str] = None

        if self.redirect_uri == DEFAULT_REDIRECT_URI:
            logger.warning(
                "⚠️  OAuth 回调地址未配置，使用默认值: %s\n"
                "如需使用 OAuth 登录，请在 .env 文件中配置：\n"
                "本地开发: OAUTH2_REDIRECT_URI=http://localhost:8000/api/auth/callback\n"
                "Docker部署: OAUTH2_REDIRECT_URI=https://your-domain.com/api/auth/callback\n"
                "（沿用旧配置 LINUXDO_REDIRECT_URI 亦可）",
                DEFAULT_REDIRECT_URI,
            )

        # 检查是否使用了 localhost（非开发环境）
        if not settings.debug and "localhost" in self.redirect_uri.lower():
            logger.warning(
                f"⚠️  生产环境检测到使用 localhost 作为回调地址: {self.redirect_uri}\n"
                "这可能导致OAuth回调失败！请使用实际的域名或服务器IP。"
            )

        if self.proxy_url:
            logger.info("OAuth 已启用专用代理: %s", self.proxy_url)

    def _client_options(self, **overrides) -> Dict[str, Any]:
        """构建 OAuth 专用 HTTP 客户端参数。"""
        options: Dict[str, Any] = {
            "trust_env": False,
        }
        if self.proxy_url:
            options["proxy"] = self.proxy_url
        options.update(overrides)
        return options

    def generate_state(self) -> str:
        """生成随机 state 参数"""
        return secrets.token_urlsafe(32)

    def get_authorization_url(self, state: str) -> str:
        """
        获取授权 URL

        Args:
            state: 随机 state 参数

        Returns:
            授权 URL
        """
        params = {
            "client_id": self.client_id or "",
            "redirect_uri": self.redirect_uri,
            "response_type": "code",
            "scope": self.scope,
            "state": state,
        }
        query_string = urlencode(params)

        # 兼容授权端点自带 query 参数
        parts = urlsplit(self.authorize_url)
        existing_query = parts.query
        merged_query = f"{existing_query}&{query_string}" if existing_query else query_string
        return urlunsplit((parts.scheme, parts.netloc, parts.path, merged_query, parts.fragment))

    @staticmethod
    def _looks_like_client_auth_failure(status_code: int, body_text: str) -> bool:
        """判断是否属于客户端认证方式失败，可切换另一种方式重试。"""
        if status_code == 401:
            return True
        lowered = (body_text or "").lower()
        return any(
            marker in lowered
            for marker in ("invalid_client", "incorrect_client_credentials", "unauthorized_client")
        )

    @staticmethod
    def _parse_token_response(response: httpx.Response) -> Optional[Dict[str, Any]]:
        """解析 token 响应，兼容 JSON 与 form-urlencoded 两种格式。"""
        try:
            data = response.json()
            return data if isinstance(data, dict) else None
        except Exception:
            # 兼容表单编码的 token 响应
            try:
                parsed = parse_qs(response.text, keep_blank_values=False)
                if parsed:
                    return {k: v[0] for k, v in parsed.items() if v}
            except Exception:
                pass
            return None

    async def _request_access_token(self, code: str, style: str) -> httpx.Response:
        """按指定客户端认证方式发起 token 请求。"""
        data = {
            "client_id": self.client_id or "",
            "client_secret": self.client_secret or "",
            "code": code,
            "grant_type": "authorization_code",
            "redirect_uri": self.redirect_uri,
        }
        headers = {
            "Content-Type": "application/x-www-form-urlencoded",
            "Accept": "application/json",
        }
        auth = None

        if style == "basic":
            # 凭据放 Authorization 头，表单体不再重复传
            data.pop("client_id", None)
            data.pop("client_secret", None)
            auth = (self.client_id or "", self.client_secret or "")

        async with httpx.AsyncClient(**self._client_options(timeout=30.0)) as client:
            return await client.post(
                self.token_url,
                data=data,
                headers=headers,
                auth=auth,
            )

    async def get_access_token(self, code: str) -> Optional[Dict[str, Any]]:
        """
        使用授权码获取访问令牌

        Args:
            code: 授权码

        Returns:
            包含 access_token 的字典,失败返回 None
        """
        try:
            style = self._token_auth_style or "post"
            response = await self._request_access_token(code, style)

            # 认证方式失败时切换另一种重试一次
            if response.status_code != 200 and self._looks_like_client_auth_failure(
                response.status_code, response.text
            ):
                fallback_style = "basic" if style == "post" else "post"
                logger.info(
                    "token 端点以 %s 方式认证失败(status=%s)，改用 %s 重试",
                    style,
                    response.status_code,
                    fallback_style,
                )
                response = await self._request_access_token(code, fallback_style)
                if response.status_code == 200:
                    self._token_auth_style = fallback_style
                    return self._parse_token_response(response)

            if response.status_code == 200:
                if self._token_auth_style is None:
                    self._token_auth_style = style
                parsed = self._parse_token_response(response)
                if parsed is None:
                    logger.error(
                        "解析访问令牌响应失败: response=%s",
                        safe_preview(response.text, 500),
                    )
                return parsed

            logger.error(
                "获取访问令牌失败: status=%s response=%s",
                response.status_code,
                safe_preview(response.text, 500),
            )
            return None

        except Exception as e:
            logger.error("获取访问令牌异常: %s", e)
            return None

    async def get_user_info(self, access_token: str) -> Optional[Dict[str, Any]]:
        """
        使用访问令牌获取用户信息

        Args:
            access_token: 访问令牌

        Returns:
            用户信息字典,失败返回 None
        """
        try:
            # 添加真实浏览器请求头，避免被 Cloudflare 拦截
            headers = {
                "Authorization": f"Bearer {access_token}",
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
                "Accept": "application/json",
                "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
            }

            # 不自动处理编码，让 httpx 自动解压
            async with httpx.AsyncClient(**self._client_options(follow_redirects=True, timeout=30.0)) as client:
                response = await client.get(
                    self.userinfo_url,
                    headers=headers
                )

                logger.debug(
                    "获取用户信息响应: status=%s headers=%s",
                    response.status_code,
                    safe_json_preview(dict(response.headers), 500),
                )

                if response.status_code == 200:
                    try:
                        user_data = response.json()
                        logger.debug("用户信息获取成功: %s", safe_json_preview(user_data, 500))
                        return user_data
                    except Exception as json_error:
                        logger.error("解析用户信息 JSON 失败: %s, response=%s", json_error, safe_preview(response.text, 300))
                        return None
                else:
                    logger.error("获取用户信息失败: status=%s response=%s", response.status_code, safe_preview(response.text, 300))
                    return None

        except Exception as e:
            logger.error("获取用户信息异常: %s: %s", type(e).__name__, e, exc_info=True)
            return None

    # ==================== 字段映射解析 ====================

    @staticmethod
    def _get_field(data: Dict[str, Any], field: Optional[str]) -> Any:
        """按字段名取值，支持点号路径（如 'data.user.id'）。"""
        if not field:
            return None
        current: Any = data
        for part in str(field).split("."):
            if isinstance(current, dict) and part in current:
                current = current[part]
            else:
                return None
        return current

    @classmethod
    def _first_non_empty(cls, data: Dict[str, Any], fields: Sequence[str]) -> Optional[str]:
        """按顺序取第一个非空值，统一转为去空白字符串。"""
        for field in fields:
            value = cls._get_field(data, field)
            if value is None:
                continue
            if isinstance(value, bool):
                continue
            text = str(value).strip()
            if text:
                return text
        return None

    @classmethod
    def extract_user_info(cls, raw: Dict[str, Any]) -> Dict[str, Any]:
        """
        按字段映射把原始用户信息归一化为内部结构。

        Returns:
            {
                "identifier": str,      # 外部标识（必填）
                "username": str,
                "display_name": str,
                "avatar_url": Optional[str],
                "email": Optional[str],
                "trust_level": int,
            }

        Raises:
            ValueError: 缺少标识字段
        """
        cfg = get_oauth_provider_config()

        identifier = cls._first_non_empty(raw, (cfg.field_identifier,))
        if not identifier:
            raise ValueError(f"缺少标识字段: {cfg.field_identifier}")
        identifier = identifier[:200]

        display_name = cls._first_non_empty(raw, cfg.field_display_name)
        username_raw = cls._first_non_empty(raw, (cfg.field_username,)) if cfg.field_username else None

        username = username_raw or display_name or identifier
        display_name = display_name or username_raw or identifier

        avatar_raw = cls._get_field(raw, cfg.field_avatar) if cfg.field_avatar else None
        avatar_url = str(avatar_raw).strip() if avatar_raw is not None else ""
        avatar_url = avatar_url[:500] or None

        email_raw = cls._get_field(raw, cfg.field_email) if cfg.field_email else None
        email = str(email_raw).strip()[:255] if email_raw is not None else ""
        email = email or None

        trust_level = 0
        if cfg.field_trust_level:
            trust_raw = cls._get_field(raw, cfg.field_trust_level)
            try:
                trust_level = int(trust_raw) if trust_raw is not None and not isinstance(trust_raw, bool) else 0
            except (TypeError, ValueError):
                trust_level = 0

        return {
            "identifier": identifier,
            "username": username[:100],
            "display_name": display_name[:200],
            "avatar_url": avatar_url,
            "email": email,
            "trust_level": trust_level,
        }
