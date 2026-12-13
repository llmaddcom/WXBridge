"""收件与发送的崩溃恢复、顺序和归属约束。"""

import asyncio
import json
import logging
from unittest.mock import AsyncMock, patch

import pytest

from wxbridge import WeixinBridge
from wxbridge.ilink_client import ILinkClient
from wxbridge.storage import WEIXIN_CURSOR, WEIXIN_INBOX

from .conftest import make_message


async def bind(bridge, owner="user_001"):
    await bridge.auth.save_token("test", "bot_001", "", owner_id=owner)


async def run_batches(bridge, *batches):
    results = [(batch, f"cursor-{n}", None) for n, batch in enumerate(batches)]
    with patch.object(ILinkClient, "getupdates", side_effect=[*results, asyncio.CancelledError()]):
        bridge._running = True
        with pytest.raises(asyncio.CancelledError):
            await bridge._run()


async def test_receiver_crash_replays_unacked_before_next_poll(dict_storage):
    seen = []

    async def receive(message):
        seen.append((message.message_id, message.delivery_id))
        if len(seen) == 2:
            raise asyncio.CancelledError()

    bridge = WeixinBridge(storage=dict_storage, receiver=receive)
    await bind(bridge)
    first, second = [make_message(message_id=i, text="private") for i in ("a", "b")]
    await run_batches(bridge, [first, second])
    assert await dict_storage.get(WEIXIN_CURSOR) is None
    snapshot = await dict_storage.get(WEIXIN_INBOX)
    assert "cursor-0" in snapshot and "private" in snapshot
    restarted = WeixinBridge(storage=dict_storage, receiver=receive)
    await run_batches(restarted, [first, second, second])
    assert [mid for mid, key in seen] == ["a", "b", "b"]
    assert seen[1][1] and seen[1][1] == seen[2][1]
    assert await dict_storage.get(WEIXIN_CURSOR) == "cursor-0"
    assert "private" not in await dict_storage.get(WEIXIN_INBOX)


async def test_storage_failure_prevents_submission(dict_storage, monkeypatch):
    receiver = AsyncMock()
    bridge = WeixinBridge(receiver=receiver, storage=dict_storage)
    await bind(bridge)
    monkeypatch.setattr(dict_storage, "set", AsyncMock(side_effect=OSError("disk full")))
    with pytest.raises(OSError):
        await run_batches(bridge, [make_message()])
    receiver.assert_not_awaited()
    assert await dict_storage.get(WEIXIN_CURSOR) is None


async def test_invalid_checkpoint_stops_before_poll(dict_storage):
    bridge = WeixinBridge(receiver=AsyncMock(), storage=dict_storage)
    await bind(bridge)
    await dict_storage.set(WEIXIN_INBOX, "broken")
    with patch.object(ILinkClient, "getupdates") as getupdates:
        bridge._running = True
        with pytest.raises(ValueError):
            await bridge._run()
        getupdates.assert_not_awaited()
    assert await dict_storage.get(WEIXIN_INBOX) == "broken"


async def test_identity_before_media_and_delivery(dict_storage):
    receiver = AsyncMock()
    bridge = WeixinBridge(storage=dict_storage, receiver=receiver, auto_download_media=True)
    await bind(bridge)
    messages = [
        make_message(from_user_id="other"),
        make_message(message_type=2),
        make_message().model_copy(update={"group_id": "group"}),
        make_message().model_copy(update={"to_user_id": "other_bot"}),
    ]
    with patch.object(bridge, "_download_media_items") as download:
        await run_batches(bridge, messages)
        download.assert_not_awaited()
    receiver.assert_not_awaited()
    assert await dict_storage.get(WEIXIN_CURSOR) == "cursor-0"


async def test_receiver_needs_owner(dict_storage):
    bridge = WeixinBridge(storage=dict_storage, receiver=AsyncMock())
    await bind(bridge, None)
    with pytest.raises(RuntimeError, match="扫码"):
        await run_batches(bridge, [make_message()])
    assert await dict_storage.get(WEIXIN_CURSOR) is None


async def test_reply_only_to_current_owner(dict_storage):
    receive = AsyncMock()
    bridge = WeixinBridge(storage=dict_storage, receiver=receive)
    await bind(bridge)
    await run_batches(bridge, [make_message()])
    target = receive.await_args.args[0].reply_target
    assert target.context_token not in repr(target)
    with patch.object(ILinkClient, "send_text", return_value=()) as send:
        await bridge.send_text(target, "ok", client_id="reply1")
        assert send.await_args.args[1:4] == ("user_001", "ctx_token_001", "ok")
        await bind(bridge, "other")
        with pytest.raises(PermissionError):
            await bridge.send_text(target, "not allowed")
        send.assert_awaited_once()


async def test_adapter_running_on_shutdown_not_executed_again(dict_storage, mock_adapter):
    mock_adapter.reply = AsyncMock(side_effect=asyncio.CancelledError)
    bridge = WeixinBridge(adapter=mock_adapter, storage=dict_storage)
    await bind(bridge)
    with patch.object(ILinkClient, "getconfig", return_value={}):
        await run_batches(bridge, [make_message()])
        restarted = WeixinBridge(adapter=mock_adapter, storage=dict_storage)
        await run_batches(restarted, [make_message()])
    mock_adapter.reply.assert_awaited_once()
    assert await restarted.interrupted_ids() == (mock_adapter.reply.await_args.args[0].delivery_id,)


async def test_managed_receiver_failure_and_restart(dict_storage, caplog):
    receive = AsyncMock(side_effect=RuntimeError("pretend-private"))
    bridge = WeixinBridge(storage=dict_storage, receiver=receive)
    await bind(bridge)
    with (
        caplog.at_level(logging.INFO),
        patch.object(
            ILinkClient, "getupdates", return_value=([make_message(text="sensitive")], "v1", None)
        ),
    ):
        await bridge.start()
        with pytest.raises(RuntimeError):
            await bridge.wait()
    assert not bridge.is_running
    assert "pretend-private" not in caplog.text and "sensitive" not in caplog.text
    receive.side_effect = None
    await run_batches(bridge, [])
    assert receive.await_count == 2
    assert (
        receive.await_args_list[0].args[0].delivery_id
        == receive.await_args_list[1].args[0].delivery_id
    )


async def test_stop_cancels_inflight_and_restart_reuses_id(dict_storage):
    entered = asyncio.Event()
    ids = []

    async def receive(msg):
        ids.append(msg.delivery_id)
        if len(ids) == 1:
            entered.set()
            await asyncio.Event().wait()

    bridge = WeixinBridge(storage=dict_storage, receiver=receive)
    await bind(bridge)
    with patch.object(ILinkClient, "getupdates", return_value=([make_message()], "v", None)):
        await bridge.start()
        await asyncio.wait_for(entered.wait(), timeout=2)
        await asyncio.wait_for(bridge.stop(), timeout=2)
    assert not bridge.is_running
    await run_batches(bridge, [])
    assert len(ids) == 2 and ids[0] == ids[1]


async def test_same_sender_order_and_duplicate_across_batches(dict_storage):
    calls = []

    async def receive(msg):
        calls.append((msg.from_user_id, msg.text))
        await asyncio.sleep(0)

    bridge = WeixinBridge(storage=dict_storage, receiver=receive, require_owner=False)
    await bind(bridge, None)
    a = make_message(message_id="1")
    b = make_message(message_id="2", text="second")
    c = make_message(message_id="1", from_user_id="user_002")
    await run_batches(bridge, [a, a, b, c], [a, c])
    assert [text for user, text in calls if user == "user_001"] == ["hello", "second"]
    assert len(calls) == 3


async def test_auto_media_only_uses_trusted_origins(dict_storage):
    from wxbridge import MessageItem

    receiver = AsyncMock()
    bridge = WeixinBridge(storage=dict_storage, receiver=receiver, auto_download_media=True)
    await bind(bridge)
    msg = make_message()
    msg.items.append(MessageItem(type=2, full_url="https://example.invalid/file", aes_key="key"))
    with patch.object(ILinkClient, "download_media") as download:
        await run_batches(bridge, [msg])
        download.assert_not_awaited()
    receiver.assert_awaited_once()


async def test_old_poll_cannot_expire_new_account(dict_storage):
    bridge = WeixinBridge(storage=dict_storage, receiver=AsyncMock())
    await bind(bridge)

    async def late_error(*args):
        if (await bridge.auth.load_token())[0] == "new":
            raise asyncio.CancelledError()
        await bridge.auth.save_token("new", "new_bot", "", owner_id="new_owner")
        return [], "", -14

    with patch.object(ILinkClient, "getupdates", side_effect=late_error) as poll:
        bridge._running = True
        with pytest.raises(asyncio.CancelledError):
            await bridge._run()
        assert poll.await_count == 2
        assert (await bridge.auth.load_token())[0] == "new"
        assert await bridge.auth.get_owner_id() == "new_owner"


async def test_restored_delivery_rechecks_sender_before_download(dict_storage):
    receiver = AsyncMock(side_effect=asyncio.CancelledError())
    bridge = WeixinBridge(storage=dict_storage, receiver=receiver, auto_download_media=True)
    await bind(bridge)
    await run_batches(bridge, [make_message()])
    snapshot = json.loads(await dict_storage.get(WEIXIN_INBOX))
    next(iter(snapshot["pending"].values()))["from_user_id"] = "unrelated"
    await dict_storage.set(WEIXIN_INBOX, json.dumps(snapshot))
    receiver.reset_mock()
    with patch.object(bridge, "_download_media_items") as download:
        with pytest.raises(ValueError):
            await run_batches(bridge, [])
    download.assert_not_awaited()
    receiver.assert_not_awaited()
