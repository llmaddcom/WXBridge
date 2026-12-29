# WXBridge

通过腾讯 iLink Bot 给 Python 应用接入微信 ClawBot 私聊。库负责扫码绑定、长轮询、收件恢复、消息解析、定向回信和媒体传输。无需启动 OpenClaw。

| 应用场景 | 接入方式 | 何时确认收件 |
| --- | --- | --- |
| 聊天、回显 | 实现 `AIAdapter.reply(message)` | 适配器完成处理并尝试回信后 |
| 持久任务、排队对话 | 注入 `receiver(message)` | 宿主完成持久接单并正常返回后 |

## 安装

需要 Python 3.10 及以上。使用 Redis 和媒体收发时，从 PyPI 安装完整依赖。

```bash
python -m pip install -U "wxbridge[full]"
```

基础安装 `python -m pip install -U wxbridge` 提供 HTTP 客户端和内存存储。可选依赖 `redis` 提供持久存储，`media` 提供媒体加解密，`full` 包含两者。调试面板另用 `server`，开发用 `dev`。

从源码安装时，在仓库根目录运行 `python -m pip install -e ".[full]"`。

## 快速开始

下面的例子用内存存储，退出进程后需要重新扫码。将微信返回的链接或图片内容显示在自己的设备上，避免输出到服务日志。

```python
import asyncio
from getpass import getpass

from wxbridge import AIAdapter, DictStorage, WeixinBridge, WeixinMessage


class Echo(AIAdapter):
    async def reply(self, message: WeixinMessage) -> str:
        return message.text or ""


async def main() -> None:
    bridge = WeixinBridge(adapter=Echo(), storage=DictStorage(), require_owner=True)
    _, image = await bridge.auth.start_login()
    print(image)
    status = await bridge.auth.poll_login()
    while status == "need_verifycode":
        pin = await asyncio.to_thread(getpass, "请输入手机微信显示的 PIN ")
        status = await bridge.auth.poll_login(verify_code=pin)
    if status != "confirmed":
        raise RuntimeError("未完成绑定，请重新扫码")
    await bridge.start()
    try:
        await bridge.wait()
    finally:
        await bridge.stop()


asyncio.run(main())
```

### 本人扫码和账号隔离

- `start_login(verify_pin=True)` 可主动请求 PIN。微信也可能自行要求验证。两种验证码提示都返回 `need_verifycode`。PIN 用字符串传入，保留前导零，只随下一次轮询提交，不落库。过期或锁定后自动换码，单次轮询流程最多尝试三张码。界面可用 `get_pending_qrcode_img()` 更新二维码。
- `load_token()` 保留原三元组 `(bot_token, bot_id, base_url)`。另用 `get_owner_id()` 取得扫码人 ID。它是微信侧身份，宿主需要将已登录的产品用户与此次绑定关联。
- 已知扫码人时只处理该人的私聊。带群标识、Bot 自发、收件 Bot 不匹配的消息都会在下载附件前过滤。旧凭证可能缺少扫码人。此时 `receiver` 默认停止接单并要求重新绑定，`adapter` 为兼容旧版仍接受用户消息。涉及私密数据时应显式设 `require_owner=True`。
- 收件接口返回 HTTP 401 或业务码 `-14` 会使当前凭证失效并停止轮询。重新绑定同一 Bot 和扫码人后保留收件进度。主动退出请先 `await bridge.stop()`，再 `await bridge.auth.clear_token()`，会删除凭证和本地收件记录。
- 每个产品账号使用独立的存储前缀，每个前缀只启动一个轮询实例。切换账号前先停止旧实例。不要在多个进程中同时轮询同一绑定。

## 异步接单和回信

下面的 `jobs` 由宿主实现。将接单 ID、任务和回信地址放进同一笔事务，用唯一约束对接单 ID 去重。回调只等待这笔事务完成。后台工作结束后取出原回信地址即可发送。WXBridge 不依赖宿主的任务队列或模型。

```python
from wxbridge import RedisStorage, ReplyTarget, WeixinBridge, WeixinMessage


def make_bridge(redis_url, binding_id, jobs):
    async def receive(message: WeixinMessage) -> None:
        await jobs.accept_once(
            binding_id=binding_id,
            request_id=message.delivery_id,
            text=message.text,
            reply_target=message.reply_target,
        )

    return WeixinBridge(
        receiver=receive,
        storage=RedisStorage(redis_url, key_prefix=f"wx:{binding_id}:"),
    )


async def reply(bridge: WeixinBridge, target: ReplyTarget, text: str, job_id: str):
    return await bridge.send_text(target, text, client_id=job_id, run_id=job_id)
```

沿用快速开始的绑定和启动步骤。已有凭证可通过 `await bridge.auth.load_token()` 判断。若回调抛出异常，`wait()` 会向宿主传播该异常并停止本次轮询。修复原因后再次启动，未确认的消息会先于新消息交给回调。

`ReplyTarget` 只包含 Bot、对端、原会话的 `context_token` 和结构版本。宿主应加密保存，回信时再核对任务与产品用户的归属。桥接层会复核当前 Bot 和扫码人。微信可能拒收延迟回复，请为重要任务保留站内结果。

### 发送结果

新接口 `bridge.send_text` 和底层 `ILinkClient.send_text` 返回各段的 `SendReceipt`。文本每段至多 4000 个 UTF-16 代码单元，优先在空行和换行处断开，每段使用独立的 `client_id`。可传同一个 `run_id` 关联多段。

| 状态 | 含义 | 建议处理 |
| --- | --- | --- |
| `accepted` | 微信返回消息 ID。正常回执常常不带成功码 | 记录回执，用户是否已读仍未知 |
| `rejected` | 微信明确返回业务错误 | 停止后续分段，检查错误码 |
| `unknown` | 没有消息 ID，例如只有成功码。这种消息手机上多半收不到 | 留待核对，避免自动重发 |

HTTP 失败、超时或无效响应会抛出异常。前面已有分段返回时，`PartialSendError.receipts` 保留先前回执，`client_id` 指向出错的分段。服务端是否按客户端 ID 去重没有保证。兼容接口 `sendmessage` 和 `sendmessage_items` 仍返回布尔值，只在收到明确拒绝的业务响应时返回 `False`。

## 可靠收件

1. 按绑定身份过滤消息。将本批待处理内容和下一游标一起写入 `weixin:inbox`，写入成功后才分发。只有旧游标的安装会从原位置继续。
2. 同一发送者按顺序处理。跨发送者并发上限由 `max_concurrent_tasks` 控制，默认 10。整批确认后刷新旧版 `weixin:cursor`。
3. `receiver` 在确认前中断会重放。重复回调使用相同 `delivery_id`。优先按上游消息 ID、其次按客户端 ID 去重。两者都缺失时，仅保证本地恢复用同一 ID。
4. 即时答复模式的适配器可能有外部副作用。已进入执行时中断的消息不会自动重跑，重启后可用 `await bridge.interrupted_ids()` 查看待核对的 ID。已完成和中断各保留最近 1024 个 ID，清除相应消息原文。

`DictStorage` 仅适合单进程调试。Redis 的实际恢复能力取决于实例的持久化、备份和淘汰策略。自定义存储需满足 [Storage 协议](wxbridge/storage.py)，对单个键的写入必须原子完成。收件记录在处理期间包含正文和媒体凭据。请限制访问，保护存储和备份。

## 即时回复和媒体

`AIAdapter.reply` 可返回纯文本或 `Reply`。空字符串表示无需回信。会话空闲超过 `session_ttl`（默认 3600 秒）后，再次接收时触发可选的 `on_new_session`。宿主自行管理对话历史。

```python
from wxbridge import MediaReplyItem, Reply, TextReplyItem

def report(pdf: bytes) -> Reply:
    return Reply(items=[
        TextReplyItem("报告已生成"),
        MediaReplyItem(pdf, media_type="file", filename="report.pdf"),
    ])
```

| 消息 | 接收 | 即时发送 |
| --- | --- | --- |
| 文本 | `message.text` | `str` 或 `Reply.text(...)` |
| 图片 | `item.type == 2` | `Reply.image(data)` |
| 语音 | `item.type == 3`，优先读转写，否则可取原始音频和 `encode_type` | 无语音转码器 |
| 文件 | `item.type == 4`，含文件名和大小 | `Reply.file(data, filename)` |
| 视频 | `item.type == 5` | `Reply.video(data, filename)` |

设 `auto_download_media=True` 可在回调前下载解密，结果位于 `item.media_bytes`。下载失败或未开启下载时该字段为空。自行下载时用 `ILinkClient.download_media`，`max_bytes` 限定原文件大小，超出抛出 `MediaTooLargeError`。下载不限总时长，30 秒没有新数据时超时。引用数据位于 `item.ref_msg`，包含上游给出的 `svr_id`、标题、文本和局部引用位置。只有 ID 时由宿主在当前用户的会话内查找原文。

## 本地调试

```bash
python -m pip install -e ".[server,redis]"
python examples/web_server.py
```

打开 `http://127.0.0.1:8000`。默认使用内存存储，设置 `REDIS_URL` 可复用绑定。此面板没有产品鉴权，含私聊正文和绑定入口，只供本机使用。

- 登录调用 `POST /api/login/start`，通过 `GET /api/login/status` 查看状态和换码结果。需要验证时向 `POST /api/login/pin` 提交表单字段 `pin`。退出调用 `POST /api/logout`。
- `GET /api/bridge/status` 查看状态。`POST /api/bridge/start`、`/api/bridge/stop`、`/api/bridge/echo` 控制运行和回显。
- `GET /api/messages`、`/api/messages/stream`、`/api/users` 查看消息、事件流和联系人。发送使用 `POST /api/send/text` 和 `POST /api/send/media`。

还可参考[回显示例](examples/echo_adapter.py)、[媒体示例](examples/media_adapter.py)、[OpenAI 适配器](examples/openai_adapter.py)和 [Claude 适配器](examples/claude_adapter.py)。

## 开发与协议

```bash
python -m pip install -e ".[dev]"
python -m pytest -q
ruff check wxbridge
mypy wxbridge
```

参考[腾讯公布的 HTTP 协议](https://github.com/Tencent/openclaw-weixin/blob/main/docs/protocol_zh_CN.md)、[腾讯插件变更记录](https://github.com/Tencent/openclaw-weixin/blob/main/CHANGELOG.zh_CN.md)和[本库的对照说明](docs/official-sdk-reference.md)。基础请求按插件 2.4.10 对齐，并适配 3.0 预发布版的本人扫码 PIN 流程。当前版本不包含他人代绑实名流程。

## 许可证

MIT License
