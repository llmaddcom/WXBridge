"""
微信 iLink Bot 鉴权管理

职责：持久化 bot_token / bot_id / base_url 到存储后端，管理扫码登录流程。

设计说明：
  - token 存储在后端（默认 Redis），服务重启后自动恢复，无需重新扫码
  - 登录流程是阻塞式的（poll_login 会等待用户扫码确认）
  - 二维码有效期约 5 分钟，过期后最多自动重试 3 次
"""
from __future__ import annotations

import asyncio
import logging

import httpx

from .ilink_client import ILINK_BASE_URL, ILINK_LOGIN_BASE_URL, ILinkClient
from .storage import (
    WEIXIN_BASE_URL,
    WEIXIN_BOT_ID,
    WEIXIN_BOT_TOKEN,
    WEIXIN_LOGIN_QR_IMG,
    WEIXIN_LOGIN_QR_TOKEN,
    WEIXIN_LOGIN_STATUS,
    Storage,
)

logger = logging.getLogger(__name__)

_QR_TTL = 300       # 二维码在存储中缓存 5 分钟
_QR_MAX_RETRY = 3   # 二维码过期后最多重新申请次数


class WeixinAuth:
    """
    iLink Bot 鉴权管理

    token 存储在可插拔后端，重启后自动恢复。
    登录流程（poll_login）会阻塞直到扫码完成或超时。
    """

    def __init__(self, storage: Storage) -> None:
        self._storage = storage

    async def load_token(self) -> tuple[str, str, str] | None:
        """
        从存储加载已持久化的 token

        Returns:
            (bot_token, bot_id, base_url)，未登录返回 None
        """
        token = await self._storage.get(WEIXIN_BOT_TOKEN)
        if not token:
            return None
        bot_id = await self._storage.get(WEIXIN_BOT_ID) or ""
        base_url = await self._storage.get(WEIXIN_BASE_URL) or ILINK_BASE_URL
        return token, bot_id, base_url

    async def save_token(self, bot_token: str, bot_id: str, base_url: str) -> None:
        """将登录成功的 token 持久化（不设 TTL，由微信服务控制有效期）"""
        await self._storage.set(WEIXIN_BOT_TOKEN, bot_token)
        await self._storage.set(WEIXIN_BOT_ID, bot_id)
        await self._storage.set(WEIXIN_BASE_URL, base_url or ILINK_BASE_URL)
        logger.info("WeChat bot_token 已保存 | bot_id=%s", bot_id)

    async def clear_token(self) -> None:
        """清除已存储的 token 与登录流程状态（登出）

        login_status 是无 TTL 写入的：若登出只删 token 三键，残留的 confirmed
        会让 get_login_status 永远返回已登录，调用方无法重新发起扫码。
        """
        await self._storage.delete(
            WEIXIN_BOT_TOKEN,
            WEIXIN_BOT_ID,
            WEIXIN_BASE_URL,
            WEIXIN_LOGIN_STATUS,
            WEIXIN_LOGIN_QR_TOKEN,
            WEIXIN_LOGIN_QR_IMG,
        )
        logger.info("WeChat bot_token 已清除")

    async def start_login(self) -> tuple[str, str]:
        """
        发起登录第一步：向 iLink 申请登录二维码

        二维码 token 和图片内容暂存到存储（TTL=5min）。

        Returns:
            (qrcode_token, qrcode_img_content)
        """
        # 登录固定打 FIXED_BASE_URL（官方 login-qr.ts）
        async with httpx.AsyncClient() as client:
            tmp = ILinkClient(bot_token="", base_url=ILINK_LOGIN_BASE_URL)
            # 携带本机已有 token，便于服务端返回 binded_redirect
            local_tokens = [t for t in [await self._storage.get(WEIXIN_BOT_TOKEN)] if t]
            qrcode_token, img = await tmp.get_qrcode(client, local_token_list=local_tokens)

        await self._storage.set(WEIXIN_LOGIN_QR_TOKEN, qrcode_token, ttl=_QR_TTL)
        await self._storage.set(WEIXIN_LOGIN_QR_IMG, img, ttl=_QR_TTL)
        await self._storage.set(
            WEIXIN_LOGIN_STATUS, "pending", ttl=_QR_TTL * _QR_MAX_RETRY
        )
        logger.info("WeChat 登录二维码已生成，等待用户扫码...")
        return qrcode_token, img

    async def _poll_until_terminal(
        self,
        client: httpx.AsyncClient,
        tmp: ILinkClient,
        qrcode_token: str,
    ) -> str:
        """
        轮询二维码状态直到终态。

        处理官方 v2.3.1 新增状态：
          scaned_but_redirect  — 需切换轮询域名到 redirect_host 后继续
          need_verifycode      — 需要验证码（无人值守环境无法输入，返回该状态供管理接口处理）
          verify_code_blocked  — 验证码被封禁
          binded_redirect      — 已在本端绑定，视为登录成功

        Returns:
            "confirmed" | "expired" | "need_verifycode" | "error"
        """
        # redirect 时会切换轮询目标域名（重建一个指向 redirect_host 的 client）
        poll_client = tmp
        while True:
            try:
                data = await poll_client.poll_qrcode_status(client, qrcode_token)
            except asyncio.CancelledError:
                raise
            except Exception as e:
                logger.warning("WeChat 登录轮询异常: %s", e)
                await self._storage.set(WEIXIN_LOGIN_STATUS, "failed")
                return "error"

            status = data.get("status", "wait")

            if status in ("confirmed", "binded_redirect"):
                # binded_redirect：已在本端绑定；若响应带新 token 则更新，否则沿用已存 token
                bot_token = data.get("bot_token")
                if bot_token:
                    await self.save_token(
                        bot_token=bot_token,
                        bot_id=data.get("ilink_bot_id", ""),
                        base_url=data.get("baseurl") or ILINK_BASE_URL,
                    )
                await self._storage.set(WEIXIN_LOGIN_STATUS, "confirmed")
                return "confirmed"

            if status == "expired":
                return "expired"

            if status == "scaned_but_redirect":
                redirect_host = data.get("redirect_host")
                if redirect_host:
                    # 切换轮询域名到 https://<redirect_host>（官方 login-qr.ts）
                    poll_client = ILinkClient(
                        bot_token="", base_url=f"https://{redirect_host}"
                    )
                    logger.info("WeChat 登录重定向轮询域名 → %s", redirect_host)
                await asyncio.sleep(1)
                continue

            if status == "need_verifycode":
                # 无人值守/网关场景无法读取 stdin，交由管理接口回传 verify_code 后重试
                logger.warning("WeChat 登录需要验证码（need_verifycode）")
                await self._storage.set(WEIXIN_LOGIN_STATUS, "need_verifycode")
                return "need_verifycode"

            if status == "verify_code_blocked":
                logger.error("WeChat 登录验证码被封禁（verify_code_blocked）")
                await self._storage.set(WEIXIN_LOGIN_STATUS, "failed")
                return "error"

            if status in ("wait", "scaned"):
                await asyncio.sleep(2)
            else:
                logger.warning("WeChat 登录未知状态: %s", status)
                await self._storage.set(WEIXIN_LOGIN_STATUS, "failed")
                return "error"

    async def poll_login(self) -> str:
        """
        等待扫码确认（阻塞，直到成功/失败）

        二维码过期时自动重新申请（最多 _QR_MAX_RETRY 次）。

        Returns:
            "confirmed" — 登录成功，token 已写入存储
            "expired"   — 二维码多次过期，放弃
            "error"     — 网络异常或存储中无二维码
        """
        tmp = ILinkClient(bot_token="", base_url=ILINK_LOGIN_BASE_URL)
        async with httpx.AsyncClient() as client:
            for attempt in range(_QR_MAX_RETRY):
                qrcode_token = await self._storage.get(WEIXIN_LOGIN_QR_TOKEN)
                if not qrcode_token:
                    logger.warning("WeChat poll_login: 存储中无二维码，请先调用 start_login")
                    return "error"

                result = await self._poll_until_terminal(client, tmp, qrcode_token)
                if result != "expired":
                    return result

                logger.info(
                    "WeChat 二维码已过期，重新申请（第 %d/%d 次）",
                    attempt + 1,
                    _QR_MAX_RETRY,
                )
                qrcode_token, _ = await self.start_login()

        await self._storage.set(WEIXIN_LOGIN_STATUS, "failed")
        return "expired"

    async def get_pending_qrcode_img(self) -> str | None:
        """获取当前待扫描的二维码图片内容（供管理接口展示）"""
        return await self._storage.get(WEIXIN_LOGIN_QR_IMG)

    async def get_login_status(self) -> str:
        """获取当前登录流程状态（pending / confirmed / failed / none）"""
        status = await self._storage.get(WEIXIN_LOGIN_STATUS)
        return status or "none"
