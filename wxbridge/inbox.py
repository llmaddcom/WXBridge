"""单账号收件记录。游标和待处理消息共用一个原子 SET，每个命名空间只运行一个轮询者。"""

from __future__ import annotations

import asyncio
import hashlib
import json
import uuid
from typing import Literal

from pydantic import BaseModel, Field, ValidationError

from .models import WeixinMessage
from .storage import WEIXIN_BOT_TOKEN, WEIXIN_CURSOR, WEIXIN_INBOX, Storage

_HISTORY = 1024


class _Checkpoint(BaseModel):
    schema_version: Literal[1]
    bot_id: str
    owner_id: str | None
    cursor: str
    pending: dict[str, WeixinMessage] = Field(default_factory=dict)
    running: list[str] = Field(default_factory=list)
    recent: list[str] = Field(default_factory=list)
    interrupted: list[str] = Field(default_factory=list)
    receiver: bool

    def accepts(self, msg: WeixinMessage) -> bool:
        """收件与恢复使用同一组私聊归属校验。"""
        return (
            msg.message_type == 1
            and bool(msg.from_user_id)
            and not msg.group_id
            and (not msg.to_user_id or msg.to_user_id == self.bot_id)
            and (not self.owner_id or msg.from_user_id == self.owner_id)
        )


def _decode(raw: str) -> _Checkpoint:
    try:
        saved = _Checkpoint.model_validate_json(raw, strict=True)
    except ValidationError:
        # 验证错误可能携带正文和凭证，不能直接记录。
        raise ValueError("微信收件记录损坏或版本不兼容，请检查存储") from None
    if (
        not saved.model_fields_set.issuperset(_Checkpoint.model_fields)
        or (saved.receiver and saved.running)
        or len(set(saved.running)) != len(saved.running)
        or not set(saved.running).issubset(saved.pending)
        or any(
            not saved.accepts(msg) or msg.to_user_id != saved.bot_id or key != msg.delivery_id
            for key, msg in saved.pending.items()
        )
    ):
        raise ValueError("微信收件记录与绑定或处理状态不一致，请检查存储")
    return saved


def _delivery_id(bot_id: str, msg: WeixinMessage) -> str:
    # 上游可能不提供 ID。此时只能保证本地恢复时复用，同一条上游重投无法辨认。
    source = ("message", msg.message_id) if msg.message_id else ("client", msg.client_id)
    if not source[1]:
        return uuid.uuid4().hex
    data = json.dumps([bot_id, msg.from_user_id, msg.group_id, *source], separators=(",", ":"))
    return hashlib.sha256(data.encode()).hexdigest()


class Inbox:
    """轮询者按批写入。只有未确认的消息保留正文，已完成和中断记录只留摘要 ID。"""

    def __init__(
        self,
        storage: Storage,
        lock: asyncio.Lock,
        token: str,
        bot_id: str,
        owner_id: str | None,
        *,
        receiver: bool,
    ) -> None:
        self._storage = storage
        self._lock = lock
        self._token = token
        self._state = _Checkpoint(
            schema_version=1, bot_id=bot_id, owner_id=owner_id, cursor="", receiver=receiver
        )

    @property
    def cursor(self) -> str:
        return self._state.cursor

    @property
    def pending(self) -> tuple[WeixinMessage, ...]:
        return tuple(self._state.pending.values())

    @staticmethod
    async def interrupted_ids(storage: Storage) -> tuple[str, ...]:
        """读取旧式回复中已中断的接单标识。"""
        raw = await storage.get(WEIXIN_INBOX)
        return tuple(_decode(raw).interrupted) if raw is not None else ()

    async def restore(self) -> None:
        """从原子快照恢复。没有快照时才从旧版游标开始。"""
        raw = await self._storage.get(WEIXIN_INBOX)
        if raw is None:
            self._state.cursor = await self._storage.get(WEIXIN_CURSOR) or ""
            return
        saved = _decode(raw)
        if (saved.bot_id, saved.owner_id) != (self._state.bot_id, self._state.owner_id):
            raise ValueError("收件记录与绑定账号不一致，请检查存储前缀")
        if saved.pending and saved.receiver != self._state.receiver:
            raise ValueError("请先使用原收件模式完成未确认的消息")
        saved.receiver = self._state.receiver
        self._state = saved
        # 普通 AIAdapter 可能已经调用外部工具，崩溃后不能盲目重跑。
        if saved.running:
            for key in tuple(saved.running):
                self._remove(key, interrupted=True)
            await self._save()

    async def stage(self, messages: list[WeixinMessage], cursor: str) -> None:
        """先持久化整批待处理消息和下一游标，再允许分发。"""
        state = self._state
        if state.pending:
            raise RuntimeError("当前收件批次尚未确认")
        known = set(state.recent) | set(state.interrupted)
        for msg in messages:
            if not state.accepts(msg):
                continue
            key = _delivery_id(state.bot_id, msg)
            if key in known:
                continue
            known.add(key)
            state.pending[key] = msg.model_copy(
                update={"delivery_id": key, "to_user_id": state.bot_id}
            )
        if state.pending or cursor != state.cursor:
            state.cursor = cursor
            await self._save()

    async def begin(self, key: str) -> None:
        """标记不可安全重放的旧式适配器即将执行。"""
        async with self._lock:
            self._state.running.append(key)
            await self._write_locked()

    async def finish(self, key: str, *, interrupted: bool = False) -> None:
        """确认单条消息，丢弃原文并保留有界去重记录。"""
        async with self._lock:
            self._remove(key, interrupted=interrupted)
            await self._write_locked()

    def _remove(self, key: str, *, interrupted: bool) -> None:
        state = self._state
        del state.pending[key]
        if key in state.running:
            state.running.remove(key)
        history = state.interrupted if interrupted else state.recent
        history.append(key)
        del history[:-_HISTORY]

    async def _save(self) -> None:
        async with self._lock:
            await self._write_locked()

    async def _write_locked(self) -> None:
        if await self._storage.get(WEIXIN_BOT_TOKEN) != self._token:
            raise RuntimeError("绑定已变更，停止写入旧收件记录")
        await self._storage.set(WEIXIN_INBOX, self._state.model_dump_json())
        # 仅在整批结束时刷新旧游标，支持旧版调用方读取进度。
        if not self._state.pending and self.cursor:
            await self._storage.set(WEIXIN_CURSOR, self.cursor)
