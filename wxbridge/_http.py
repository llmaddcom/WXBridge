"""保护带二维码、PIN 或签名地址的请求，错误只保留状态码。"""

from __future__ import annotations

import logging
from typing import Any
from urllib.parse import urlsplit

import httpx


class ILinkHTTPError(Exception):
    """保留已有 HTTP 错误分类，异常文本不携带请求参数。"""

    def __init__(self, status_code: int, message: str) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.retryable = status_code >= 500 or status_code == 429
        self.rate_limited = status_code == 429
        self.auth_failed = status_code == 401


def check_response(resp: httpx.Response) -> None:
    """拒绝重定向与非预期状态，不在异常中暴露 URL 或响应正文。"""
    if not resp.is_success:
        raise ILinkHTTPError(resp.status_code, f"iLink HTTP {resp.status_code}")


def weixin_origin(url: str) -> str:
    """只接受扫码接口返回的微信 HTTPS 源站。"""
    if not isinstance(url, str):
        raise ValueError("微信返回的登录地址无效，请重新扫码")
    parts = urlsplit(url)
    host = parts.hostname or ""
    if (
        parts.scheme != "https"
        or not host.endswith((".weixin.qq.com", ".wechat.com"))
        or parts.netloc.lower() != host
        or parts.path not in ("", "/")
        or parts.query
        or parts.fragment
        or not host.isascii()
        or any(not s or not s.replace("-", "").isalnum() for s in host.split("."))
    ):
        raise ValueError("微信返回的登录地址无效，请重新扫码")
    return "https://" + host


async def private_request(
    client: httpx.AsyncClient, method: str, url: str, *, stream: bool = False, **kwargs: Any
) -> httpx.Response:
    """HTTPX 默认在 INFO 输出完整 URL。只屏蔽本次含敏感参数的请求日志。

    stream=True 时只读响应头，由调用方读完正文并关闭响应。
    """
    request = client.build_request(method, url, **kwargs)

    def other_requests(record: logging.LogRecord) -> bool:
        return not any(arg is request.url for arg in record.args or ())

    logger = logging.getLogger("httpx")
    logger.addFilter(other_requests)
    try:
        return await client.send(request, stream=stream, follow_redirects=False)
    finally:
        logger.removeFilter(other_requests)
