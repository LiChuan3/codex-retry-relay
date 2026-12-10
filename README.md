# codex-retry-relay

Codex 命令行（ChatGPT 登录）碰到 "Selected model is at capacity" 时，服务器会让客户端等 5–6 分钟再重试。这个本地中转会在被拒后马上自动重发，直到 OpenAI 接受请求为止，Codex 那边看不到报错。

## 工作方式

- `codexr` 启动 Codex 时加上 `-c openai_base_url=http://127.0.0.1:18765/backend-api/codex`，请求先发到本机中转，再由中转转发给 `https://chatgpt.com`（会走系统代理 `HTTPS_PROXY`）。
- 中转会先缓存服务器的回复，直到模型真正开始输出或者回复结束：
  - 如果是满载拒绝（`server_is_overloaded`、`policy_capacity_unavailable`），就丢掉这次回复，等 `retry_delay_s` 秒后原样重发。
  - 其他回复（包括额度用完、上下文太长之类的错误）原样交给 Codex。
- Codex 等待回复头时没有超时，所以中转可以一直重发，Codex 只会觉得在等。
- 按 Esc 中断后，中转发现 Codex 断开就会停止重发。
- WebSocket 握手一律回 426，Codex 会在这个会话里改用 HTTPS。每个 HTTPS 请求都是完整的，可以安全重发。代价是每一步都要上传整段对话。

## 需要

- Windows，PowerShell 5.1 以上
- Python 3，装好 `requests`（`pip install requests`）
- Codex 命令行（`npm install -g @openai/codex`），在 0.175.0 上测试过

## 安装

```powershell
git clone https://github.com/LiChuan3/codex-retry-relay "$env:USERPROFILE\.codex-retry"
Copy-Item "$env:USERPROFILE\.codex-retry\shims\codexr.*" "$env:APPDATA\npm\"
```

`shims` 里的两个文件只是让 `codexr` 能在任意目录下运行。也可以把它们放到 PATH 里的其他文件夹。

`codexr.ps1` 依次在这几处找 Python：`%USERPROFILE%\miniconda3\pythonw.exe`、PATH 里的 `pythonw`、PATH 里的 `python`。

## 使用

参数和 `codex` 一样：

```powershell
codexr --dangerously-bypass-approvals-and-sandbox
```

第一次运行时中转会在后台自动启动，只监听 `127.0.0.1:18765`，之后一直常驻，下次直接复用。只有用 `codexr` 启动的 Codex 才走中转，原来的 `codex`、桌面端和 `config.toml` 都不受影响。

## 设置

`relay.json`，保存后立刻生效，不用重启中转：

```json
{
  "retry_delay_s": 0.5,
  "retry_budget_s": 999999999
}
```

- `retry_delay_s`：被拒后隔多少秒重发。
- `retry_budget_s`：同一个请求最多连续重发多少秒，超过后把错误交还给 Codex，由它自己重试。设很大就是不限时。

这些环境变量可以覆盖默认值，主要用于测试：

| 变量 | 作用 |
|---|---|
| `CODEX_RELAY_UPSTREAM` | 上游地址 |
| `CODEX_RELAY_PORT` | 中转端口 |
| `CODEX_RELAY_DELAY` | 默认重发间隔 |
| `CODEX_RELAY_BUDGET` | 默认重发时限 |
| `CODEX_RELAY_SETTINGS` | 设置文件路径 |
| `CODEX_RELAY_LOG` | 日志文件路径 |

## 查看状态

- 日志：`relay.log`。只记时间、尝试次数、请求大小、等待时间和 token 数，不记请求内容、请求头和令牌。
  - 一直出现 `capacity, retry` 说明还在重发。
  - 出现 `-> streaming` 说明请求已被接受，开始输出。
- 状态接口：`http://127.0.0.1:18765/__relay/status`，返回正在处理的请求数和当前设置。要更新中转时，等 `active` 为 0 再结束旧进程，就不会打断正在跑的 Codex。

## 测试

```powershell
python tests/run_tests.py
```

测试会启动一个假的上游和一个中转，覆盖以下情况：

- 满载后重发成功
- 回复里没有 content-type 的 SSE 满载
- 超过时限后把错误交还给 Codex
- WebSocket 返回 426

测试不联网，也不需要真实账号。

## 卸载

1. 结束 `relay.py` 进程。
2. 删除 `%USERPROFILE%\.codex-retry` 文件夹。
3. 删除 `%APPDATA%\npm\codexr.ps1` 和 `codexr.cmd`。
