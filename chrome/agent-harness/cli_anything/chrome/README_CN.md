# cli-anything-chrome

[English](README.md) | **简体中文**

把一个真实的 Chrome（或 Chromium / Edge）变成 API：

- **命令行（CLI）**：支持 `--json` 输出，自带交互式 REPL；
- **HTTP API**：用 `cli-anything-chrome serve` 把同一套命令暴露为 HTTP 接口；
- **脚本运行器**：用 JSON / YAML 步骤列表做无人值守、可重复的自动化；
- **自动运行的用户脚本**：注册一次，之后每个匹配的页面加载都会自动注入
  JavaScript，类似 Tampermonkey。

它通过 Chrome DevTools Protocol（CDP）直接与浏览器通信。不需要浏览器扩展、
WebDriver、Node.js 或 MCP 服务器，只需要 Python 3.10+ 和一个 Chrome 系浏览器。

```
cli-anything-chrome ─┬─ 命令行 ──────┐
                     ├─ HTTP API ────┼─► 同一份动作注册表 ─► CDP (WebSocket) ─► Chrome
                     └─ 脚本运行器 ──┘
```

每项能力只定义一次，三种入口使用相同的名称和参数：

| 命令行 | 脚本步骤 | HTTP |
|--------|----------|------|
| `page open URL --wait-until load` | `{"action": "page.open", "url": "...", "wait_until": "load"}` | `POST /v1/page/open` `{"url": "...", "wait_until": "load"}` |

## 安装

### 前置条件

1. **Chrome、Chromium 或 Edge**（任意较新的版本）。
   - Debian/Ubuntu：`sudo apt install chromium`（或 `google-chrome-stable`）
   - macOS：`brew install --cask google-chrome`
   - Windows：`winget install Google.Chrome`
2. **Python 3.10+**

### 安装步骤

```bash
cd chrome/agent-harness
pip install -e .            # 想用 YAML 写脚本就改成 ".[yaml]"
cli-anything-chrome --version
```

浏览器会自动查找（`google-chrome`、`chromium`、`msedge` 以及常见安装位置）。
要显式指定：

```bash
export CLI_ANYTHING_CHROME_PATH=/usr/bin/chromium
```

## 快速上手

```bash
cli-anything-chrome browser start                 # 默认无头模式；加 --headed 显示窗口
cli-anything-chrome page open https://example.com
cli-anything-chrome dom text h1                   # -> Example Domain
cli-anything-chrome js eval "document.links.length"
cli-anything-chrome capture screenshot page.png --full-page
cli-anything-chrome browser stop
```

浏览器在两条命令之间保持运行，所以每条命令都是一个启动很快的独立进程。
把 `--json` 放在**子命令之前**可得到机器可读的输出：

```bash
$ cli-anything-chrome --json page open https://example.com
{
  "tab": "5E60A57FB7FCFC303B442B1EA4951269",
  "url": "https://example.com/",
  "title": "Example Domain",
  "ready_state": "complete",
  "status": 200,
  "duration_ms": 412
}
```

出错时退出码为 1；在 `--json` 模式下会输出
`{"error": "...", "type": "..."}`（见[错误类型](#错误类型)）。

不带子命令直接运行 `cli-anything-chrome` 会进入 REPL。

## 命令

| 命令组 | 命令 |
|--------|------|
| `browser` | `start` `stop` `status` `version` `connect` |
| `tab` | `list` `new` `select` `close` |
| `page` | `open` `reload` `back` `forward` `info` `text` `html` `wait` |
| `dom` | `query` `text` `html` `attr` `wait` `click` `hover` `type` `press` `select` `scroll` `upload` |
| `js` | `eval` `run` |
| `capture` | `screenshot` `pdf` |
| `cookie` | `list` `set` `delete` `clear` `export` `import` |
| `autorun` | `add` `list` `show` `enable` `disable` `remove` `clear` `watch` |
| `script` | `run` `validate` `actions` `example` |
| `serve` | 启动 HTTP API |

`cli-anything-chrome <命令组> <命令> --help` 列出每个选项；
`cli-anything-chrome script actions` 打印完整的动作注册表。

### 选择器

所有接受选择器的地方都支持以下写法：

| 写法 | 含义 |
|------|------|
| `#id`、`.class`、`form input[name=q]` | CSS |
| `xpath=//button[2]` | XPath |
| `text=Sign in` | 文本包含该内容的最内层元素，不区分大小写（`text="Sign in"` 表示精确匹配） |

交互类命令会先等待元素可见（默认 30 秒，可用 `--timeout` 调整），把它滚动到
视野内，然后发送真实的鼠标 / 键盘事件。

### 标签页

命令作用于*当前活动标签页*（`tab select` 切换；`tab new` 会把新标签页设为
活动）。任何页面命令都可以在不切换的情况下指定其他标签页：
`--tab <id | 唯一的 id 前缀 | 序号>`。

### 会话

一个会话就是一个有名字的浏览器，拥有自己的持久化配置目录（Cookie 和登录
状态在重启后仍然保留）：

```bash
cli-anything-chrome -s work browser start
cli-anything-chrome -s work page open https://intranet.example.com
cli-anything-chrome -s scratch browser start --temp-profile   # 停止时删除配置目录
```

要驱动你自己启动的 Chrome（例如平时已登录的那个窗口）：

```bash
google-chrome --remote-debugging-port=9222 --user-data-dir=/path/to/a/profile
cli-anything-chrome browser connect --port 9222
```

对这种"接管"的会话执行 `browser stop` 只会断开连接，绝不会关闭不是由本工具
启动的浏览器。

## 运行 JavaScript

```bash
# 表达式（Promise 会被自动 await）
cli-anything-chrome js eval "fetch('/api/me').then(r => r.json())"

# 文件：内容是一个 async 函数的函数体，参数名为 `args`
cat > collect.js <<'EOF'
const rows = [...document.querySelectorAll(args.selector)];
return rows.map(r => r.textContent.trim());
EOF
cli-anything-chrome --json js run collect.js --args '{"selector": "table tr"}'
```

## 自动化脚本

脚本是一个 JSON（或 YAML）步骤列表，每一步是一个动作加上它的参数。

```json
{
  "name": "search",
  "vars": { "base": "https://example.com", "word": "chrome" },
  "defaults": { "timeout": 20 },
  "steps": [
    { "action": "page.open", "url": "${base}/search" },
    { "action": "dom.type", "selector": "input[name=q]", "text": "${word}", "enter": true },
    { "action": "dom.wait", "selector": ".result" },
    { "action": "dom.text", "selector": ".result", "save_as": "first" },
    { "action": "assert", "value": "${first}", "contains": "${word}" },
    { "action": "capture.screenshot", "output": "${word}.png", "full_page": true }
  ]
}
```

```bash
cli-anything-chrome script example > flow.json      # 生成一份入门脚本
cli-anything-chrome script validate flow.json       # 只检查、不运行
cli-anything-chrome script run flow.json -v word=firefox
```

```
▶ search
  ✓  1. page.open (318 ms)
  ✓  2. dom.type (41 ms)
  ...
OK: 6/6 steps ok, 0 failed, 0 ignored, 0 skipped in 911 ms
```

只有运行成功时退出码才是 0；`--json` 会输出完整报告（每一步的状态、耗时、
保存的变量、页面的控制台输出以及出现过的对话框）。

### 步骤选项

| 键 | 含义 |
|----|------|
| `action` | `<命令组>.<命令>`，或内置步骤（`sleep`、`set`、`assert`、`log`） |
| `id` | 在输出和报告中显示的标签 |
| `save_as` | 把这一步的结果存入变量 |
| `if` | 仅当该值为真时才执行（空值、`0`、`false`、`no`、`off`、`null`、`none` 视为假） |
| `on_error` | `stop`（默认，立即停止）· `continue`（继续执行，但整次运行仍算失败）· `ignore`（失败不影响运行结果） |
| `retry`、`retry_delay` | 失败后再重试 N 次，以及每次重试之间的等待秒数 |

脚本顶层的 `defaults` 可为所有步骤统一设置 `timeout`、`on_error`、`retry` 和
`retry_delay`。

### 变量

- `${name}`：来自 `vars`、`--var NAME=VALUE`、`--vars-file`，或前面某一步的 `save_as`。
- `${name.field.0}`：访问已保存的对象和列表内部。
- `${env:NAME}`：环境变量（密码等敏感信息不要写进脚本文件）。
- `${script_dir}`：脚本文件所在目录。

如果一个值恰好只是一个引用，它会保留原类型（`"${count}"` 仍然是数字）。
`save_as` 在动作有明显的"主值"时只保存主值（`dom.text` → 文本，`js.eval` →
返回值），否则保存整个结果。

### 内置步骤

```json
{ "action": "sleep", "seconds": 1.5 }
{ "action": "set", "name": "page", "value": 2 }
{ "action": "log", "message": "found ${count} rows" }
{ "action": "assert", "expression": "document.querySelectorAll('.row').length > 0" }
{ "action": "assert", "value": "${title}", "matches": "^Order #\\d+$", "message": "wrong page" }
```

`assert` 要么检查一个在页面中求值的 JavaScript `expression`，要么检查一个
`value`，可搭配 `equals`、`not_equals`、`contains`、`matches`。

### 无人值守与定时运行

```bash
# 需要时自动启动浏览器，运行，结束后关闭，并保存报告
cli-anything-chrome script run job.json --auto-start --stop-after --report out/report.json

# 每 5 分钟运行一次，直到被中断；每次运行输出一行 JSON 报告
cli-anything-chrome --json script run monitor.json --auto-start --repeat 0 --every 300
```

配合 cron 或 systemd 时使用第一种写法，调度器可以通过退出码判断是否成功。

```cron
*/15 * * * * CLI_ANYTHING_CHROME_PATH=/usr/bin/chromium /usr/local/bin/cli-anything-chrome script run /opt/jobs/check.json --auto-start --stop-after --report /var/log/check.json
```

## 自动运行的用户脚本

JavaScript 只需注册一次，之后每个匹配的页面加载都会运行它——无论页面是由
命令打开的，还是通过点击链接、重定向或弹窗打开的。

```bash
cli-anything-chrome autorun add hide-overlays.js --match "https://*.example.com/*"
cli-anything-chrome autorun add --name tag --code "document.documentElement.dataset.bot = '1'"
cli-anything-chrome autorun list
cli-anything-chrome autorun disable tag
cli-anything-chrome autorun remove hide-overlays
```

| 选项 | 含义 |
|------|------|
| `--match GLOB` | URL 模式，`*` 匹配任意内容（可重复；默认匹配所有 URL） |
| `--exclude GLOB` | 要跳过的 URL（可重复） |
| `--run-at start\|end\|idle` | `start` = 在页面自身脚本之前 · `end` = DOM 就绪时（默认）· `idle` = `load` 事件之后 |
| `--all-frames` | 在 iframe 中也运行 |
| `--name`、`--replace`、`--disabled` | 命名、覆盖同名脚本、添加但暂不启用 |

值得了解的细节：

- 脚本按会话保存，浏览器重启后依然有效。
- 每个脚本在**每个文档中只运行一次**，添加时会检查语法错误。
- 修改（`add`、`disable`、`remove` 等）在命令返回时即已生效；它作用于下一次
  页面加载，不会影响已经打开的页面。
- 脚本以代码形式嵌入页面，而不是通过 `eval` 执行，因此在
  Content-Security-Policy 很严格的网站上也能运行。脚本抛出的异常会记录到
  页面控制台，不会影响页面本身。
- 一个小的后台进程（`autorun watch`）负责让脚本在每个标签页中保持注册。它按
  需启动，随浏览器退出；日志在
  `~/.cli-anything-chrome/logs/<会话名>.autorun.log`。

## HTTP API

```bash
export CLI_ANYTHING_CHROME_TOKEN="$(python3 -c 'import secrets; print(secrets.token_urlsafe(32))')"
cli-anything-chrome serve --auto-start            # http://127.0.0.1:8787
```

```bash
AUTH="Authorization: Bearer $CLI_ANYTHING_CHROME_TOKEN"

curl -s -H "$AUTH" -H 'Content-Type: application/json' \
     -d '{"url": "https://example.com"}' http://127.0.0.1:8787/v1/page/open

curl -s -H "$AUTH" 'http://127.0.0.1:8787/v1/dom/text?selector=h1'

curl -s -H "$AUTH" -H 'Content-Type: application/json' -H 'Accept: image/png' \
     -d '{"full_page": true}' http://127.0.0.1:8787/v1/capture/screenshot -o page.png
```

| 路由 | 用途 |
|------|------|
| `GET /health` | 存活检查（不需要 token） |
| `GET /v1/actions` | 所有动作及其参数——API 自带的文档 |
| `POST /v1/<命令组>/<命令>` | 执行一个动作；JSON 请求体即参数 |
| `GET /v1/<命令组>/<命令>?…` | 同上，仅限只读动作（`page/info`、`dom/text`、`tab/list` 等） |
| `POST /v1/script/run` | 运行请求体中的脚本：`{"steps": [...], "vars": {...}}` |
| `GET /v1/scripts` | 列出 `--scripts-dir` 中的脚本 |
| `POST /v1/scripts/<名称>/run` | 运行已存放的脚本：`{"vars": {...}}` |

响应格式为 `{"ok": true, "result": ...}` 或
`{"ok": false, "error": {"type": "...", "message": "..."}}`。脚本运行中有步骤
失败时，返回 `200`，其中 `"ok": false` 并附带运行报告。

`examples/api_client.py` 是一个只依赖标准库、可以直接拷贝使用的客户端。

### 错误类型

| `type` | HTTP | 含义 |
|--------|------|------|
| `invalid_request` | 400 | 参数错误、URL 协议被禁止、标签页不存在 |
| `invalid_script` | 400 | 脚本未通过校验 |
| `unauthorized` | 401 | 缺少 token 或 token 错误 |
| `forbidden` | 403 | 使用了会触及宿主机的参数（见下文） |
| `not_found` / `element_not_found` | 404 | 路由不存在 / 选择器没有匹配到元素 |
| `method_not_allowed` | 405 | 例如对会改变状态的动作使用 `GET` |
| `browser_not_running` | 409 | 先启动浏览器：`POST /v1/browser/start` 或 `serve --auto-start` |
| `javascript_error` | 422 | 页面中的 JavaScript 抛出了异常 |
| `navigation_error`、`browser_error` | 502 | URL 无法加载 / Chrome 断开了连接 |
| `dependency_error` | 503 | 找不到 Chrome 可执行文件 |
| `timeout` | 504 | 等待超时 |

命令行在 `--json` 模式下报告的 `type` 与此相同。

### API 的安全模型

这个 API 控制的是一个浏览器，也包括该浏览器已登录的一切。请像对待密码一样
对待 token。

- 默认只监听 `127.0.0.1`，除非用 `--host` 另行指定。
- 始终要求 Bearer token（也接受 `X-API-Key` 请求头）。如果没有配置，启动时
  会随机生成并打印。`--no-auth` 只允许在绑定回环地址时使用，此时请求的
  `Host` 头也必须是回环名称。
- 请求体必须是 `Content-Type: application/json`，并且服务器从不发送 CORS
  头，因此某个浏览器里打开的网页无法调用这个 API。
- 会触及宿主机文件系统或启动配置的参数（`output`、`file`、`profile`、
  `chrome_path`、额外的 Chrome 启动参数）会被拒绝并返回 `403`，除非服务器以
  `--allow-local-params` 启动。未开启时，截图和 PDF 以 base64 返回（或通过
  `Accept` 头直接返回原始字节）。
- `--scripts-dir` 中的脚本由运维人员放置，可以使用上述参数；通过请求体发送
  的脚本则不可以。
- 如果要把 API 暴露到本机之外，请放在负责 TLS 的反向代理后面；它本身只提供
  明文 HTTP。

## 环境变量

| 变量 | 用途 | 默认值 |
|------|------|--------|
| `CLI_ANYTHING_CHROME_PATH` | 浏览器可执行文件（也识别 `CHROME_PATH`、`CHROME_BIN`） | 自动查找 |
| `CLI_ANYTHING_CHROME_SESSION` | 默认会话名 | `default` |
| `CLI_ANYTHING_CHROME_HOME` | 状态目录（会话、配置目录、脚本、日志） | `~/.cli-anything-chrome` |
| `CLI_ANYTHING_CHROME_TOKEN` | `serve` 使用的 token | 每次启动随机生成 |
| `CLI_ANYTHING_CHROME_NO_SANDBOX` | 设为 `1` 时添加 `--no-sandbox`（以 root 运行时自动添加） | 未设置 |
| `CLI_ANYTHING_CHROME_ALLOWED_SCHEMES` | `page open` 接受的 URL 协议 | `http,https` |
| `CLI_ANYTHING_CHROME_BLOCK_PRIVATE` | 设为 `1` 时拒绝 localhost / 内网地址 | 未设置 |
| `CLI_ANYTHING_CHROME_DIALOG` | 对 alert/confirm/prompt 选择 `accept` 或 `dismiss` | `accept` |
| `CLI_ANYTHING_CHROME_NO_INJECTOR` | 设为 `1` 时不启动自动运行脚本的后台进程 | 未设置 |

## 常见问题

**"Chrome/Chromium was not found"**：安装浏览器，或设置
`CLI_ANYTHING_CHROME_PATH`。

**"Chrome exited during startup (exit code N)"**：在容器中或以 root 运行时，
Chrome 需要 `--no-sandbox`（root 会自动添加；其他情况请使用
`browser start --no-sandbox`）。错误信息中带有 Chrome 日志的末尾部分，完整
日志在 `~/.cli-anything-chrome/logs/<会话名>.log`。

**"Chrome exited right after launch (exit code 0) … already using this profile
directory"**：Chrome 规定一个配置目录同一时间只能有一个浏览器。对于会话
自己的配置目录，这种情况会自动处理：`browser start` 会重新接管已经在使用该
目录的浏览器（结果中带有 `"adopted": true`），接管不了的残留浏览器则会被
替换掉。只有在你用 `--profile` 指定了目录时才会看到这条信息——请关闭正在
使用该目录的浏览器（例如你日常使用的 Chrome），或者换一个目录。

**"Browser is not running for session …"**：运行 `browser start`，或使用
`script run --auto-start` / `serve --auto-start`。

**点击或输入超时**：选择器对应的元素一直没有变为可见。用
`dom query "<选择器>"` 检查；对于存在但被隐藏的元素，使用
`dom click --force`。

**自动运行脚本没有执行**：查看 `autorun list`（是否已启用？模式是否匹配包含
`https://` 在内的完整 URL？）；注意它从下一次页面加载才开始生效；再查看
`logs/<会话名>.autorun.log`。

## 限制

- 每个标签页同一时间只执行一条命令：HTTP 服务器会把请求串行处理。
- `dom` 命令只能看到顶层文档，不支持按 frame 定位。要访问同源 iframe，可以
  用 `js eval`（`document.querySelector('iframe').contentDocument…`），或者
  用带 `--all-frames` 的自动运行脚本覆盖 iframe。
- 页面触发的文件下载按 Chrome 的默认行为处理。
- 在 Linux + Chromium 上开发和测试；macOS 和 Windows 的代码分支已经写好，
  但尚未在这两个系统上实际运行过（见 `tests/TEST.md`）。
- 在 Windows 上，会话文件写入时没有文件锁，请避免在同一瞬间对同一个会话
  运行两条命令。当输出被捕获或重定向、且系统使用传统代码页时，`--json`
  输出会把该代码页无法表示的字符转义为 `\uXXXX`（仍是合法 JSON），进度
  标记则退回为 ASCII 字符。

## 测试

```bash
pip install -e ".[dev]"
python -m pytest cli_anything/chrome/tests/test_core.py -v        # 不需要浏览器
CLI_ANYTHING_FORCE_INSTALLED=1 python -m pytest cli_anything/chrome/tests/ -v -s
```

测试计划和最新结果见 [`tests/TEST.md`](tests/TEST.md)。
