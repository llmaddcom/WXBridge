# Changelog

## 0.7.0 — 回执判断、分段与下载

- 发送回执改为看消息 ID：有 `message_id` 就是 `accepted`，不再要求同时有 `ret=0`。此前正常送达的文字常被记成 `unknown`。只有 `ret=0` 而没有消息 ID 的仍是 `unknown`。
- 长文本优先在空行和换行处分段，找不到合适的断点才硬切。各段相连仍等于原文。
- `download_media` 新增 `max_bytes`，边下边核对，超出时停止并抛出 `MediaTooLargeError`。下载改为 30 秒没有新数据才超时，不限总时长。

## 0.6.0 — 微信本人绑定与异步接单

- 以腾讯微信插件 2.4.10 为协议基线，客户端标识使用 WXBridge 自身版本。兼容 3.0 预发布版的本人 PIN 验证，支持重定向、换码和扫码人校验。调试示例支持填写 PIN。
- 新增 `receiver` 和 `ReplyTarget`。宿主可以持久接单后再回信。默认要求扫码人身份，旧凭证缺少此字段时需重新绑定。
- 游标与待处理消息一起保存，按发送者有序处理并去重。旧适配器已开始执行时不自动重跑，可查询中断 ID。每个账号使用独立存储前缀，只运行一个轮询实例。
- 新增分段发送回执，保留布尔接口。兼容引用消息、原始语音字段以及 64 位消息 ID。处理 `ret` 和 `errcode` 两种失效响应。
- 统一构建版本与运行时版本。PyPI 上的 0.5.0 早于仓库中对协议 2.4.6 的升级，以下 0.5.0 说明记录的是仓库变更。

## 0.5.0 — 协议基线升级到 iLink SDK v2.4.6

对齐官方 `@tencent-weixin/openclaw-weixin` v2.4.6（原基线 v2.0.1）。为接入数字人项目做准备。

### 协议（可能影响线上收发）

- **请求头指纹**：所有业务请求补齐 `iLink-App-Id: bot` 与 `iLink-App-ClientVersion`（版本号编码 uint32，2.4.6=132102）。此前仅扫码轮询硬编码 `"1"`。（#1）
- **`sendmessage` 响应校验**：解析 `{ret, errmsg}`，`ret != 0` 视为发送失败并记录 errmsg（此前 `ret is None` 一律当成功）。（#2）
- **媒体 `full_url`**：入站解析读取 `media.full_url`，下载优先使用；上传优先 `upload_full_url`。判空条件改为 `encrypt_query_param OR full_url`。（#3）
- **`getconfig` / `sendtyping` 字段名修正**：改为官方的 `ilink_user_id`（此前用 `to_user_id`，typing 很可能未生效）。sendtyping 不再发 `context_token`。（#2）
- **新消息类型 11/12 + `run_id`**：入站显式忽略 TOOL_CALL_START/RESULT；出站每次回复生成一个 `run_id` 贯穿多条消息。（#4）
- **`base_info.bot_agent`**：补 `"OpenClaw"`。（#1）
- **扫码登录升级**：`get_bot_qrcode` 改 POST + `local_token_list`；`poll_qrcode_status` 处理 `scaned_but_redirect`（切换轮询域名）/`need_verifycode`/`verify_code_blocked`/`binded_redirect`；登录固定打 `ilinkai.weixin.qq.com`。（#4）
- **生命周期通知**：bridge 启停时调用 `msg/notifystart` / `notifystop`（失败不影响收发）。（#5）

### 行为 / 健壮性

- 文本分段上限 2000 → **4000**（官方 `textChunkLimit`）。
- `filekey` 由 UUID 改为 32 位 hex（对齐官方指纹）。
- **删除媒体上传后的"验证下载"调试残留**（双倍带宽 + info 级泄密）。（#7）
- 日志脱敏：CDN 响应头、上传 item（含 aes_key）降为 debug 且不打印敏感字段。（#7）

### 其他

- 新增 `.gitignore`，停止跟踪 `__pycache__` / `*.egg-info`。
- 文档 `docs/official-sdk-reference.md` 全量校订到 v2.4.6，修正 CDN 上传 PUT→POST、`upload_param` 字段名等旧版勘误，新增 §10 版本变更表。
