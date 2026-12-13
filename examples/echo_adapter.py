"""
Echo 适配器示例

最简单的调试适配器：将用户消息原样回显。
用于验证 WXBridge 接入是否正常工作。

用法：
    # 先确保 Redis 已运行，并完成微信扫码登录
    python examples/echo_adapter.py
"""

import asyncio
import logging
from getpass import getpass

from wxbridge import AIAdapter, WeixinBridge, WeixinMessage

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")


class EchoAdapter(AIAdapter):
    """将用户消息原样回显"""

    async def reply(self, message: WeixinMessage) -> str:
        return f"[Echo] {message.text}"


async def main() -> None:
    bridge = WeixinBridge(
        adapter=EchoAdapter(),
        redis_url="redis://localhost",
    )

    if not await bridge.auth.load_token():
        _, qr = await bridge.auth.start_login()
        print("请在本机打开以下二维码并扫码登录")
        print(qr)
        status = await bridge.auth.poll_login()
        while status == "need_verifycode":
            pin = await asyncio.to_thread(getpass, "请输入手机微信显示的 PIN ")
            status = await bridge.auth.poll_login(verify_code=pin)
        if status != "confirmed":
            print(f"登录未完成，状态为 {status}")
            return

    await bridge.start()
    try:
        await bridge.wait()
    finally:
        await bridge.stop()


if __name__ == "__main__":
    asyncio.run(main())
