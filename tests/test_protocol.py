"""用模拟协议响应验证绑定、凭据隔离及发送回执。"""

import json
import logging
from unittest.mock import patch

import httpx
import pytest

from wxbridge import DictStorage, WeixinAuth, parse_messages_from_raw
from wxbridge.ilink_client import ILinkClient, ILinkHTTPError
from wxbridge.storage import WEIXIN_CURSOR

CONFIRMED = dict(status="confirmed", ilink_bot_id="bot", bot_token="test", ilink_user_id="owner")


@pytest.mark.parametrize("status", ["need_verifycode", "confirmed_but_need_verifycode"])
async def test_pin_resume(status, dict_storage):
    auth = WeixinAuth(dict_storage)
    with (
        patch.object(ILinkClient, "get_qrcode", return_value=("q", "image")) as qr,
        patch.object(
            ILinkClient,
            "poll_qrcode_status",
            side_effect=[
                {"status": "scaned_but_redirect", "redirect_host": "region.weixin.qq.com"},
                {"status": status},
                {"status": "scaned"},
                CONFIRMED,
            ],
            autospec=True,
        ) as poll,
        patch("wxbridge.auth.asyncio.sleep"),
    ):
        await auth.start_login(verify_pin=True)
        assert qr.call_args.kwargs["verify_pin"]
        assert await auth.poll_login() == "need_verifycode"
        with pytest.raises(ValueError):
            await auth.poll_login(verify_code="   ")
        assert await auth.poll_login(verify_code="0123") == "confirmed"
        assert poll.call_args_list[2].args[0].base_url == "https://region.weixin.qq.com"
        assert poll.call_args_list[2].kwargs["verify_code"] == "0123"
        assert not poll.call_args_list[3].kwargs.get("verify_code")
    assert await auth.get_owner_id() == "owner"
    assert await auth.get_pending_qrcode_img() is None
    assert await auth.load_token() == ("test", "bot", "https://ilinkai.weixin.qq.com")
    assert "0123" not in repr(dict_storage._store)
    await auth.clear_token()
    assert await auth.get_owner_id() is None


@pytest.mark.parametrize(
    "bad",
    [
        {"status": "binded_redirect"},
        {"status": "confirmed", "ilink_bot_id": "bot"},
        {"status": "confirmed", "bot_token": "dummy"},
        {**CONFIRMED, "baseurl": "https://invalid.example"},
        {"status": "scaned_but_redirect", "redirect_host": "evil.example"},
    ],
)
async def test_no_false_login(bad, dict_storage):
    auth = WeixinAuth(dict_storage)
    with (
        patch.object(ILinkClient, "get_qrcode", return_value=("q", "qr")),
        patch.object(ILinkClient, "poll_qrcode_status", side_effect=[bad]),
    ):
        await auth.start_login()
        assert await auth.poll_login() == "error"
        assert await auth.load_token() is None
        assert await auth.get_login_status() == "failed"


async def test_rebinding_clears_previous_owner_and_cursor():
    store = DictStorage()
    auth = WeixinAuth(store)
    await auth.save_token("t1", "b1", "", owner_id="a")
    await store.set(WEIXIN_CURSOR, "cursor")
    await auth.save_token("t2", "b2", "")
    assert await auth.get_owner_id() is None
    assert await store.get(WEIXIN_CURSOR) is None


async def test_logout_while_waiting(dict_storage):
    auth = WeixinAuth(dict_storage)

    async def old_confirmation(*args, **kwargs):
        await auth.clear_token()
        return CONFIRMED

    with (
        patch.object(ILinkClient, "get_qrcode", return_value=("q", "qr")),
        patch.object(ILinkClient, "poll_qrcode_status", side_effect=old_confirmation),
    ):
        await auth.start_login()
        assert await auth.poll_login() != "confirmed"
        assert await auth.load_token() is None
        assert await auth.get_login_status() == "none"


async def test_qr_contract_and_redaction(caplog):
    requests = []

    def serve(request):
        requests.append(request)
        if request.method == "POST":
            return httpx.Response(200, json={"qrcode": "secret_qr"})
        return httpx.Response(400)

    api = ILinkClient("")
    with caplog.at_level(logging.INFO), pytest.raises(ILinkHTTPError) as caught:
        async with httpx.AsyncClient(transport=httpx.MockTransport(serve)) as client:
            await api.get_qrcode(client, verify_pin=True)
            await api.poll_qrcode_status(client, "secret_qr", "01927")
    create, poll = requests
    assert create.url.params["bot_type"] == "3"
    assert json.loads(create.content) == {
        "local_token_list": [],
        "bot_spam_business_data": "eyJ2ZXJpZnlfcGluIjoxfQ==",
    }
    assert "Authorization" not in create.headers and "AuthorizationType" in create.headers
    assert "X-WECHAT-UIN" not in poll.headers
    assert poll.url.params["verify_code"] == "01927"
    for secret in ("secret_qr", "01927"):
        assert secret not in caplog.text + str(caught.value)


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        ({"ret": -14}, -14),
        ({"ret": -14, "errcode": 1}, -14),
        ({"ret": 5}, 5),
        ({"ret": 0, "errcode": 3}, 3),
    ],
)
async def test_failed_poll_keeps_cursor(error, expected):
    data = {**error, "msgs": [{}], "get_updates_buf": "new"}
    transport = httpx.MockTransport(lambda req: httpx.Response(200, json=data))
    async with httpx.AsyncClient(transport=transport) as client:
        assert await ILinkClient("t").getupdates(client, "old") == ([], "old", expected)


async def test_structured_receipts_and_chunk_ids():
    bodies = []
    replies = iter([{"ret": 0, "message_id": 2**64 - 1}, {"ret": 0}, {"ret": -2}])

    def serve(request):
        bodies.append(json.loads(request.content)["msg"])
        return httpx.Response(200, json=next(replies))

    async with httpx.AsyncClient(transport=httpx.MockTransport(serve)) as client:
        receipts = await ILinkClient("t").send_text(
            client, "owner", "ctx", "🌞" * 6001, client_id="fixed", run_id="run"
        )
    assert len(receipts) == 3
    assert [r.status for r in receipts] == ["accepted", "unknown", "rejected"]
    assert receipts[0].message_id == str(2**64 - 1)
    assert receipts[2].ret == -2
    assert len({b["client_id"] for b in bodies}) == 3
    assert all(b["run_id"] == "run" and b["context_token"] == "ctx" for b in bodies)
    assert all(len(b["item_list"][0]["text_item"]["text"]) <= 2000 for b in bodies)


@pytest.mark.parametrize(
    ("body", "ret", "status"),
    [
        ({"message_id": 7}, None, "accepted"),
        ({"ret": 0, "message_id": 7}, 0, "accepted"),
        ({"ret": 0}, 0, "unknown"),
        ({}, None, "unknown"),
        ({"ret": -2, "message_id": 7}, -2, "rejected"),
    ],
)
async def test_message_id_decides_whether_a_send_was_accepted(body, ret, status):
    transport = httpx.MockTransport(lambda req: httpx.Response(200, json=body))
    async with httpx.AsyncClient(transport=transport) as client:
        (receipt,) = await ILinkClient("t").send_text(client, "owner", "ctx", "hi")
    assert (receipt.ret, receipt.status) == (ret, status)


def test_long_text_breaks_at_paragraphs_and_loses_nothing():
    from wxbridge.ilink_client import _chunks

    text = "\n\n".join(["字" * 900 + "\n" + "句" * 100] * 9)
    parts = _chunks(text)
    assert "".join(parts) == text and all(len(p) <= 4000 for p in parts)
    assert all(p.endswith("\n\n") for p in parts[:-1])
    lines = _chunks("\n".join(["行" * 500] * 12))
    assert all(p.endswith("\n") and len(p) <= 4000 for p in lines[:-1])
    # 断点太靠前时宁可硬切，不发一条很短的。
    assert [len(p) for p in _chunks("头\n\n" + "字" * 5000)] == [4000, 1003]
    assert _chunks("") == [""]


def test_quote_voice_and_ids():
    (msg,) = parse_messages_from_raw(
        [
            {
                "message_id": 2**64 - 1,
                "group_id": "g",
                "client_id": "cli",
                "item_list": [
                    {
                        "type": 1,
                        "text_item": {"text": "new"},
                        "ref_msg": {
                            "svr_id": 2**63,
                            "title": "title",
                            "message_item": {"type": 1, "text_item": {"text": "previous"}},
                        },
                    },
                    {
                        "type": 3,
                        "voice_item": {
                            "encode_type": 7,
                            "media": {"aes_key": "key", "full_url": "url"},
                        },
                    },
                    {"type": 4, "file_item": {"len": "124"}},
                ],
            }
        ]
    )
    assert msg.text == "new"
    assert msg.message_id == str(2**64 - 1)
    assert (msg.group_id, msg.client_id) == ("g", "cli")
    assert msg.items[0].ref_msg.svr_id == str(2**63)
    assert msg.items[0].ref_msg.text == "previous"
    assert msg.items[1].aes_key == "key" and msg.items[1].encode_type == 7
    assert msg.items[2].filesize == 124


async def test_partial_send_does_not_repeat_completed_chunks():
    from wxbridge import PartialSendError

    calls = []

    def serve(request):
        calls.append(json.loads(request.content)["msg"]["client_id"])
        if len(calls) == 2:
            raise httpx.ReadTimeout("sample")
        return httpx.Response(200, json={"ret": 0, "message_id": 99})

    async with httpx.AsyncClient(transport=httpx.MockTransport(serve)) as client:
        with pytest.raises(PartialSendError) as error:
            await ILinkClient("t").send_text(client, "owner", "ctx", "字" * 8003, client_id="id")
    assert calls == ["id", "id-1"]
    assert error.value.receipts[0].message_id == "99"
    assert error.value.client_id == "id-1"
    assert isinstance(error.value.__cause__, httpx.ReadTimeout)


async def test_login_refresh_keeps_pin_request_but_drops_previous_pin(dict_storage):
    auth = WeixinAuth(dict_storage)
    with (
        patch.object(ILinkClient, "get_qrcode", side_effect=[("q1", "img1"), ("q2", "img2")]) as qr,
        patch.object(
            ILinkClient,
            "poll_qrcode_status",
            side_effect=[
                {"status": "need_verifycode"},
                {"status": "verify_code_blocked"},
                CONFIRMED,
            ],
        ) as poll,
    ):
        await auth.start_login(verify_pin=True)
        assert await auth.poll_login() == "need_verifycode"
        assert await auth.poll_login(verify_code="0012") == "confirmed"
        assert qr.call_args_list[1].kwargs["verify_pin"]
        assert not poll.call_args_list[2].kwargs["verify_code"]
        assert poll.call_args_list[2].args[1] == "q2"


async def test_poll_server_timeout_is_bounded():
    timeouts = []

    def serve(request):
        timeouts.append(request.extensions["timeout"]["read"])
        return httpx.Response(200, json={"longpolling_timeout_ms": 9999999})

    async with httpx.AsyncClient(transport=httpx.MockTransport(serve)) as client:
        api = ILinkClient("t")
        await api.getupdates(client)
        await api.getupdates(client)
    assert timeouts == [40, 120]


@pytest.mark.parametrize("data", [[], {"ret": []}, {"qrcode": "qr", "qrcode_img_content": {}}])
async def test_malformed_qr_response(data):
    transport = httpx.MockTransport(lambda req: httpx.Response(200, json=data))
    async with httpx.AsyncClient(transport=transport) as client:
        with pytest.raises(ValueError):
            await ILinkClient("").get_qrcode(client)


@pytest.mark.parametrize("body", [{"get_updates_buf": [1]}, {"msgs": {}}, {"msgs": [1]}])
async def test_malformed_poll_never_advances_cursor(body):
    transport = httpx.MockTransport(lambda req: httpx.Response(200, json=body))
    async with httpx.AsyncClient(transport=transport) as client:
        with pytest.raises(ValueError):
            await ILinkClient("fake").getupdates(client, "previous")
