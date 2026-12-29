"""
测试 ilink_client.py：使用 mock httpx 响应测试 HTTP 层
"""

import json
from collections.abc import AsyncIterator

import httpx
import pytest

from wxbridge.ilink_client import ILinkClient


def _make_transport(responses: list[dict]) -> httpx.MockTransport:
    """创建按顺序返回响应的 mock transport"""
    index = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal index
        resp = responses[index % len(responses)]
        index += 1
        return httpx.Response(
            status_code=resp.get("status_code", 200),
            json=resp.get("json", {}),
        )

    return httpx.MockTransport(handler)


async def test_getupdates_happy_path() -> None:
    raw_response = {
        "errcode": None,
        "get_updates_buf": "cursor_v2",
        "msgs": [
            {
                "seq": 1,
                "message_id": "m1",
                "from_user_id": "user1",
                "to_user_id": "bot1",
                "create_time_ms": 1000,
                "session_id": "s1",
                "message_type": 1,
                "message_state": 0,
                "context_token": "ctx1",
                "item_list": [{"type": 1, "text_item": {"text": "hello"}}],
            }
        ],
    }

    transport = _make_transport([{"json": raw_response}])
    async with httpx.AsyncClient(transport=transport) as client:
        ilink = ILinkClient(bot_token="test_token")
        msgs, cursor, errcode = await ilink.getupdates(client, "cursor_v1")

    assert len(msgs) == 1
    assert msgs[0].text == "hello"
    assert cursor == "cursor_v2"
    assert errcode is None


async def test_getupdates_errcode_minus14() -> None:
    raw_response = {"errcode": -14, "get_updates_buf": "", "msgs": []}

    transport = _make_transport([{"json": raw_response}])
    async with httpx.AsyncClient(transport=transport) as client:
        ilink = ILinkClient(bot_token="expired_token")
        msgs, cursor, errcode = await ilink.getupdates(client, "")

    assert errcode == -14
    assert msgs == []


async def test_getupdates_empty_msgs() -> None:
    raw_response = {"get_updates_buf": "cursor_new", "msgs": []}

    transport = _make_transport([{"json": raw_response}])
    async with httpx.AsyncClient(transport=transport) as client:
        ilink = ILinkClient(bot_token="tok")
        msgs, cursor, errcode = await ilink.getupdates(client, "cursor_old")

    assert msgs == []
    assert cursor == "cursor_new"


async def test_getupdates_cursor_fallback() -> None:
    """当响应中无 get_updates_buf 时，保持原游标"""
    transport = _make_transport([{"json": {"msgs": []}}])
    async with httpx.AsyncClient(transport=transport) as client:
        ilink = ILinkClient(bot_token="tok")
        _, cursor, _ = await ilink.getupdates(client, "original_cursor")

    assert cursor == "original_cursor"


async def test_sendmessage_success_ret_zero() -> None:
    transport = _make_transport([{"json": {"ret": 0}}])
    async with httpx.AsyncClient(transport=transport) as client:
        ilink = ILinkClient(bot_token="tok")
        ok = await ilink.sendmessage(client, "user1", "ctx1", "hello")
    assert ok is True


async def test_sendmessage_success_ret_none() -> None:
    transport = _make_transport([{"json": {}}])
    async with httpx.AsyncClient(transport=transport) as client:
        ilink = ILinkClient(bot_token="tok")
        ok = await ilink.sendmessage(client, "user1", "ctx1", "hello")
    assert ok is True


async def test_sendmessage_failure_ret_nonzero() -> None:
    transport = _make_transport([{"json": {"ret": 1}}])
    async with httpx.AsyncClient(transport=transport) as client:
        ilink = ILinkClient(bot_token="tok")
        ok = await ilink.sendmessage(client, "user1", "ctx1", "hello")
    assert ok is False


async def test_get_qrcode() -> None:
    transport = _make_transport(
        [{"json": {"qrcode": "qr_token_123", "qrcode_img_content": "data:image/png;base64,..."}}]
    )
    async with httpx.AsyncClient(transport=transport) as client:
        ilink = ILinkClient(bot_token="")
        qr_token, img = await ilink.get_qrcode(client)

    assert qr_token == "qr_token_123"
    assert img.startswith("data:image")


async def test_poll_qrcode_status_confirmed() -> None:
    transport = _make_transport(
        [
            {
                "json": {
                    "status": "confirmed",
                    "bot_token": "new_token",
                    "ilink_bot_id": "bot_id_001",
                    "baseurl": "https://ilinkai.weixin.qq.com",
                }
            }
        ]
    )
    async with httpx.AsyncClient(transport=transport) as client:
        ilink = ILinkClient(bot_token="")
        data = await ilink.poll_qrcode_status(client, "qr_tok")

    assert data["status"] == "confirmed"
    assert data["bot_token"] == "new_token"


# ----------------------------------------------------------------
# v2.4.6 协议升级回归测试
# ----------------------------------------------------------------


def _capture_transport(
    captured: list[httpx.Request], json_body: dict | None = None
) -> httpx.MockTransport:
    """记录收到的请求，返回固定响应"""

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(request)
        return httpx.Response(status_code=200, json=json_body or {"ret": 0})

    return httpx.MockTransport(handler)


async def test_headers_carry_app_id_and_client_version() -> None:
    """所有业务请求都应带 iLink-App-Id / iLink-App-ClientVersion（v2.4.3）"""
    captured: list[httpx.Request] = []
    transport = _capture_transport(captured, {"errcode": None, "get_updates_buf": "c", "msgs": []})
    async with httpx.AsyncClient(transport=transport) as client:
        ilink = ILinkClient(bot_token="tok")
        await ilink.getupdates(client, "")
    req = captured[0]
    assert req.headers["iLink-App-Id"] == "bot"
    # 2.4.10 → (2<<16)|(4<<8)|10 = 132106
    assert req.headers["iLink-App-ClientVersion"] == "132106"


async def test_base_info_has_bot_agent_and_version() -> None:
    captured: list[httpx.Request] = []
    transport = _capture_transport(captured, {"errcode": None, "get_updates_buf": "c", "msgs": []})
    async with httpx.AsyncClient(transport=transport) as client:
        ilink = ILinkClient(bot_token="tok")
        await ilink.getupdates(client, "")
    body = json.loads(captured[0].content)
    assert body["base_info"]["channel_version"] == "2.4.10"
    assert body["base_info"]["bot_agent"] == "WXBridge/0.7.0"


async def test_sendtyping_uses_ilink_user_id() -> None:
    """sendtyping 字段名应为 ilink_user_id，不含 to_user_id/context_token（官方 SDK）"""
    captured: list[httpx.Request] = []
    transport = _capture_transport(captured, {"ret": 0})
    async with httpx.AsyncClient(transport=transport) as client:
        ilink = ILinkClient(bot_token="tok")
        await ilink.sendtyping(client, "user1", "ctx1", "ticket1", status=1)
    body = json.loads(captured[0].content)
    assert body["ilink_user_id"] == "user1"
    assert body["typing_ticket"] == "ticket1"
    assert "to_user_id" not in body
    assert "context_token" not in body


async def test_getconfig_uses_ilink_user_id() -> None:
    captured: list[httpx.Request] = []
    transport = _capture_transport(captured, {"typing_ticket": "t"})
    async with httpx.AsyncClient(transport=transport) as client:
        ilink = ILinkClient(bot_token="tok")
        await ilink.getconfig(client, "user1", "ctx1")
    body = json.loads(captured[0].content)
    assert body["ilink_user_id"] == "user1"
    assert "to_user_id" not in body


async def test_sendmessage_ret_nonzero_is_failure() -> None:
    transport = _make_transport([{"json": {"ret": -1, "errmsg": "boom"}}])
    async with httpx.AsyncClient(transport=transport) as client:
        ilink = ILinkClient(bot_token="tok")
        ok = await ilink.sendmessage(client, "u", "ctx", "hi")
    assert ok is False


async def test_download_media_prefers_full_url() -> None:
    """提供 full_url 时应直接用它下载，不走 CDN 拼接（v2.3.x+）"""
    pytest.importorskip("cryptography")
    from wxbridge.media import aes_encrypt, aes_key_to_b64, generate_aes_key

    key = generate_aes_key()
    ciphertext = aes_encrypt(b"hello-media", key)
    captured: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(request)
        return httpx.Response(status_code=200, content=ciphertext)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        ilink = ILinkClient(bot_token="tok")
        data = await ilink.download_media(
            client,
            "ignored",
            aes_key_to_b64(key),
            full_url="https://direct.example.com/dl?x=1",
        )
    assert data == b"hello-media"
    assert str(captured[0].url) == "https://direct.example.com/dl?x=1"


@pytest.mark.parametrize("size", [31, 32, 33, 4096])
async def test_download_stops_once_the_file_is_over_the_limit(size: int) -> None:
    """超过上限就停止读取，不先把整份文件收进内存；刚好等于上限的照常返回。"""
    pytest.importorskip("cryptography")
    from wxbridge import MediaTooLargeError
    from wxbridge.media import aes_encrypt, aes_key_to_b64, generate_aes_key

    key = generate_aes_key()
    data = bytes(size)
    encrypted = aes_encrypt(data, key)
    read = 0

    async def body() -> AsyncIterator[bytes]:
        nonlocal read
        for start in range(0, len(encrypted), 16):
            read += 16
            yield encrypted[start : start + 16]

    transport = httpx.MockTransport(lambda request: httpx.Response(200, content=body()))
    async with httpx.AsyncClient(transport=transport) as client:
        call = ILinkClient("tok").download_media(client, "p", aes_key_to_b64(key), max_bytes=32)
        if size <= 32:
            assert await call == data
            return
        with pytest.raises(MediaTooLargeError) as error:
            await call
    assert error.value.max_bytes == 32
    assert read <= 64


async def test_get_qrcode_is_post_with_local_tokens() -> None:
    captured: list[httpx.Request] = []
    transport = _capture_transport(captured, {"qrcode": "q", "qrcode_img_content": "img"})
    async with httpx.AsyncClient(transport=transport) as client:
        ilink = ILinkClient(bot_token="")
        await ilink.get_qrcode(client, local_token_list=["a", "b"])
    assert captured[0].method == "POST"
    body = json.loads(captured[0].content)
    assert body["local_token_list"] == ["a", "b"]
