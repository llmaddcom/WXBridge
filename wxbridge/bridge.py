"""微信长轮询、持久收件、适配器调用及定向回复。"""

from __future__ import annotations

import asyncio
import logging
import uuid
from collections import deque
from collections.abc import Awaitable, Callable
from contextlib import suppress
from urllib.parse import urlsplit

import httpx

from ._http import weixin_origin
from .adapter import AIAdapterProtocol
from .auth import WeixinAuth
from .ilink_client import MEDIA_TYPE_MAP, ILinkClient, ILinkHTTPError, upload_media
from .inbox import Inbox
from .models import (
    AdapterReply,
    MediaReplyItem,
    Reply,
    ReplyTarget,
    SendReceipt,
    TextReplyItem,
    WeixinMessage,
)
from .storage import WEIXIN_SESSION_PREFIX, RedisStorage, Storage

logger = logging.getLogger(__name__)
Receiver = Callable[[WeixinMessage], Awaitable[None]]


async def _keepalive_typing(
    client: httpx.AsyncClient, ilink: ILinkClient, msg: WeixinMessage, ticket: str
) -> None:
    while True:
        try:
            await ilink.sendtyping(client, msg.from_user_id, msg.context_token, ticket, status=1)
        except (httpx.HTTPError, ILinkHTTPError, ValueError):
            logger.debug("微信输入状态暂不可用")
        await asyncio.sleep(5)


def _normalize_reply(raw: AdapterReply) -> Reply:
    if isinstance(raw, str):
        return Reply(items=[TextReplyItem(raw)] if raw else [])
    return raw


class WeixinBridge:
    """一个实例管理一个账号，一个存储前缀同一时刻只运行一个实例。

    adapter 用于即时回答。receiver 用于持久接单，返回即确认，异常时保留消息供恢复。
    receiver 必须按 delivery_id 幂等处理，默认要求有扫码人身份。
    """

    def __init__(
        self,
        adapter: AIAdapterProtocol | None = None,
        storage: Storage | None = None,
        redis_url: str = "redis://localhost",
        session_ttl: int = 3600,
        max_concurrent_tasks: int = 10,
        auto_download_media: bool = False,
        key_prefix: str = "",
        *,
        receiver: Receiver | None = None,
        require_owner: bool | None = None,
    ) -> None:
        if (adapter is None) == (receiver is None):
            raise ValueError("请只指定 adapter 或 receiver 中的一项")
        if max_concurrent_tasks < 1 or session_ttl < 1:
            raise ValueError("并发数和会话有效期必须为正数")
        self._adapter = adapter
        self._receiver = receiver
        self._require_owner = receiver is not None if require_owner is None else require_owner
        self._storage = storage if storage is not None else RedisStorage(redis_url, key_prefix)
        self._session_ttl = session_ttl
        self._binding_lock = asyncio.Lock()
        self._auth = WeixinAuth(self._storage, binding_lock=self._binding_lock)
        self._task: asyncio.Task[None] | None = None
        self._running = False
        self._max_concurrent_tasks = max_concurrent_tasks
        self._semaphore = asyncio.Semaphore(max_concurrent_tasks)
        self._auto_download_media = auto_download_media

    @property
    def is_running(self) -> bool:
        """轮询任务是否仍在运行。"""
        return self._running and self._task is not None and not self._task.done()

    @property
    def auth(self) -> WeixinAuth:
        """当前账号的登录接口。"""
        return self._auth

    async def is_healthy(self) -> bool:
        """检查本地任务和凭证是否存在，不代表微信已确认在线。"""
        return self.is_running and await self._auth.load_token() is not None

    async def start(self) -> None:
        """启动轮询。使用 wait 观察终止原因。"""
        if self._task and not self._task.done():
            return
        self._running = True
        self._task = asyncio.create_task(self._run(), name="weixin_bridge")
        self._task.add_done_callback(self._report_failure)

    @staticmethod
    def _report_failure(task: asyncio.Task[None]) -> None:
        if not task.cancelled() and (error := task.exception()) is not None:
            logger.error("微信收件停止，请检查绑定或存储 error=%s", type(error).__name__)

    async def wait(self) -> None:
        """等待当前轮询结束，向宿主传播收件和存储异常。"""
        if self._task:
            await asyncio.shield(self._task)

    async def stop(self) -> None:
        """停止长轮询，取消未确认的处理并等待任务收尾。"""
        self._running = False
        task = self._task
        if task is not None and not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    async def interrupted_ids(self) -> tuple[str, ...]:
        """列出需要核对的适配器执行标识，最多保留最近 1024 条。"""
        return await Inbox.interrupted_ids(self._storage)

    async def send_text(
        self,
        target: ReplyTarget,
        text: str,
        *,
        client_id: str | None = None,
        run_id: str | None = None,
    ) -> tuple[SendReceipt, ...]:
        """按原始私聊地址异步回信，账号或扫码人变化后拒发。"""
        async with self._binding_lock:
            account = await self.auth.load_token()
            owner = await self.auth.get_owner_id()
        if (
            not account
            or not target.bot_id
            or target.bot_id != account[1]
            or not owner
            or target.user_id != owner
        ):
            raise PermissionError("回信目标与当前绑定不一致，请核对微信账号")
        if not target.context_token or not text.strip():
            raise ValueError("请提供会话上下文和非空回复")
        async with httpx.AsyncClient() as client:
            return await ILinkClient(account[0], account[2]).send_text(
                client,
                target.user_id,
                target.context_token,
                text,
                client_id=client_id,
                run_id=run_id,
            )

    async def _run(self) -> None:
        try:
            async with self._storage, httpx.AsyncClient() as client:
                while self._running:
                    async with self._binding_lock:
                        account = await self.auth.load_token()
                        owner = await self.auth.get_owner_id()
                    if not account:
                        await asyncio.sleep(10)
                        continue
                    if self._require_owner and (not owner or not account[1]):
                        raise RuntimeError("凭证缺少扫码人身份，请重新扫码绑定")
                    await self._run_account(client, account, owner)
        finally:
            self._running = False

    async def _run_account(
        self, client: httpx.AsyncClient, account: tuple[str, str, str], owner: str | None
    ) -> None:
        token, bot_id, base = account
        ilink = ILinkClient(token, base)
        inbox = Inbox(
            self._storage,
            self._binding_lock,
            token,
            bot_id,
            owner,
            receiver=self._receiver is not None,
        )
        await inbox.restore()
        await ilink.notify(client, start=True)
        try:
            if inbox.pending:
                await self._drain(client, ilink, inbox)
            failures = 0
            while self._running and await self.auth.load_token() == account:
                try:
                    messages, cursor, error = await ilink.getupdates(client, inbox.cursor)
                except ILinkHTTPError as exc:
                    if exc.auth_failed:
                        await self._expired(token)
                        return
                    if not exc.retryable:
                        raise
                    failures += 1
                    await asyncio.sleep(60 if exc.rate_limited else (30 if failures >= 3 else 2))
                    continue
                except httpx.TransportError as exc:
                    failures += 1
                    logger.warning("微信轮询网络故障 error=%s", type(exc).__name__)
                    await asyncio.sleep(30 if failures >= 3 else 2)
                    continue

                if error == -14:
                    await self._expired(token)
                    return
                if error:
                    failures += 1
                    logger.warning("微信拒绝拉取消息 code=%d", error)
                    await asyncio.sleep(30 if failures >= 3 else 2)
                    continue
                failures = 0
                if not self._running or await self.auth.load_token() != account:
                    return
                await inbox.stage(messages, cursor)
                if inbox.pending:
                    await self._drain(client, ilink, inbox)
        finally:
            if await self.auth.load_token() == account:
                await ilink.notify(client, start=False)

    async def _expired(self, token: str) -> None:
        if await self.auth.expire_token(token):
            self._running = False
            callback = getattr(self._adapter, "on_session_expired", None)
            if callback:
                await callback()

    async def _drain(self, client: httpx.AsyncClient, ilink: ILinkClient, inbox: Inbox) -> None:
        # 同一发送者串行，跨发送者只创建有界数量的工作任务。
        grouped: dict[str, list[WeixinMessage]] = {}
        for msg in inbox.pending:
            grouped.setdefault(msg.from_user_id, []).append(msg)
        streams = deque(grouped.values())

        async def worker() -> None:
            while streams and self._running:
                for original in streams.popleft():
                    if not self._running:
                        return
                    account = await self.auth.load_token()
                    if not account or account[0] != ilink.bot_token:
                        return
                    # 回调可修改入参，不能污染其他任务同时保存的恢复点。
                    msg = original.model_copy(deep=True)
                    if self._auto_download_media:
                        await self._download_media_items(client, ilink, msg)
                    if self._receiver is not None:
                        # 下载期间可能已经解绑，不能把旧消息交给新绑定。
                        if await self.auth.load_token() != account:
                            return
                        await self._receiver(msg)
                        await inbox.finish(original.delivery_id)
                    else:
                        await inbox.begin(original.delivery_id)
                        ok = await self._handle_message(client, ilink, msg)
                        await inbox.finish(original.delivery_id, interrupted=not ok)

        tasks = [
            asyncio.create_task(worker(), name="weixin_inbound")
            for _ in range(min(len(streams), self._max_concurrent_tasks))
        ]
        try:
            await asyncio.gather(*tasks)
        finally:
            for task in tasks:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    async def _handle_message(
        self, http_client: httpx.AsyncClient, ilink: ILinkClient, msg: WeixinMessage
    ) -> bool:
        """兼容即时答复适配器。异常留待核对，取消继续传播。"""
        if not msg.text and not any(item.media_bytes is not None for item in msg.items):
            if not msg.has_media or not self._auto_download_media:
                return True
        async with self._semaphore:
            session_key = f"{WEIXIN_SESSION_PREFIX}{msg.to_user_id}:{msg.from_user_id}"
            existing = await self._storage.get(session_key)
            await self._storage.set(session_key, "1", ttl=self._session_ttl)
            try:
                on_new_session = getattr(self._adapter, "on_new_session", None)
                if existing is None and on_new_session:
                    await on_new_session(msg.from_user_id)
                return await self._reply(http_client, ilink, msg)
            except Exception as exc:
                # 第三方适配器可以抛出任意异常，不能让其私密正文进入日志。
                logger.error(
                    "微信适配器处理失败 delivery_id=%s error=%s",
                    msg.delivery_id,
                    type(exc).__name__,
                )
                return False

    async def _reply(
        self, client: httpx.AsyncClient, ilink: ILinkClient, msg: WeixinMessage
    ) -> bool:
        if self._adapter is None:
            raise RuntimeError("未配置微信回复适配器")
        try:
            config = await ilink.getconfig(client, msg.from_user_id, msg.context_token)
        except (httpx.HTTPError, ILinkHTTPError, ValueError):
            config = {}
        ticket = config.get("typing_ticket") if isinstance(config, dict) else None
        typing = (
            asyncio.create_task(_keepalive_typing(client, ilink, msg, ticket)) if ticket else None
        )
        try:
            reply = _normalize_reply(await self._adapter.reply(msg))
            if msg.delivery_id:
                account = await self.auth.load_token()
                if not account or account[0] != ilink.bot_token:
                    return False
            return await self._send_reply(client, ilink, msg, reply)
        finally:
            if typing and ticket:
                typing.cancel()
                with suppress(asyncio.CancelledError):
                    await typing
                try:
                    await ilink.sendtyping(
                        client, msg.from_user_id, msg.context_token, ticket, status=2
                    )
                except (httpx.HTTPError, ILinkHTTPError, ValueError):
                    logger.debug("微信输入状态结束通知失败")

    async def _download_media_items(
        self, client: httpx.AsyncClient, ilink: ILinkClient, msg: WeixinMessage
    ) -> None:
        for item in msg.items:
            if item.type not in (2, 4, 5) and not (item.type == 3 and not item.text):
                continue
            if not (item.encrypt_query_param or item.full_url) or not item.aes_key:
                continue
            try:
                # 自动下载只允许微信的 HTTPS 源站，不跟随附件中的任意外站地址。
                if item.full_url:
                    parts = urlsplit(item.full_url)
                    weixin_origin(f"{parts.scheme}://{parts.netloc}")
                item.media_bytes = await ilink.download_media(
                    client,
                    item.encrypt_query_param or "",
                    item.aes_key,
                    full_url=item.full_url or "",
                )
            except (httpx.HTTPError, ILinkHTTPError, ValueError) as exc:
                logger.warning("微信媒体下载失败 type=%d error=%s", item.type, type(exc).__name__)

    async def _send_reply(
        self, client: httpx.AsyncClient, ilink: ILinkClient, msg: WeixinMessage, reply: Reply
    ) -> bool:
        run_id = str(uuid.uuid4())
        for item in reply.items:
            if isinstance(item, TextReplyItem):
                if not item.text.strip():
                    continue
                if not await ilink.sendmessage(
                    client, msg.from_user_id, msg.context_token, item.text, run_id=run_id
                ):
                    return False
            elif isinstance(item, MediaReplyItem):
                payload = await upload_media(
                    ilink,
                    client,
                    item.data,
                    MEDIA_TYPE_MAP.get(item.media_type, 4),
                    filename=item.filename,
                    to_user_id=msg.from_user_id,
                )
                if not await ilink.sendmessage_items(
                    client, msg.from_user_id, msg.context_token, [payload], run_id=run_id
                ):
                    return False
        return True
