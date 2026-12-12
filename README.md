# codex-retry-relay

Codex（ChatGPT 登录）经常报 "Selected model is at capacity"。报错后它要按服务器的要求等 5–6 分钟才重试，重试几次还不行就直接放弃。

这个本地中转在被拒后 0.1 秒就重发，一直发到 OpenAI 接受为止，Codex 那边看不到报错。Windows 上的 **Codex 命令行、Codex 桌面端和 VS Code 插件**都能用。

## 安装

需要 Windows、Python 3.8 以上，并装好这几个包：`pip install requests zstandard pillow`。后两个用来处理对话里的图片。

```powershell
git clone https://github.com/LiChuan3/codex-retry-relay "$env:USERPROFILE\.codex-retry"
powershell -ExecutionPolicy Bypass -File "$env:USERPROFILE\.codex-retry\install.ps1"
```

安装脚本会做这几件事：

1. 启动中转和守护进程。中转崩溃或卡住，守护进程会把它重新拉起来。同时设置开机自启（`HKCU\...\Run\CodexRetryRelay`，不弹窗口）。
2. 在 `~/.codex/config.toml` 第一行加一行（加之前先备份）：
   ```toml
   openai_base_url = "http://127.0.0.1:18765/backend-api/codex"  # added by codex-retry-relay
   ```
   命令行、桌面端和 VS Code 插件都读这个文件，所以三个客户端都会走中转。
3. 安装 `codexr` 命令。它会先确认中转在运行，没运行就启动；实在起不来，就直接连 chatgpt.com 运行 Codex，不至于用不了。

装完以后：

- **桌面端**：彻底退出（托盘里也要退出），再重新打开。
- **VS Code**：运行 "Developer: Reload Window"。
- **命令行**：新开的 `codex` 和 `codexr` 会话自动生效。

装完可以打开状态页 http://127.0.0.1:18765/__relay/ 。在每个客户端里发一条消息，确认它们都出现在页面上。

可选参数：

- `-NoConfig`：不改 `config.toml`，只有 `codexr` 走中转。
- `-NoAutostart`：不开机自启。
- `-NoShims`：不装 `codexr` 命令。

**升级**：`git pull` 后再运行一次 `install.ps1`。正在跑的中转会先把手上的请求处理完再换成新版本，不会打断 Codex。

**卸载**：

```powershell
powershell -ExecutionPolicy Bypass -File "$env:USERPROFILE\.codex-retry\uninstall.ps1"
```

卸载会删掉 `config.toml` 里那一行（同样先备份）、开机自启项和 `codexr` 命令，然后等中转空闲时停掉它。

- 加 `-KeepRunning`：中转先不停，直到下次注销。还开着的 Codex 窗口可以继续用到你重启它们。
- 加 `-Purge`：同时删除日志。

卸载后要重启桌面端、重新加载 VS Code。

## 工作方式

除了图片（见下一节），中转把每个请求原样转发给 `https://chatgpt.com`。默认走系统代理，也可以在 `relay.json` 里指定。在模型开始输出之前，中转会先把服务器的回复缓存下来，判断属于哪一类：

| 情况 | 例子 | 怎么处理 |
|---|---|---|
| 满载拒绝 | `server_is_overloaded`、`queue_full`、`flex_unavailable`、`policy_capacity_unavailable`、"at capacity" | 每隔 `retry_delay_s` 重发，默认不限时 |
| 临时故障 | 网络断开、502/503/504、Cloudflare 52x、`server_error` | 每秒重发一次，最多 `transient_budget_s`（默认 120 秒），之后把错误交给 Codex |
| 其他 | 额度用完（`usage_limit_reached`）、上下文太长、请求无效 | 直接交给 Codex |

几个细节：

- **只看错误对象本身**：判断时只看错误对象里的 `code`、`type`、`message`，不扫整段回复。服务器会把对话内容原样带回来，如果对话里正好提到 "at capacity"，不会被误判成满载。
- **开始输出后不再重试**：已经转发给 Codex 的内容收不回来，这时再出错就原样交给 Codex。
- **按 Esc 会停**：Codex 断开（按了 Esc 或者退出），中转马上停止重发，不会在后台浪费额度。
- **WebSocket 一律回 426**：Codex 会在这个会话里改用 HTTPS。每个 HTTPS 请求都是完整的，可以安全重发。代价是每一步都要上传整段对话。
- **Codex 不会自己放弃**：Codex 等待回复头时没有超时，所以中转可以一直重发，Codex 只会觉得在等。

## 对话里的图片

受影响的账号上，对话里的图片越多，越容易被判满载：有 4 张以上时几乎每次都被拒。Codex 每一步都会把历史里的所有图片重新发一遍，所以看过几张图的对话会越来越卡，最后完全发不出去。中转这样处理：

- **旧图片不重复发**：一张新图照常发给模型。模型看过并回答之后，后面的请求里这张图换成一行文字说明，需要时模型可以重新打开文件。
- **同时打开多张新图**：先原样发；被拒 `merge_images_after` 次后，拼成一张带编号的图再发。如果服务器不接受拼图，就换回原来的多张图。
- **不改对话记录**：只改发出去的请求，`~/.codex` 里的对话文件不动，Codex 界面里照样能看到图片。

代价是模型不能一直盯着旧图。需要反复对比图片时，让它重新打开，或者把 `trim_old_images` 设成 `false`。

## 设置

`relay.json` 保存后立刻生效，不用重启：

```json
{
  "retry_delay_s": 0.1,
  "retry_budget_s": 999999999,
  "transient_budget_s": 120,
  "proxy": "",
  "trim_old_images": true,
  "merge_images_after": 3
}
```

- `retry_delay_s`：满载被拒后隔多少秒重发。
- `retry_budget_s`：同一个请求最多连续重发多少秒，超过后把错误交还给 Codex。设很大就是不限时。
- `transient_budget_s`：临时故障最多重试多少秒。
- `trim_old_images`：模型看过的图片是否不再重复发送。
- `merge_images_after`：同一步有多张新图时，被拒几次后拼成一张。设为 0 就是从不拼图。
- `proxy`：留空表示用系统代理（先看环境变量 `HTTPS_PROXY`，再看 Windows 代理设置）。也可以直接写，例如 `"http://127.0.0.1:7897"`。

## 查看状态

- **状态页** http://127.0.0.1:18765/__relay/ ，每 3 秒刷新。能看到各客户端的请求数、被拒次数、重发后成功的次数，以及最近的请求（来自哪个客户端、实际用的模型、试了几次、等了多久）。只统计对话请求（`/responses`）。Codex 每隔几分钟刷新一次模型列表（`/models`），这类请求照常转发，但不计入统计，也不显示。
- **JSON 接口** http://127.0.0.1:18765/__relay/status
- **日志** `relay.log`，超过 5 MB 自动轮换。
  - 每行带客户端标记：`codex_cli_rs` 是命令行，`codex_exec` 是 `codex exec`，桌面端和 VS Code 有各自的标记。
  - 一直出现 `capacity, retry` 说明还在重发；出现 `-> streaming` 说明请求已被接受，开始输出。
  - 只记时间、尝试次数、请求大小、等待时间、模型名和 token 数，不记请求内容、请求头和令牌。
- **控制**：`POST /__relay/restart` 或 `POST /__relay/stop`，需要带请求头 `X-Relay-Control: 1`。中转会等没有请求在跑时再退出；restart 之后守护进程马上拉起新进程。

## 局限

- **中转没运行，所有 Codex 都连不上**：因为 `config.toml` 指向了中转。守护进程和开机自启就是为了防这个；`codexr` 会自动启动中转。实在不行就运行 `uninstall.ps1`。
- **每一步都要上传整段对话**：改用 HTTPS 后没有增量上传。对话很长时每一步都慢，开新对话或 `/compact` 会明显变快。
- **用 WebSocket 的其他功能连不上**：比如实时语音，走中转时会收到 426。
- **只能解决被拒，不能变出算力**：重发只是替你反复排队。服务器那边每次被拒前也要花 10–15 秒，这段时间省不掉。

## 测试

```powershell
pip install requests zstandard pillow
python tests/run_tests.py
```

测试会启动一个假的上游、一个中转和一个守护进程。不联网，也不需要真实账号。覆盖以下情况：

- 各种满载拒绝和临时故障的重发
- 对话内容里出现关键词时不误判
- 额度用完直接交还
- 时限用完后交还
- 开始输出后不再重试
- 按 Esc 后停止重发
- 旧图片换成说明、新图片保留、多张新图拼成一张、拼图被拒后换回原图
- WebSocket 返回 426
- 状态页，以及只统计对话请求
- 设置热更新
- 守护进程：崩溃后拉起、平滑重启、停止、只允许一个实例

## 参考

借鉴了 [NewBeeM4n/codex-overload-fix](https://github.com/NewBeeM4n/codex-overload-fix) 的几个思路：识别更多满载错误码、改 `config.toml` 让桌面端也走中转、本地状态面板。
