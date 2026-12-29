"""微信 iLink 独立客户端。支持即时回答和持久接单后按原会话异步回信。"""

import logging as _logging

from ._version import __version__
from .adapter import AIAdapter, AIAdapterProtocol
from .auth import WeixinAuth
from .bridge import Receiver, WeixinBridge
from .ilink_client import ILinkClient, ILinkHTTPError, MediaTooLargeError, PartialSendError
from .models import (
    AdapterReply,
    MediaReplyItem,
    MessageItem,
    MessageReference,
    PartialText,
    Reply,
    ReplyItem,
    ReplyTarget,
    SendReceipt,
    TextReplyItem,
    WeixinMessage,
    parse_messages_from_raw,
)
from .storage import DictStorage, RedisStorage, Storage

__all__ = [
    # 核心接口
    "WeixinBridge",
    "Receiver",
    "AIAdapter",
    "AIAdapterProtocol",
    # 数据模型
    "WeixinMessage",
    "MessageItem",
    "MessageReference",
    "PartialText",
    "SendReceipt",
    "ILinkClient",
    "__version__",
    "parse_messages_from_raw",
    # 回复类型（适配器返回值）
    "AdapterReply",
    "Reply",
    "TextReplyItem",
    "MediaReplyItem",
    "ReplyItem",
    "ReplyTarget",
    # 存储后端
    "Storage",
    "DictStorage",
    "RedisStorage",
    # 认证管理
    "WeixinAuth",
    # HTTP 错误
    "ILinkHTTPError",
    "PartialSendError",
    "MediaTooLargeError",
    # 日志配置
    "configure_logging",
]


def configure_logging(level: int = _logging.INFO) -> None:
    """配置 WXBridge 默认日志格式，程序启动时调用一次"""
    _logging.basicConfig(
        level=level,
        format="%(asctime)s.%(msecs)03d [%(levelname)s] %(name)s: %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )
