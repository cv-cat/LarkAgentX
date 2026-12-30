# 用户态 OpenAPI（`send_as_user`）卡片与替身卡片模式指南

面向已开通飞书开放平台 `im:message.send_as_user`（及 `im:message`、`im:resource`）权限的账号，LarkAgentX 提供一套**严格默认关闭（fail-closed）、零新增生产依赖**的用户态 OpenAPI 自定义交互卡片与无头替身卡片体验，同时覆盖 CLI（`lark card` + `lark send` 透明升卡）、Web 控制台 API（`/api/accounts/{id}/user-open-api/*`）与前端设置面板。

## 1. 安全底线与默认关闭（fail-closed）

- **双开关独立、严格默认 `false`**：
  - 用户态 OpenAPI 总开关（`LARKX_USER_OPENAPI_ENABLED` / 控制台「用户态卡片」）默认关闭，即使环境中已有 UAT、`token_file` 或 `app_id + app_secret` 也不会自动开启；
  - 替身卡片开关（`LARKX_STAND_IN_CARD` / 控制台「回复方式」）默认关闭，开启 OpenAPI 总开关**不会**联动勾选替身卡片；
  - 实时进度卡原地刷新（`LARKX_STAND_IN_CARD_LIVE_PROGRESS`）默认关闭，减少刷屏。
- **任一开关关闭时 100% 零回归**：零 OpenAPI 网络调用、Agent Prompt 逐字节原版、群聊回复落点与环境变量完全遵循原配置；热关闭后立即断开回调长连接 WS，并让写接口返回 `400 USER_OPEN_API_DISABLED`。
- **凭据与多账号隔离**：
  - 凭据独立保存在每账号目录 `user_openapi.json`（权限 `0600`、原子写入、跨进程 `user_openapi.lock` 串行刷新），与 `account.json` 完全隔离；
  - 所有 `/api/accounts/{id}/user-open-api/*` 响应均带 `Cache-Control: no-store`，绝不回传明文密钥或令牌；
  - 全局环境变量 `LARKX_USER_OPENAPI_*` 仅注入 `default` 主账号，附加账号完全隔离。
- **SSRF 与 `token_file` 防护**：
  - 仅允许 `feishu`（`https://open.feishu.cn`）、`lark`（`https://open.larksuite.com`）、官方开放平台主机或 `LARKX_USER_OPENAPI_ALLOWED_DOMAINS` 显式白名单的干净 HTTPS 源（路径为 `/`、拒绝 IP 与私网/回环）；切换域自动清空旧域已存凭据；
  - `token_file` 仅支持服务端环境变量 `LARKX_USER_OPENAPI_TOKEN_FILE`，HTTP API 传 `token_file`/`tokenFile` 硬拒 `400 USER_OPEN_API_TOKEN_FILE_ENV_ONLY`，CLI `lark card config` 不提供 `--token-file`。
- **群聊 / 话题群 100% 话题收敛与加密群保护**：
  - 加密群（`Chat.isCrypto == True`）绝不经 OpenAPI 发明文卡片；
  - 群聊与话题群在替身卡片就绪时，通过 `cmd=5922`（`chat_id -> oc_...`）与 `GET /open-apis/im/v1/messages`（UAT 主路径支持无机器人群；遇 `230027` 自动回退 TAT 并按 `(account, open_chat_id)` 独立缓存 `230002`；`±1000ms` 模糊窗强制核验去 `@mention` 文本）解析唯一 `om_...` 后强制 `reply_in_thread=True`；
  - 无论解析失败、带图/文件/`@mention`、确定性错误降级、`/stop`/`/clear` 还是名单外拒答，均 100% 收敛在原消息话题内，同时 `lark card send/reply/stream/probe` 与 `lark forward` 受 `USER_OPEN_API_STAND_IN_THREAD_REQUIRED` 硬闸门保护；
  - 不确定投递错误（超时/断网/5xx/`2200`/`230049`/`USER_OPEN_API_INVALID_RESPONSE`）严禁切换原生补发防双发；
  - 4 层跨进程回显账本（`uuid`/`cid` 绑定 + 19 位数字 ID 永久提升 + 非空内容 SHA-256 指纹 + 发送中屏障）杜绝自聊死循环。

## 2. 环境变量（支持零 UI 介入）

```bash
export LARKX_USER_OPENAPI_ENABLED=true
export LARKX_USER_OPENAPI_DOMAIN=feishu
export LARKX_USER_OPENAPI_TOKEN_FILE=/path/to/uat-token.json
# 可选（用于 OAuth 刷新、CardKit 流式、TAT 群消息回退与 card.action.trigger 长连接回调）：
export LARKX_USER_OPENAPI_APP_ID=cli_xxxxxxxxxxxxxxxx
export LARKX_USER_OPENAPI_APP_SECRET=xxxxxxxxxxxxxxxx
export LARKX_USER_OPENAPI_CALLBACK_LISTENER=true
# 如需在替身回复中启用无头 Schema 2.0 个人卡片（需单独显式开启）：
export LARKX_STAND_IN_CARD=true
export LARKX_STAND_IN_CARD_LIVE_PROGRESS=false
```

## 3. CLI 命令速查（`lark card` 17 项能力）

```bash
# 1. 状态与配置
lark card status
lark card config --enable --domain feishu --uat "u-..."

# 2. OAuth 授权与刷新
lark card oauth-url --redirect-uri https://example.com/cb
lark card oauth-exchange <code_here>
lark card refresh

# 3. 离线无副作用预校验（支持 Markdown 编译、30 KB 预算、200 元素与 Schema 2.0 Lint）
lark card validate --mode stand-in --markdown $'## 核心结论\n**状态正常：**全部通过。\n\n## 详细过程\n排查日志...\n\n## 下一步\n持续观察。'

# 4. 发送 / 回复 / 原地 PATCH / 撤回
lark card send --markdown $'## 发布摘要\n- 全部绿灯' --layout result
lark card send --to-type open_id --to ou_xxx --preset-json '{"kind":"table","columns":[{"name":"k","display_name":"项"}],"rows":[{"k":"通过"}]}'
lark card reply om_xxx --in-thread --preset-json '{"kind":"action","markdown":"话题内回复","buttons":[{"label":"文档","url":"https://open.feishu.cn"}]}'  # 亦支持 --reply-in-thread 别名
lark card patch om_xxx --preset-json '{"kind":"progress","status":"done","title":"已完成","summary":"刷新成功"}'
lark card recall om_xxx

# 5. 双轨流式卡片（CardKit + 失败自动撤回残卡降级 UAT PATCH）
lark card stream --title "实时输出" --chunk "第 1 段，带逗号\n" --chunk "第 2 段完成" --finalize
lark card stream-update <stream_id> "增量内容" --finalize

# 6. UAT 媒体上传
lark card upload-image ./sample.png
lark card upload-file ./report.pdf --file-type pdf

# 7. 回调查询与回写
lark card callbacks --limit 20
lark card callback-reply --message-id om_xxx --preset-json '{"kind":"progress","status":"done","title":"已处理"}'

# 8. 4 项飞书边界实测探针
lark card probe --probe self_card --cleanup
lark card probe --probe group_without_bot --chat-id oc_TEST_GROUP --cleanup
lark card probe --probe callback_route
lark card probe --probe cardkit_stream --cleanup
```

## 4. 远端有权限机器实测 Runbook

1. 执行 `lark card status` 确认 `enabled: true`、`ready: true` 且输出中无任何明文密钥/令牌。
2. 依次运行 4 项探针：`self_card`、`group_without_bot --chat-id oc_...`、`callback_route`（点击按钮后查 `lark card callbacks`）、`cardkit_stream`。
3. 开启 `LARKX_STAND_IN_CARD=true` 后在普通测试群主会话触发 Agent：
   - 验证输出为严格无头个人卡（无彩色标题头），100% 落在触发消息的话题内；
   - 验证长纯文本、Pipe 表格与 `## 详细过程` 折叠面板渲染正常且 `## 下一步` 外露；
   - 验证在「和自己的会话」发消息触发卡片回复后零死循环。
