"""调试面板在本机通过请求体提交 PIN，关闭时取消登录和轮询任务。"""

import asyncio
from unittest.mock import patch

import httpx
import pytest

from wxbridge import ILinkClient


async def test_panel_pin_and_logout():
    pytest.importorskip("fastapi")
    pytest.importorskip("multipart")
    from examples.web_server import create_app

    app = create_app()

    async def wait_status(client, expected):
        for _ in range(50):
            if (await client.get("/api/login/status")).json()["status"] == expected:
                return
            await asyncio.sleep(0.01)
        pytest.fail("扫码流程未按期完成")

    async def block(*args):
        await asyncio.Event().wait()

    with (
        patch.object(ILinkClient, "get_qrcode", return_value=("qr", "img")),
        patch.object(
            ILinkClient,
            "poll_qrcode_status",
            side_effect=[
                {"status": "confirmed_but_need_verifycode"},
                {
                    "status": "confirmed",
                    "ilink_bot_id": "bot",
                    "ilink_user_id": "owner",
                    "bot_token": "fake",
                },
            ],
        ) as poll,
        patch.object(ILinkClient, "getupdates", side_effect=block),
    ):
        async with (
            app.router.lifespan_context(app),
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://test"
            ) as client,
        ):
            assert (await client.post("/api/login/start")).status_code == 200
            await wait_status(client, "need_verifycode")
            assert (await client.post("/api/login/pin", data={"pin": "bad"})).status_code == 422
            assert (await client.post("/api/login/pin", data={"pin": "0078"})).status_code == 200
            await wait_status(client, "confirmed")
            assert poll.call_args.kwargs["verify_code"] == "0078"
            assert (await client.post("/api/logout")).status_code == 200
            await wait_status(client, "none")
