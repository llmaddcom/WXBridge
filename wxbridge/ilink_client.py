"""
iLink Bot API HTTP 客户端

职责：封装腾讯 iLink Bot API 的所有 HTTP 调用（长轮询拉消息、发消息、媒体上传/下载、登录二维码）。

协议说明：
  - 基础地址：https://ilinkai.weixin.qq.com
  - CDN 地址：https://novac2c.cdn.weixin.qq.com/c2c
  - 鉴权：Authorization: Bearer <bot_token> + AuthorizationType: ilink_bot_token
  - 扫码状态使用 GET，其余接口使用 POST JSON
  - errcode=-14 表示 session 过期，需重新登录
"""

from __future__ import annotations

import base64
import logging
import os
import secrets
import uuid
from typing import Any

import httpx

from ._http import ILinkHTTPError as ILinkHTTPError
from ._http import check_response as _check_response
from ._http import private_request
from ._version import __version__
from .models import SendReceipt, WeixinMessage, parse_messages_from_raw

logger = logging.getLogger(__name__)

ILINK_BASE_URL = "https://ilinkai.weixin.qq.com"
# 登录相关请求固定打这个地址（官方 SDK login-qr.ts FIXED_BASE_URL），
# 与业务 base_url 可能不同（业务地址在扫码成功后由服务端下发 baseurl）。
ILINK_LOGIN_BASE_URL = "https://ilinkai.weixin.qq.com"
CHANNEL_VERSION = "2.4.10"
# iLink-App-Id：官方 package.json ilink_appid = "bot"
ILINK_APP_ID = "bot"
# 使用独立客户端标识，和宿主的账户信息无关。
BOT_AGENT = f"WXBridge/{__version__}"


def _client_version_uint32(version: str = CHANNEL_VERSION) -> str:
    """
    将版本号编码为 iLink-App-ClientVersion（uint32 十进制字符串）。

    官方 SDK api.ts buildClientVersion：major<<16 | minor<<8 | patch。
    例：2.4.6 → (2<<16)|(4<<8)|6 = 132102
    """
    parts = (version.split(".") + ["0", "0", "0"])[:3]
    try:
        major, minor, patch = (int(p) & 0xFF for p in parts)
    except ValueError:
        raise ValueError("协议版本无效") from None
    return str((major << 16) | (minor << 8) | patch)


_CLIENT_VERSION = _client_version_uint32()

# 媒体类型映射（字符串 → sendmessage item_list type 整数）
MEDIA_TYPE_MAP: dict[str, int] = {
    "image": 2,
    "voice": 3,
    "file": 4,
    "video": 5,
}

# sendmessage MessageItemType → getuploadurl UploadMediaType 映射
# MessageItemType: 2=image, 3=voice, 4=file, 5=video
# UploadMediaType: 1=image, 2=video, 3=file, 4=voice（来自官方 SDK types.ts）
_MSG_TYPE_TO_UPLOAD_TYPE: dict[int, int] = {
    2: 1,  # image
    3: 4,  # voice
    4: 3,  # file
    5: 2,  # video
}

# 超时配置（秒）
_TIMEOUT_GETUPDATES = 40  # 服务端长轮询 35s，客户端多留 5s 余量
_TIMEOUT_SEND = 15
_TIMEOUT_QR_POLL = 40
_TIMEOUT_DEFAULT = 15
_TIMEOUT_CDN = 60  # CDN 上传可能较慢
_TIMEOUT_DOWNLOAD_IDLE = 30  # 下载不限总时长，这么久没有新数据才算断流（官方 idleTimeoutMs）
_TIMEOUT_TYPING = 10

# 单条文本消息长度上限（分段发送时每段不超过此字符数）
# 官方 SDK textChunkLimit = 4000（channel.ts），按 JS UTF-16 字符计
_MAX_MESSAGE_LENGTH = 4000


# ----------------------------------------------------------------
# 工具函数
# ----------------------------------------------------------------


def _make_uin_header() -> str:
    """
    生成随机 X-WECHAT-UIN header

    协议要求：base64(随机 uint32 的十进制字符串)
    """
    val = str(secrets.randbits(32))
    return base64.b64encode(val.encode()).decode()


def _auth_headers(bot_token: str) -> dict[str, str]:
    return {
        "Content-Type": "application/json",
        "AuthorizationType": "ilink_bot_token",
        "Authorization": f"Bearer {bot_token}",
        "X-WECHAT-UIN": _make_uin_header(),
        # 官方 v2.4.3 起所有 CGI 请求都携带这两个头（api.ts buildCommonHeaders）
        "iLink-App-Id": ILINK_APP_ID,
        "iLink-App-ClientVersion": _CLIENT_VERSION,
    }


def _qr_headers() -> dict[str, str]:
    return {"iLink-App-Id": ILINK_APP_ID, "iLink-App-ClientVersion": _CLIENT_VERSION}


def _business_error(data: dict[str, Any]) -> int | None:
    if not isinstance(data, dict):
        raise ValueError("微信响应格式无效，请核对请求结果")
    codes: list[int] = []
    for key in ("ret", "errcode"):
        value = data.get(key)
        if value is None:
            continue
        if isinstance(value, str) and value.removeprefix("-").isdecimal():
            value = int(value)
        if type(value) is not int:
            raise ValueError("微信返回的状态码无效，请核对请求结果")
        codes.append(value)
    if -14 in codes:
        return -14
    return next((code for code in codes if code != 0), None)


def _chunks(text: str) -> list[str]:
    """按 UTF-16 代码单元计数，保持一个 Unicode 字符完整。

    优先在空行处分段，其次换行，都没有才硬切。各段相连等于原文。
    """
    result = []
    while True:
        length = end = 0
        for char in text:
            length += 2 if ord(char) > 0xFFFF else 1
            if length > _MAX_MESSAGE_LENGTH:
                break
            end += 1
        if end == len(text):
            result.append(text)
            return result
        for mark in ("\n\n", "\n"):
            found = text.rfind(mark, 0, end)
            # 断点太靠前会切出很短的一段，不如换下一种。
            if found >= end // 2:
                end = found + len(mark)
                break
        result.append(text[:end])
        text = text[end:]


def _base_info() -> dict[str, str]:
    # 官方 v2.3.1 起 base_info 增加 bot_agent（UA 语义，ASCII，≤256 字节）
    return {"channel_version": CHANNEL_VERSION, "bot_agent": BOT_AGENT}


_CDN_UPLOAD_MAX_RETRIES = 3


async def upload_to_cdn(
    client: httpx.AsyncClient,
    encrypted_data: bytes,
    upload_full_url: str = "",
    upload_param: str = "",
    filekey: str = "",
) -> str:
    """
    将 AES 加密后的媒体内容 POST 上传到 CDN，失败时自动重试（最多 3 次）。

    Args:
        client:           httpx 客户端
        encrypted_data:   AES-128-ECB 加密后的字节
        upload_full_url:  getuploadurl 响应中的 upload_full_url（预签名直链，优先使用）
        upload_param:     getuploadurl 响应中的 upload_param（fallback）
        filekey:          本次上传的 filekey（upload_param 路径时必填）

    Returns:
        CDN 响应头 x-encrypted-param（用作出站消息的 encrypt_query_param）
    """
    import urllib.parse

    from .media import CDN_BASE_URL

    trimmed_full = upload_full_url.strip() if upload_full_url else ""
    if trimmed_full:
        cdn_url = trimmed_full
    elif upload_param:
        cdn_url = (
            f"{CDN_BASE_URL}/upload"
            f"?encrypted_query_param={urllib.parse.quote(upload_param)}"
            f"&filekey={urllib.parse.quote(filekey)}"
        )
    else:
        raise ValueError("upload_to_cdn: 需要 upload_full_url 或 upload_param")

    last_error: Exception | None = None
    for attempt in range(1, _CDN_UPLOAD_MAX_RETRIES + 1):
        try:
            resp = await private_request(
                client,
                "POST",
                cdn_url,
                content=encrypted_data,
                headers={"Content-Type": "application/octet-stream"},
                timeout=_TIMEOUT_CDN,
            )
            _check_response(resp)
            # 注意：x-encrypted-param 是下载凭证，不要 info 级打印完整响应头（含签名参数）
            logger.debug("CDN upload response: status=%s", resp.status_code)
            download_param = resp.headers.get("x-encrypted-param", "")
            if not download_param:
                raise ValueError("CDN 上传响应缺少 x-encrypted-param 头")
            return str(download_param)
        except (httpx.ConnectError, httpx.ConnectTimeout) as e:
            last_error = e
            if attempt < _CDN_UPLOAD_MAX_RETRIES:
                logger.warning("CDN 连接失败，准备重试 attempt=%d", attempt)
            else:
                logger.error("CDN 连接重试耗尽 attempts=%d", _CDN_UPLOAD_MAX_RETRIES)

    raise last_error or ValueError("CDN 上传失败")


async def upload_media(
    ilink: ILinkClient,
    client: httpx.AsyncClient,
    data: bytes,
    media_type_int: int,
    filename: str = "",
    to_user_id: str = "",
) -> dict[str, Any]:
    """
    完整媒体上传流程：生成密钥 → AES 加密 → getuploadurl → POST CDN。

    Args:
        ilink:          ILinkClient 实例（用于调用 getuploadurl）
        client:         httpx 客户端
        data:           原始（未加密）媒体字节
        media_type_int: sendmessage item type（2=图片, 3=语音, 4=文件, 5=视频）
        filename:       文件名（type=4 必填，其他可选）
        to_user_id:     目标用户 iLink UID（getuploadurl 必填）

    Returns:
        可直接放入 sendmessage_items item_list 的字典，例如：
        {"type": 2, "image_item": {"media": {"encrypt_query_param": "...", "aes_key": "..."}}}
    """
    from .media import (
        _require_cryptography,
        aes_encrypt,
        aes_key_to_b64,
        aes_key_to_hex,
        generate_aes_key,
        md5_bytes,
    )

    _require_cryptography()

    key = generate_aes_key()
    aes_key_b64 = aes_key_to_b64(key)  # sendmessage media.aes_key 格式
    aes_key_hex = aes_key_to_hex(key)  # getuploadurl aeskey 格式（官方 SDK）
    raw_md5 = md5_bytes(data)
    raw_size = len(data)

    encrypted = aes_encrypt(data, key)
    enc_size = len(encrypted)

    # sendmessage MessageItemType → getuploadurl UploadMediaType 转换
    upload_type = _MSG_TYPE_TO_UPLOAD_TYPE.get(media_type_int, 3)  # 默认 FILE=3

    # filekey：官方 SDK 用 randomBytes(16).hex()（32 位 hex），对齐其指纹
    filekey = os.urandom(16).hex()
    upload_info = await ilink.getuploadurl(
        client,
        filekey=filekey,
        media_type=upload_type,
        to_user_id=to_user_id,
        raw_size=raw_size,
        raw_md5=raw_md5,
        encrypted_size=enc_size,
        aes_key_hex=aes_key_hex,
        no_need_thumb=True,
    )

    # 官方 SDK 优先使用 upload_full_url（预签名直链），fallback 到 upload_param
    upload_full_url = (upload_info.get("upload_full_url") or "").strip()
    upload_param_str = upload_info.get("upload_param") or ""
    if not upload_full_url and not upload_param_str:
        keys = list(upload_info.keys())
        raise ValueError(f"getuploadurl 未返回 upload_full_url / upload_param，响应键：{keys}")

    # 从 CDN POST 响应头取 encrypt_query_param（官方 SDK cdn-upload.ts）
    encrypt_query_param = await upload_to_cdn(
        client,
        encrypted_data=encrypted,
        upload_full_url=upload_full_url,
        upload_param=upload_param_str,
        filekey=filekey,
    )
    if not encrypt_query_param:
        raise ValueError("CDN 上传响应缺少 x-encrypted-param 头")

    # 构造 item 字典（media 子对象结构与入站一致）
    _type_to_field = {2: "image_item", 3: "voice_item", 4: "file_item", 5: "video_item"}
    field_name = _type_to_field.get(media_type_int, "file_item")

    media_payload: dict[str, Any] = {
        "encrypt_query_param": encrypt_query_param,
        "aes_key": aes_key_b64,
        "encrypt_type": 1,
    }
    item_inner: dict[str, Any] = {"media": media_payload}
    if media_type_int == 2:
        # image_item: mid_size = 密文大小（官方 SDK send.ts sendImageMessageWeixin）
        item_inner["mid_size"] = enc_size
    elif media_type_int == 5:
        # video_item: video_size = 密文大小（官方 SDK send.ts sendVideoMessageWeixin）
        item_inner["video_size"] = enc_size
    elif media_type_int == 4:
        # file_item: file_name + len 明文大小字符串（官方 SDK send.ts sendFileMessageWeixin）
        if filename:
            item_inner["file_name"] = filename
        item_inner["len"] = str(raw_size)

    result = {"type": media_type_int, field_name: item_inner}
    # 不 info 级打印完整 item（含 aes_key）
    logger.debug("upload_media 构造 item | type=%d | enc_size=%d", media_type_int, enc_size)
    return result


# ----------------------------------------------------------------
# 客户端
# ----------------------------------------------------------------


class PartialSendError(Exception):
    """分段发送中断。receipts 保存已经响应的各段，client_id 指向结果待核对的段。"""

    def __init__(self, receipts: tuple[SendReceipt, ...], client_id: str) -> None:
        super().__init__("微信分段发送中断，请核对回执后再处理剩余内容")
        self.receipts = receipts
        self.client_id = client_id


class MediaTooLargeError(ValueError):
    """入站媒体超过调用方给的上限，已停止下载。"""

    def __init__(self, max_bytes: int) -> None:
        super().__init__("微信媒体超过下载上限")
        self.max_bytes = max_bytes


class ILinkClient:
    """
    腾讯 iLink Bot API 客户端

    持有 bot_token 和 base_url，外部注入后即可调用。
    不持有 httpx.AsyncClient，由调用方传入（便于连接复用）。
    """

    def __init__(self, bot_token: str, base_url: str = ILINK_BASE_URL) -> None:
        self.bot_token = bot_token
        self.base_url = base_url.rstrip("/")
        self._poll_timeout = _TIMEOUT_GETUPDATES

    def _url(self, path: str) -> str:
        return f"{self.base_url}{path}"

    async def getupdates(
        self,
        client: httpx.AsyncClient,
        cursor: str = "",
    ) -> tuple[list[WeixinMessage], str, int | None]:
        """
        长轮询拉取新消息

        服务端最长 35s 才返回（无新消息时阻塞），客户端超时设为 40s。

        Returns:
            (messages, new_cursor, errcode)
            errcode=-14 → session 过期，需重新登录
        """
        resp = await client.post(
            self._url("/ilink/bot/getupdates"),
            headers=_auth_headers(self.bot_token),
            follow_redirects=False,
            json={"get_updates_buf": cursor, "base_info": _base_info()},
            timeout=self._poll_timeout,
        )
        _check_response(resp)
        data = resp.json()
        if not isinstance(data, dict):
            raise ValueError("微信收件响应格式无效，请稍后重试")
        errcode = _business_error(data)
        if errcode:
            return [], cursor, errcode
        requested = data.get("longpolling_timeout_ms")
        if isinstance(requested, int) and requested > 0:
            # 服务端长轮询窗口外再给网络 5 秒余量，防止错误配置导致无限等待。
            self._poll_timeout = min(120, max(10, requested // 1000 + 5))
        raw = data.get("msgs", [])
        new_cursor = data.get("get_updates_buf", "")
        if (
            not isinstance(new_cursor, str)
            or not isinstance(raw, list)
            or not all(isinstance(msg, dict) for msg in raw)
        ):
            raise ValueError("微信消息或游标格式无效，已停止同步")
        return parse_messages_from_raw(raw), new_cursor or cursor, errcode

    async def send_items(
        self,
        client: httpx.AsyncClient,
        to_user_id: str,
        context_token: str,
        item_list: list[dict[str, Any]],
        client_id: str | None = None,
        suppress_empty_token_warn: bool = False,
        run_id: str | None = None,
    ) -> SendReceipt:
        """提交一条图文或媒体消息，返回平台回执，不自动重发。"""
        client_id = client_id or str(uuid.uuid4())
        if not context_token and not suppress_empty_token_warn:
            logger.warning("sendmessage_items: context_token 为空，消息可能无法关联")

        msg_payload: dict[str, Any] = {
            "from_user_id": "",
            "to_user_id": to_user_id,
            "client_id": client_id,
            "message_type": 2,
            "message_state": 2,
            "context_token": context_token,
            "item_list": item_list,
        }
        if run_id:
            msg_payload["run_id"] = run_id

        resp = await client.post(
            self._url("/ilink/bot/sendmessage"),
            headers=_auth_headers(self.bot_token),
            follow_redirects=False,
            json={"msg": msg_payload, "base_info": _base_info()},
            timeout=_TIMEOUT_SEND,
        )
        _check_response(resp)
        if not resp.content.strip():
            raise ValueError("微信发送接口返回空响应，无法确认投递结果")
        data = resp.json()
        if not isinstance(data, dict):
            raise ValueError("微信发送回执格式无效，请核对实际投递结果")
        error = _business_error(data)
        message_id = str(data.get("message_id") or "") or None
        if error:
            logger.warning("微信拒绝发送 ret=%d", error)
            return SendReceipt(client_id, error, message_id, "rejected")
        # 正常的文字回执常常只有 message_id，不带 ret。只有 ret=0 而没有 message_id 时，
        # 手机上多半收不到，不能当作已受理。
        ret = 0 if data.get("ret") == 0 else None
        return SendReceipt(client_id, ret, message_id, "accepted" if message_id else "unknown")

    async def sendmessage_items(
        self,
        client: httpx.AsyncClient,
        to_user_id: str,
        context_token: str,
        item_list: list[dict[str, Any]],
        client_id: str | None = None,
        suppress_empty_token_warn: bool = False,
        run_id: str | None = None,
    ) -> bool:
        """兼容旧布尔接口，只有明确拒绝才返回 False。"""
        receipt = await self.send_items(
            client,
            to_user_id,
            context_token,
            item_list,
            client_id,
            suppress_empty_token_warn,
            run_id,
        )
        return receipt.status != "rejected"

    async def send_text(
        self,
        client: httpx.AsyncClient,
        to_user_id: str,
        context_token: str,
        text: str,
        client_id: str | None = None,
        run_id: str | None = None,
    ) -> tuple[SendReceipt, ...]:
        """逐段发送并保留每段回执。明确拒绝时停止，已提交的分段不重发。"""
        receipts: list[SendReceipt] = []
        for index, chunk in enumerate(_chunks(text)):
            part_id = f"{client_id}-{index}" if index and client_id else client_id
            part_id = part_id or str(uuid.uuid4())
            try:
                receipt = await self.send_items(
                    client,
                    to_user_id,
                    context_token,
                    [{"type": 1, "text_item": {"text": chunk}}],
                    client_id=part_id,
                    run_id=run_id,
                )
            except (httpx.HTTPError, ILinkHTTPError, ValueError) as exc:
                if not receipts:
                    raise
                raise PartialSendError(tuple(receipts), part_id) from exc
            receipts.append(receipt)
            if receipt.status == "rejected":
                break
        return tuple(receipts)

    async def sendmessage(
        self,
        client: httpx.AsyncClient,
        to_user_id: str,
        context_token: str,
        text: str,
        client_id: str | None = None,
        run_id: str | None = None,
    ) -> bool:
        """兼容原有发送接口。需要核对分段结果时用 send_text。"""
        receipts = await self.send_text(client, to_user_id, context_token, text, client_id, run_id)
        return all(receipt.status != "rejected" for receipt in receipts)

    async def download_media(
        self,
        client: httpx.AsyncClient,
        encrypt_query_param: str,
        aes_key_b64: str,
        full_url: str = "",
        *,
        max_bytes: int = 0,
    ) -> bytes:
        """
        从 CDN 下载并解密媒体文件。不限总时长，30 秒没有新数据时超时。

        Args:
            encrypt_query_param: 来自消息 item 的 CDN query string（base64 编码）
            aes_key_b64:         来自消息 item 的 Base64 AES 密钥
            full_url:            服务端直出的完整下载 URL（优先，官方 v2.3.x+ media.full_url）
            max_bytes:           原文件的字节上限，0 表示不限。超出时停止下载

        Returns:
            解密后的原始字节

        Raises:
            MediaTooLargeError: 文件超过 max_bytes
        """
        from .media import _require_cryptography, aes_decrypt, aes_key_from_b64

        _require_cryptography()

        import urllib.parse

        from .media import CDN_BASE_URL

        # 官方 v2.3.x+：优先用服务端直出 full_url，否则回退客户端拼接
        if full_url:
            url = full_url
        else:
            # 官方 SDK cdn-url.ts：/download?encrypted_query_param={url_encoded_param}
            encoded = urllib.parse.quote(encrypt_query_param, safe="")
            url = f"{CDN_BASE_URL}/download?encrypted_query_param={encoded}"
        resp = await private_request(
            client, "GET", url, timeout=_TIMEOUT_DOWNLOAD_IDLE, stream=True
        )
        encrypted = bytearray()
        try:
            _check_response(resp)
            async for block in resp.aiter_bytes():
                encrypted += block
                # 密文按 16 字节补齐，比原文件至多多一个分组。
                if max_bytes and len(encrypted) > max_bytes + 16:
                    raise MediaTooLargeError(max_bytes)
        finally:
            await resp.aclose()
        data = aes_decrypt(bytes(encrypted), aes_key_from_b64(aes_key_b64))
        if max_bytes and len(data) > max_bytes:
            raise MediaTooLargeError(max_bytes)
        return data

    async def getconfig(
        self,
        client: httpx.AsyncClient,
        to_user_id: str,
        context_token: str,
    ) -> dict[str, Any]:
        """
        获取对话配置（含 typing_ticket，用于 sendtyping）

        Returns:
            原始 API 响应字典
        """
        resp = await client.post(
            self._url("/ilink/bot/getconfig"),
            headers=_auth_headers(self.bot_token),
            follow_redirects=False,
            json={
                # 官方 SDK api.ts：getconfig 用 ilink_user_id（不是 to_user_id）
                "ilink_user_id": to_user_id,
                "context_token": context_token,
                "base_info": _base_info(),
            },
            timeout=_TIMEOUT_DEFAULT,
        )
        _check_response(resp)
        return resp.json()  # type: ignore[no-any-return]

    async def sendtyping(
        self,
        client: httpx.AsyncClient,
        to_user_id: str,
        context_token: str,
        typing_ticket: str,
        status: int = 1,
    ) -> bool:
        """
        发送输入状态指示（"对方正在输入..."）

        Args:
            typing_ticket: 从 getconfig 获取
            status:        1=输入中, 2=取消

        Returns:
            True=成功
        """
        resp = await client.post(
            self._url("/ilink/bot/sendtyping"),
            headers=_auth_headers(self.bot_token),
            follow_redirects=False,
            json={
                # 官方 SDK：sendtyping 只发 ilink_user_id + typing_ticket + status
                # （无 to_user_id / context_token）
                "ilink_user_id": to_user_id,
                "typing_ticket": typing_ticket,
                "status": status,
                "base_info": _base_info(),
            },
            timeout=_TIMEOUT_TYPING,
        )
        _check_response(resp)
        data = resp.json()
        return _business_error(data) is None

    async def getuploadurl(
        self,
        client: httpx.AsyncClient,
        filekey: str,
        media_type: int,
        raw_size: int,
        raw_md5: str,
        encrypted_size: int,
        aes_key_hex: str,
        to_user_id: str = "",
        no_need_thumb: bool = True,
    ) -> dict[str, Any]:
        """
        申请 CDN 上传地址

        Args:
            filekey:        UUID，本次上传的唯一标识
            media_type:     UploadMediaType（1=图片, 2=视频, 3=文件, 4=语音）
            raw_size:       未加密数据大小（字节）
            raw_md5:        未加密数据的 hex MD5
            encrypted_size: 加密后数据大小（字节）
            aes_key_hex:    hex 字符串格式的 AES-128 密钥（官方 SDK cdn-upload.ts）
            to_user_id:     目标用户 iLink UID（官方 SDK 必填）
            no_need_thumb:  是否跳过缩略图上传 URL，默认 True

        Returns:
            原始 API 响应；含 upload_full_url（服务端直出完整上传 URL，优先）
            或 upload_param（客户端拼接用参数）。
        """
        resp = await client.post(
            self._url("/ilink/bot/getuploadurl"),
            headers=_auth_headers(self.bot_token),
            follow_redirects=False,
            json={
                "filekey": filekey,
                "media_type": media_type,
                "to_user_id": to_user_id,
                "rawsize": raw_size,
                "rawfilemd5": raw_md5,
                "filesize": encrypted_size,
                "no_need_thumb": no_need_thumb,
                "aeskey": aes_key_hex,
                "base_info": _base_info(),
            },
            timeout=_TIMEOUT_DEFAULT,
        )
        _check_response(resp)
        data = resp.json()
        return data  # type: ignore[no-any-return]

    async def get_qrcode(
        self,
        client: httpx.AsyncClient,
        local_token_list: list[str] | None = None,
        *,
        verify_pin: bool = False,
    ) -> tuple[str, str]:
        """获取本人绑定二维码。是否需要输入 PIN 最终由服务端决定。"""
        body: dict[str, Any] = {"local_token_list": (local_token_list or [])[:10]}
        if verify_pin:
            body["bot_spam_business_data"] = base64.b64encode(b'{"verify_pin":1}').decode()
        headers = _auth_headers("")
        del headers["Authorization"]
        resp = await client.post(
            self._url("/ilink/bot/get_bot_qrcode"),
            params={"bot_type": "3"},
            headers=headers,
            json=body,
            follow_redirects=False,
            timeout=_TIMEOUT_DEFAULT,
        )
        _check_response(resp)
        data = resp.json()
        if _business_error(data):
            raise ValueError("获取微信二维码失败，请稍后重试")
        qr, image = data.get("qrcode"), data.get("qrcode_img_content", "")
        if not isinstance(qr, str) or not qr.strip() or not isinstance(image, str):
            raise ValueError("微信二维码格式无效，请重新获取")
        return qr, image

    async def poll_qrcode_status(
        self,
        client: httpx.AsyncClient,
        qrcode_token: str,
        verify_code: str = "",
    ) -> dict[str, Any]:
        """
        轮询扫码状态（长轮询，约 35s 才返回）

        Args:
            qrcode_token: get_qrcode 返回的 qrcode token
            verify_code:  需要验证码时（need_verifycode 状态）回传的验证码

        Returns 原始响应字典，status 可能为：
          wait / scaned / confirmed / expired
          scaned_but_redirect（带 redirect_host，需切换轮询域名重试）
          need_verifycode / verify_code_blocked
          binded_redirect（已绑定本端，视为登录成功 no-op）
        confirmed / binded_redirect 时含 bot_token, ilink_bot_id, baseurl。
        """
        params = {"qrcode": qrcode_token}
        if verify_code:
            params["verify_code"] = verify_code
        resp = await private_request(
            client,
            "GET",
            self._url("/ilink/bot/get_qrcode_status"),
            params=params,
            headers=_qr_headers(),
            timeout=_TIMEOUT_QR_POLL,
        )
        _check_response(resp)
        data = resp.json()
        if not isinstance(data, dict):
            raise ValueError("微信扫码响应格式无效，请重新扫码")
        return data

    async def notify(self, client: httpx.AsyncClient, start: bool) -> bool:
        """
        账号生命周期通知（官方 v2.1.10）：start=True→notifystart，False→notifystop。

        请求失败时返回 False，不阻断收发。
        """
        path = "/ilink/bot/msg/notifystart" if start else "/ilink/bot/msg/notifystop"
        try:
            resp = await client.post(
                self._url(path),
                headers=_auth_headers(self.bot_token),
                follow_redirects=False,
                json={"base_info": _base_info()},
                timeout=_TIMEOUT_DEFAULT,
            )
            _check_response(resp)
            data = resp.json()
            return isinstance(data, dict) and _business_error(data) is None
        except (httpx.HTTPError, ILinkHTTPError, ValueError) as e:
            logger.debug("微信生命周期通知失败 start=%s error=%s", start, type(e).__name__)
            return False
