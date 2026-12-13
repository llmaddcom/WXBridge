"""微信本人扫码绑定。一个存储命名空间对应一个 Bot 和一条登录流程。"""

from __future__ import annotations

import asyncio
import logging

import httpx

from ._http import ILinkHTTPError, weixin_origin
from .ilink_client import ILINK_BASE_URL, ILINK_LOGIN_BASE_URL, ILinkClient
from .storage import (
    WEIXIN_BASE_URL,
    WEIXIN_BOT_ID,
    WEIXIN_BOT_TOKEN,
    WEIXIN_CURSOR,
    WEIXIN_INBOX,
    WEIXIN_LOGIN_ORIGIN,
    WEIXIN_LOGIN_PIN,
    WEIXIN_LOGIN_QR_IMG,
    WEIXIN_LOGIN_QR_TOKEN,
    WEIXIN_LOGIN_STATUS,
    WEIXIN_OWNER_ID,
    Storage,
)

logger = logging.getLogger(__name__)
_QR_TTL = 300
_QR_MAX_RETRY = 3
_QR_KEYS = (WEIXIN_LOGIN_QR_TOKEN, WEIXIN_LOGIN_QR_IMG, WEIXIN_LOGIN_ORIGIN, WEIXIN_LOGIN_PIN)


class WeixinAuth:
    """扫码登录和凭证管理。旧版 load_token 的返回值仍为三元组。"""

    def __init__(self, storage: Storage, *, binding_lock: asyncio.Lock | None = None) -> None:
        self._storage = storage
        self._lock = binding_lock or asyncio.Lock()
        self._polling = asyncio.Lock()

    async def load_token(self) -> tuple[str, str, str] | None:
        """读取 token、Bot ID 及业务 API 源站。"""
        token = await self._storage.get(WEIXIN_BOT_TOKEN)
        if not token:
            return None
        bot_id = await self._storage.get(WEIXIN_BOT_ID) or ""
        base_url = await self._storage.get(WEIXIN_BASE_URL) or ILINK_BASE_URL
        return token, bot_id, base_url

    async def get_owner_id(self) -> str | None:
        """读取扫码人的 iLink 用户 ID，旧凭证可能没有此字段。"""
        return await self._storage.get(WEIXIN_OWNER_ID)

    async def save_token(
        self, bot_token: str, bot_id: str, base_url: str, *, owner_id: str | None = None
    ) -> None:
        """导入可信凭证。切换账号时清除上一账号的同步状态。"""
        async with self._lock:
            await self._save(bot_token, bot_id, base_url, owner_id)

    async def _save(self, bot_token: str, bot_id: str, base_url: str, owner_id: str | None) -> None:
        if not bot_token.strip() or not bot_id.strip():
            raise ValueError("登录凭证不完整，请重新扫码")
        previous = await self._storage.get(WEIXIN_BOT_ID)
        owner = await self.get_owner_id()
        # 先撤掉旧凭证，避免写入中断时将新身份与旧 token 配对。
        await self._storage.delete(WEIXIN_BOT_TOKEN)
        if previous != bot_id or owner != owner_id:
            await self._storage.delete(WEIXIN_CURSOR, WEIXIN_INBOX, WEIXIN_OWNER_ID)
        if owner_id:
            await self._storage.set(WEIXIN_OWNER_ID, owner_id)
        await self._storage.set(WEIXIN_BOT_ID, bot_id)
        await self._storage.set(WEIXIN_BASE_URL, base_url or ILINK_BASE_URL)
        await self._storage.set(WEIXIN_BOT_TOKEN, bot_token)
        await self._finish("confirmed")

    async def clear_token(self) -> None:
        """退出绑定，清理凭证、扫码流程、游标和当前账号的收件数据。"""
        async with self._lock:
            await self._storage.delete(
                WEIXIN_BOT_TOKEN,
                WEIXIN_BOT_ID,
                WEIXIN_BASE_URL,
                WEIXIN_OWNER_ID,
                WEIXIN_CURSOR,
                WEIXIN_INBOX,
                WEIXIN_LOGIN_STATUS,
                *_QR_KEYS,
            )

    async def expire_token(self, token: str) -> bool:
        """只失效当前凭证，保留同一账号重绑后的收件恢复点。"""
        async with self._lock:
            if await self._storage.get(WEIXIN_BOT_TOKEN) != token:
                return False
            await self._storage.delete(WEIXIN_BOT_TOKEN)
            if not await self._storage.get(WEIXIN_LOGIN_QR_TOKEN):
                await self._storage.delete(WEIXIN_LOGIN_STATUS)
            return True

    async def _finish(self, status: str) -> None:
        await self._storage.delete(*_QR_KEYS)
        await self._storage.set(WEIXIN_LOGIN_STATUS, status)

    async def start_login(self, *, verify_pin: bool = False) -> tuple[str, str]:
        """申请本人绑定二维码。verify_pin 可主动请求手机 PIN 校验。"""
        async with self._lock:
            return await self._issue_qr(verify_pin)

    async def _issue_qr(self, verify_pin: bool) -> tuple[str, str]:
        stored = await self._storage.get(WEIXIN_BOT_TOKEN)
        async with httpx.AsyncClient() as client:
            qr, image = await ILinkClient("", ILINK_LOGIN_BASE_URL).get_qrcode(
                client, local_token_list=[stored] if stored else [], verify_pin=verify_pin
            )
        await self._storage.set(WEIXIN_LOGIN_QR_TOKEN, qr, ttl=_QR_TTL)
        await self._storage.set(WEIXIN_LOGIN_QR_IMG, image, ttl=_QR_TTL)
        await self._storage.set(WEIXIN_LOGIN_PIN, "1" if verify_pin else "0", ttl=_QR_TTL)
        await self._storage.delete(WEIXIN_LOGIN_ORIGIN)
        await self._storage.set(WEIXIN_LOGIN_STATUS, "pending", ttl=_QR_TTL)
        return qr, image

    async def poll_login(self, *, verify_code: str = "") -> str:
        """等待扫码结果。返回 need_verifycode 时，传入手机上的数字继续同一次绑定。

        只在下一次轮询提交一次 PIN，不写入存储。取消会直接传播。
        """
        if verify_code and (
            not verify_code.isascii() or not verify_code.isdigit() or len(verify_code) > 32
        ):
            raise ValueError("请输入手机微信显示的数字验证码")
        if self._polling.locked():
            raise RuntimeError("当前正在等待扫码，请勿重复轮询")
        async with self._polling, httpx.AsyncClient() as client:
            if verify_code and await self.get_login_status() != "need_verifycode":
                raise ValueError("当前登录无需验证码，请重新确认扫码状态")
            qr = await self._storage.get(WEIXIN_LOGIN_QR_TOKEN)
            if not qr:
                return "error"
            for attempt in range(_QR_MAX_RETRY):
                status = await self._poll_qr(client, qr, verify_code)
                verify_code = ""
                if status != "expired":
                    return status
                async with self._lock:
                    if await self._storage.get(WEIXIN_LOGIN_QR_TOKEN) != qr:
                        return "error"
                    if attempt + 1 == _QR_MAX_RETRY:
                        await self._finish("failed")
                        return "expired"
                    request_pin = await self._storage.get(WEIXIN_LOGIN_PIN) == "1"
                    qr, _ = await self._issue_qr(request_pin)
        return "expired"

    async def _poll_qr(self, client: httpx.AsyncClient, qr: str, code: str) -> str:
        base = await self._storage.get(WEIXIN_LOGIN_ORIGIN) or ILINK_LOGIN_BASE_URL
        failures = 0
        while await self._storage.get(WEIXIN_LOGIN_QR_TOKEN) == qr:
            try:
                data = await ILinkClient("", weixin_origin(base)).poll_qrcode_status(
                    client, qr, verify_code=code
                )
                failures = 0
            except (httpx.TransportError, ILinkHTTPError, ValueError) as exc:
                failures += 1
                recoverable = isinstance(exc, httpx.TransportError) or (
                    isinstance(exc, ILinkHTTPError) and exc.retryable
                )
                if recoverable and failures < 3:
                    # 请求结果不明，避免自动重复提交同一个 PIN。
                    code = ""
                    await asyncio.sleep(failures)
                    continue
                logger.warning("微信扫码轮询失败 error=%s", type(exc).__name__)
                data = {"status": "error"}
            code = ""
            async with self._lock:
                # 长轮询期间可能已登出、换码或切换账号，迟到的结果不能重建旧绑定。
                if await self._storage.get(WEIXIN_LOGIN_QR_TOKEN) != qr:
                    return "error"
                status = str(data.get("status") or "wait")
                if "need_verifycode" in status:
                    await self._storage.set(WEIXIN_LOGIN_STATUS, "need_verifycode", ttl=_QR_TTL)
                    return "need_verifycode"
                if status in ("expired", "verify_code_blocked"):
                    return "expired"
                if status in ("binded_redirect", "confirmed"):
                    return await self._confirm(data)
                if status == "scaned_but_redirect":
                    try:
                        base = weixin_origin("https://" + str(data.get("redirect_host") or ""))
                    except ValueError:
                        await self._finish("failed")
                        return "error"
                    await self._storage.set(WEIXIN_LOGIN_ORIGIN, base, ttl=_QR_TTL)
                elif status not in ("wait", "scaned"):
                    await self._finish("failed")
                    return "error"
                if status == "scaned":
                    await self._storage.set(WEIXIN_LOGIN_STATUS, "pending", ttl=_QR_TTL)
            await asyncio.sleep(2)
        return "error"

    async def _confirm(self, data: dict[str, object]) -> str:
        """只接受本地已存在的同一绑定或完整的新凭证。调用者持有绑定锁。"""
        token, bot_id = data.get("bot_token"), data.get("ilink_bot_id")
        owner_id = data.get("ilink_user_id")
        if data["status"] == "binded_redirect":
            existing = await self.load_token()
            if (
                existing
                and existing[1]
                and (not bot_id or bot_id == existing[1])
                and (not owner_id or owner_id == await self.get_owner_id())
            ):
                await self._finish("confirmed")
                return "confirmed"
        elif (
            isinstance(token, str)
            and token.strip()
            and isinstance(bot_id, str)
            and bot_id.strip()
            and (owner_id is None or isinstance(owner_id, str))
        ):
            origin = data.get("baseurl") or ILINK_BASE_URL
            if isinstance(origin, str):
                try:
                    base = weixin_origin(origin)
                except ValueError:
                    logger.warning("微信返回的登录地址无效")
                else:
                    await self._save(token, bot_id, base, (owner_id or "").strip() or None)
                    return "confirmed"
        await self._finish("failed")
        return "error"

    async def get_pending_qrcode_img(self) -> str | None:
        """读取当前待扫描的二维码内容。"""
        return await self._storage.get(WEIXIN_LOGIN_QR_IMG)

    async def get_login_status(self) -> str:
        """读取 pending、need_verifycode、confirmed、failed 或 none。"""
        return await self._storage.get(WEIXIN_LOGIN_STATUS) or "none"
