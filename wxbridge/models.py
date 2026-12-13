"""
WXBridge 数据模型

定义微信消息相关的 Pydantic 数据模型，以及适配器回复类型。
"""

from __future__ import annotations

import base64
from dataclasses import dataclass, field
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field


class PartialText(BaseModel):
    """微信返回的局部引用位置，不据此推断未随消息发送的正文。"""

    start: str = ""
    end: str = ""
    startindex: int = 0
    endindex: int = 0
    quotemd5: str = ""


class MessageReference(BaseModel):
    """引用的消息，正文可能只在宿主的历史记录里。"""

    svr_id: str = ""
    title: str | None = None
    text: str | None = None
    partial_text: PartialText | None = None
    schema_version: int = 1


@dataclass(frozen=True)
class ReplyTarget:
    """只保存定向回信需要的字段，context_token 应与登录凭证同等保护。"""

    bot_id: str
    user_id: str
    context_token: str = field(repr=False)
    schema_version: int = 1


@dataclass(frozen=True)
class SendReceipt:
    """单次请求的回执。accepted 只代表平台受理，不代表已读。"""

    client_id: str
    ret: int | None
    message_id: str | None
    status: Literal["accepted", "rejected", "unknown"]
    schema_version: int = 1


class MessageItem(BaseModel):
    """消息条目，对应 item_list 中的单个元素"""

    model_config = ConfigDict(arbitrary_types_allowed=True)

    type: int  # 1=TEXT, 2=IMAGE, 3=VOICE(STT), 4=FILE, 5=VIDEO, 11/12=工具调用(忽略)
    text: str | None = None  # TEXT 或语音 STT 转写时有值

    encode_type: int | None = None
    ref_msg: MessageReference | None = None

    # 媒体 CDN 引用字段（来自 API 响应，type=2/4/5 时填充）
    encrypt_query_param: str | None = None  # CDN 下载 query string
    aes_key: str | None = None  # Base64 编码的 AES-128 密钥
    full_url: str | None = None  # 服务端直出完整下载 URL（官方 v2.3.x+，优先）

    # 文件元数据（type=4 时填充）
    filename: str | None = None
    filesize: int | None = None

    # 由 bridge 下载后填充，不参与序列化
    media_bytes: bytes | None = Field(default=None, exclude=True)


class WeixinMessage(BaseModel):
    """
    来自 getupdates 的单条微信消息。

    message_type: 1=用户发送, 2=Bot 自身发出（需跳过）
    context_token: 必须原样回传给 sendmessage，否则关联失败
    """

    seq: int = 0
    message_id: str = ""
    client_id: str = ""
    group_id: str = ""
    # 收件时由桥接层分配，重放时使用同一键。
    delivery_id: str = ""
    schema_version: int = 1
    from_user_id: str = ""
    to_user_id: str = ""
    create_time_ms: int = 0
    session_id: str = ""
    message_type: int = 0  # 1=USER, 2=BOT
    message_state: int = 0
    context_token: str = Field(default="", repr=False)
    items: list[MessageItem] = Field(default_factory=list)

    @property
    def reply_target(self) -> ReplyTarget:
        """返回当前私聊的回信地址，供宿主在完成任务后使用。"""
        if self.message_type != 1 or self.group_id or not self.from_user_id or not self.to_user_id:
            raise ValueError("消息缺少有效的私聊回信地址")
        return ReplyTarget(self.to_user_id, self.from_user_id, self.context_token)

    @property
    def text(self) -> str | None:
        """提取可读文本（TEXT 或语音 STT 转写），返回第一个非空文本"""
        for item in self.items:
            if item.text:
                return item.text
        return None

    @property
    def has_media(self) -> bool:
        """消息含图片/文件/视频时为 True，用于区分媒体消息与空文本消息"""
        return any(item.type in (2, 4, 5) for item in self.items)

    @property
    def media_items(self) -> list[MessageItem]:
        """返回所有媒体条目（图片/文件/视频），以及已下载的原始音频的语音条目"""
        return [
            item
            for item in self.items
            if item.type in (2, 4, 5) or (item.type == 3 and item.media_bytes is not None)
        ]


# ----------------------------------------------------------------
# 适配器回复类型
# ----------------------------------------------------------------


@dataclass
class TextReplyItem:
    """文本回复条目"""

    text: str


@dataclass
class MediaReplyItem:
    """
    媒体回复条目。调用方提供原始字节，bridge 负责加密上传。

    media_type: "image" | "voice" | "file" | "video"
    filename:   文件类型必填，其他类型可选
    """

    data: bytes
    media_type: str  # "image" | "voice" | "file" | "video"
    filename: str = ""


# Python 3.10 union 类型别名
ReplyItem = TextReplyItem | MediaReplyItem


@dataclass
class Reply:
    """
    结构化回复，可包含文本和媒体条目的任意组合。
    bridge 按顺序逐项发送，每项对应一次 sendmessage 调用。

    Example:
        # 纯文本
        Reply.text("你好")

        # 纯图片
        Reply.image(img_bytes)

        # 文本 + 图片
        Reply(items=[TextReplyItem("这是图片"), MediaReplyItem(img_bytes, "image")])
    """

    items: list[ReplyItem] = field(default_factory=list)

    @staticmethod
    def text(content: str) -> Reply:
        """创建纯文本回复"""
        return Reply(items=[TextReplyItem(content)])

    @staticmethod
    def image(data: bytes) -> Reply:
        """创建图片回复"""
        return Reply(items=[MediaReplyItem(data=data, media_type="image")])

    @staticmethod
    def file(data: bytes, filename: str) -> Reply:
        """创建文件回复"""
        return Reply(items=[MediaReplyItem(data=data, media_type="file", filename=filename)])

    @staticmethod
    def video(data: bytes, filename: str = "") -> Reply:
        """创建视频回复"""
        return Reply(items=[MediaReplyItem(data=data, media_type="video", filename=filename)])


# 适配器返回类型别名：str（向后兼容）或 Reply（结构化回复）
AdapterReply = str | Reply


def _reference(raw: dict[str, Any]) -> MessageReference | None:
    if not raw:
        return None
    item = raw.get("message_item") or {}
    body = item.get("text_item") or item.get("voice_item") or {}
    return MessageReference(
        svr_id=str(raw.get("svr_id") or ""),
        title=raw.get("title"),
        text=body.get("text"),
        partial_text=raw.get("partial_text"),
    )


def _parse_item(item: dict[str, Any]) -> MessageItem:
    kind = item.get("type", 0)
    field_name = {
        1: "text_item",
        2: "image_item",
        3: "voice_item",
        4: "file_item",
        5: "video_item",
    }.get(kind, "")
    payload = item.get(field_name) or {}
    media = payload.get("media") or {}
    aes_key = media.get("aes_key")
    # 图片还可能在外层携带十六进制密钥。
    if kind == 2 and payload.get("aeskey"):
        try:
            key = bytes.fromhex(payload["aeskey"])
            if len(key) == 16:
                aes_key = base64.b64encode(key).decode()
        except (ValueError, TypeError):
            aes_key = media.get("aes_key")
    return MessageItem(
        type=kind,
        text=payload.get("text") if kind in (1, 3) else None,
        ref_msg=_reference(item.get("ref_msg") or {}),
        encode_type=payload.get("encode_type") if kind == 3 else None,
        encrypt_query_param=media.get("encrypt_query_param") or payload.get("encrypt_query_param"),
        aes_key=aes_key,
        full_url=media.get("full_url") or payload.get("full_url"),
        filename=payload.get("file_name") or payload.get("name"),
        filesize=payload.get("rawsize", payload.get("len")) if kind == 4 else None,
    )


def parse_messages_from_raw(raw: list[dict[str, Any]]) -> list[WeixinMessage]:
    """解析用户消息，保留 64 位原始 ID，跳过工具进度条目。"""
    return [
        WeixinMessage(
            seq=m.get("seq") or 0,
            message_id=str(m.get("message_id") or ""),
            client_id=str(m.get("client_id") or ""),
            group_id=str(m.get("group_id") or ""),
            from_user_id=m.get("from_user_id") or "",
            to_user_id=m.get("to_user_id") or "",
            create_time_ms=m.get("create_time_ms") or 0,
            session_id=m.get("session_id") or "",
            message_type=m.get("message_type") or 0,
            message_state=m.get("message_state") or 0,
            context_token=m.get("context_token") or "",
            items=[
                _parse_item(i) for i in m.get("item_list") or [] if i.get("type") not in (11, 12)
            ],
        )
        for m in raw
    ]
