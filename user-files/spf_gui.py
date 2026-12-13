# -*- coding: utf-8 -*-
"""
SPF 抓取器 - 独立 GUI 版（多线程调度）
替代 Tampermonkey：CDP 注入用户脚本 + 多列表页并发 + 全局详情页限速
使用 chrome-cli 代替 Playwright

使用：直接运行 python spf_gui.py
"""
import sys, os, re, json, time, threading, queue, csv, traceback, random, subprocess
import socket, ssl, http.client
from collections import deque
from concurrent.futures import ThreadPoolExecutor, as_completed
from urllib.parse import urljoin, urlparse

try:
    # 用 pythonw 启动时 sys.stdout 是 None
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

import tkinter as tk
from tkinter import ttk, scrolledtext, filedialog, messagebox

# 添加 chrome-cli 到路径
CHROME_CLI_PATH = r"D:\chrome-cli"
if CHROME_CLI_PATH not in sys.path:
    sys.path.insert(0, CHROME_CLI_PATH)

# 导入 chrome-cli 模块
try:
    from cli_anything.chrome.core.session import Session
    from cli_anything.chrome.core.actions import run_action, ActionContext
    from cli_anything.chrome.core.page import PageSession
    from cli_anything.chrome.utils import chrome_backend as backend
    from cli_anything.chrome.utils.errors import JSError
    CHROME_CLI_AVAILABLE = True
except ImportError as e:
    CHROME_CLI_AVAILABLE = False
    print(f"警告: 无法导入 chrome-cli: {e}")

SCRIPTS_DIR = r"D:\chrome.crx"
NAMES_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "spf_names.json")
DONE_KEY = "spf_done_names"          # localStorage 里记录已完成名字（跨重启）
POLL_INTERVAL = 2.0
DETAIL_OPEN_INTERVAL = 8.0           # 全局详情页打开间隔（秒），所有标签页共享
LOG_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "spf_gui_debug.log")

APP_VERSION = "修复版 r3"              # 显示在窗口标题和日志第一行，用来确认运行的是哪个文件
START_WATCHDOG = 60.0                # 启动浏览器超过这么多秒还没结果，就在日志里报告卡在哪里

SITE_HOST = "searchpeoplefree.com"
SITE_URL = "https://www.searchpeoplefree.com"
NAV_TIMEOUT = 30.0                   # 等页面开始加载的最长时间（秒）
EVAL_TIMEOUT = 15.0                  # 单次 JS 执行的最长时间（秒）
RETRY_PAUSE = 15.0                   # 开页失败后，隔多久再试（秒）
MAX_OPEN_FAILS = 3                   # 同一个详情页连续开失败这么多次就放弃

PROXY_TEST_URL = "https://api.ipify.org/"   # 测试代理用的网址：它只返回访问者的 IP
PROXY_TEST_TIMEOUT = 10.0            # 测一个代理最多等多少秒
PROXY_TEST_PARALLEL = 8              # 同时测几个代理
CHROME_PROXY_SCHEMES = ("http", "https", "socks4", "socks5", "socks")   # Chrome 能用的代理类型

# 导入代理管理模块
from proxy_manager_新版本 import load_proxies, save_proxies, get_all_proxies, update_subscription, set_manual_proxies, set_subscription_url

SCRIPT_FILTER = ["SPF", "验证等待"]

GM_SHIM = r"""
window.__gm_open_queue = window.__gm_open_queue || [];
window.GM_openInTab = function(url, opt) {
  var u = String(url);
  try { u = new URL(u, location.href).href; } catch(e){}
  try {
    // 存进 sessionStorage：列表页自己翻页或被换到下一个名字时，还没取走的网址不会丢
    var q = JSON.parse(sessionStorage.getItem('__gm_open_queue') || '[]');
    q.push(u);
    sessionStorage.setItem('__gm_open_queue', JSON.stringify(q));
  } catch(e){ window.__gm_open_queue.push(u); }
  return 1;
};
window.GM_setValue = function(k, v) { try { localStorage.setItem('gm_' + k, JSON.stringify(v)); } catch(e){} };
window.GM_getValue = function(k, d) { try { var v = localStorage.getItem('gm_' + k); return v === null ? d : JSON.parse(v); } catch(e){ return d; } };
"""
SHIM_PROVIDES = {"GM_openInTab", "GM_setValue", "GM_getValue"}   # GM_SHIM 里实现了的函数


def dlog(msg):
    try:
        with open(LOG_FILE, "a", encoding="utf-8") as f:
            f.write(f"[{time.strftime('%H:%M:%S')}] {msg}\n")
    except Exception:
        pass


def match_pattern(pattern, url):
    p = pattern.strip()
    if p == "*://*/*":
        return url.startswith("http")
    rx = "".join(".*" if c == "*" else re.escape(c) for c in p)
    return re.match("^" + rx + "$", url) is not None


def name_to_slug(name):
    s = re.sub(r"\s+", "-", name.strip().lower())
    return re.sub(r"[^a-z0-9\-~]", "", s)


def is_site_url(url):
    try:
        host = (urlparse(url).hostname or "").lower()
    except Exception:
        return False
    return host == SITE_HOST or host.endswith("." + SITE_HOST)


def load_names():
    try:
        return json.load(open(NAMES_FILE, encoding="utf-8"))
    except Exception:
        return []


def save_names(names):
    json.dump(names, open(NAMES_FILE, "w", encoding="utf-8"), ensure_ascii=False, indent=1)


def load_scripts():
    """读取 SCRIPTS_DIR 里的用户脚本。返回 (脚本列表, 提示信息列表)。"""
    scripts, notes = [], []
    for fn in sorted(os.listdir(SCRIPTS_DIR)):
        if not fn.endswith(".user.js") or not any(k in fn for k in SCRIPT_FILTER):
            continue
        try:
            with open(os.path.join(SCRIPTS_DIR, fn), encoding="utf-8-sig") as f:
                src = f.read()
        except Exception as e:
            notes.append(f"❌ 读不了脚本 {fn}（需要 UTF-8 编码）: {e}")
            continue
        name = re.search(r"@name\s+(.+)", src)
        script = {
            "file": fn,
            "name": (name.group(1).strip() if name else fn),
            "matches": re.findall(r"@(?:match|include)\s+(\S+)", src),
            "src": src,
        }
        scripts.append(script)
        if not script["matches"]:
            notes.append(f"⚠ {fn} 没有 @match，不会注入到任何页面")
        missing = sorted({g for g in re.findall(r"@grant\s+(\S+)", src)
                          if g.startswith("GM") and g not in SHIM_PROVIDES})
        if missing:
            notes.append(f"⚠ {fn} 用到 {', '.join(missing)}，GM_SHIM 里没有实现，调用时会报错")
        if re.search(r"@require\s+\S+", src):
            notes.append(f"⚠ {fn} 有 @require，外部库不会被加载")
    return scripts, notes


def build_injection(script):
    """拼出注入到页面里的整段代码。

    先把脚本名记进 window.__spf_done（同一个文档只注入一次），再放 GM_SHIM，
    最后把用户脚本放进一个函数里执行（和 Tampermonkey 一样，脚本里的变量不会漏到全局）。
    """
    return (
        "(window.__spf_done = window.__spf_done || []).push("
        + json.dumps(script["name"]) + ");\n"
        + GM_SHIM + "\n;\n"
        + "(function () {\n" + script["src"] + "\n}).call(window);\nvoid 0;"
    )


# ---------- 代理测试 ----------
class ProxyTestError(Exception):
    """代理不可用，str(e) 是给用户看的原因"""


SOCKS5_ERRORS = {1: "代理内部错误", 2: "代理规则不允许", 3: "网络不可达", 4: "目标主机不可达",
                 5: "目标拒绝连接", 6: "超时", 7: "不支持的命令", 8: "不支持的地址类型"}


def parse_proxy(proxy):
    """把代理地址拆成 (类型, 主机, 端口)。Chrome 用不了的写法抛 ProxyTestError。"""
    text = str(proxy).strip()
    if "://" not in text:
        text = "http://" + text          # Chrome 对不带类型的地址按 http 代理处理
    try:
        u = urlparse(text)
        scheme, host, port = u.scheme.lower(), u.hostname, u.port
    except ValueError:
        raise ProxyTestError("地址格式不对")
    if scheme not in CHROME_PROXY_SCHEMES:
        raise ProxyTestError(f"Chrome 不能直接用 {scheme}:// 节点（只支持 http、https、socks4、socks5），"
                             "需要先用代理客户端转成本地端口")
    if u.username or u.password:
        raise ProxyTestError("地址里带账号密码，Chrome 的代理参数不支持这种写法")
    if not host:
        raise ProxyTestError("地址格式不对")
    if port is None:
        port = {"http": 80, "https": 443}.get(scheme, 1080)
    return scheme, host, port


def _recv_exact(sock, n):
    data = b""
    while len(data) < n:
        chunk = sock.recv(n - len(data))
        if not chunk:
            raise ProxyTestError("代理中途断开了连接")
        data += chunk
    return data


def open_tunnel(proxy, host, port, timeout):
    """经代理连到 host:port，返回已经打通的 socket。不发送账号密码（和 Chrome 一样）。"""
    scheme, phost, pport = parse_proxy(proxy)
    sock = socket.create_connection((phost, pport), timeout=timeout)
    try:
        sock.settimeout(timeout)
        if scheme in ("http", "https"):
            if scheme == "https":
                sock = ssl.create_default_context().wrap_socket(sock, server_hostname=phost)
            sock.sendall(f"CONNECT {host}:{port} HTTP/1.1\r\nHost: {host}:{port}\r\n\r\n".encode("ascii"))
            head = b""
            while b"\r\n\r\n" not in head:
                chunk = sock.recv(4096)
                if not chunk or len(head) > 65536:
                    raise ProxyTestError("代理没有按 HTTP 代理的方式应答")
                head += chunk
            status = head.split(b"\r\n", 1)[0].decode("latin-1").strip()
            code = (status.split() + ["", ""])[1]
            if code == "407":
                raise ProxyTestError("代理要求账号密码（407），Chrome 的代理参数给不了")
            if code != "200":
                raise ProxyTestError(f"代理拒绝了连接: {status[:80]}")
        elif scheme in ("socks5", "socks"):
            sock.sendall(b"\x05\x01\x00")                       # 只提供"不用密码"这一种方式
            ver, method = _recv_exact(sock, 2)
            if ver != 5:
                raise ProxyTestError("对方不是 SOCKS5 代理")
            if method != 0:
                raise ProxyTestError("代理要求账号密码，Chrome 的代理参数给不了")
            name = host.encode("idna")                           # 域名交给代理去解析
            sock.sendall(b"\x05\x01\x00\x03" + bytes([len(name)]) + name + port.to_bytes(2, "big"))
            ver, code, _, atyp = _recv_exact(sock, 4)
            if code != 0:
                raise ProxyTestError(f"SOCKS5 连接目标失败（{SOCKS5_ERRORS.get(code, '代码 %d' % code)}）")
            _recv_exact(sock, {1: 4, 4: 16}.get(atyp) or _recv_exact(sock, 1)[0])
            _recv_exact(sock, 2)
        else:                                                    # socks4：域名在本机解析
            ip = socket.inet_aton(socket.gethostbyname(host))
            sock.sendall(b"\x04\x01" + port.to_bytes(2, "big") + ip + b"\x00")
            reply = _recv_exact(sock, 8)
            if reply[1] != 0x5A:
                raise ProxyTestError(f"SOCKS4 连接目标失败（代码 {reply[1]}）")
        return sock
    except BaseException:
        sock.close()
        raise


def test_proxy(proxy, url=None, timeout=None):
    """测试一个代理能不能用。proxy 为 None 时测直连。

    做法：经代理访问 PROXY_TEST_URL（返回访问者 IP 的网址）。
    返回 (是否可用, 说明文字, 出口IP或None)。
    """
    url = url or PROXY_TEST_URL
    timeout = timeout or PROXY_TEST_TIMEOUT
    started = time.time()
    sock = None
    try:
        u = urlparse(url)
        host, port = u.hostname, u.port or (443 if u.scheme == "https" else 80)
        if proxy:
            sock = open_tunnel(proxy, host, port, timeout)
        else:
            sock = socket.create_connection((host, port), timeout=timeout)
        sock.settimeout(timeout)
        if u.scheme == "https":
            sock = ssl.create_default_context().wrap_socket(sock, server_hostname=host)
        path = (u.path or "/") + ("?" + u.query if u.query else "")
        sock.sendall((f"GET {path} HTTP/1.1\r\nHost: {u.netloc}\r\nUser-Agent: curl/8.0\r\n"
                      "Accept: */*\r\nConnection: close\r\n\r\n").encode("ascii"))
        response = http.client.HTTPResponse(sock)
        response.begin()
        body = response.read(2000).decode("utf-8", "replace").strip()
        seconds = time.time() - started
        if response.status != 200:
            return False, f"能连上代理，但测试网址返回 {response.status}", None
        ip = body.split()[0][:45] if body else ""
        return True, f"出口 IP {ip or '未知'}，{seconds:.1f} 秒", ip or None
    except ProxyTestError as e:
        return False, str(e), None
    except socket.timeout:
        return False, f"超时（{timeout:.0f} 秒内没有响应）", None
    except ConnectionRefusedError:
        return False, "连接被拒绝（地址或端口不对，或者代理没有开）", None
    except socket.gaierror:
        return False, "域名解析失败", None
    except ssl.SSLError as e:
        return False, f"加密连接失败: {getattr(e, 'reason', None) or e}", None
    except (OSError, http.client.HTTPException) as e:
        return False, f"连不上: {e or type(e).__name__}", None
    finally:
        if sock is not None:
            try:
                sock.close()
            except Exception:
                pass


LIST_RE = re.compile(r"^/find/([a-z0-9\-~]+?)(/p-\d+)?/?$", re.I)
DETAIL_RE = re.compile(r"^/find/[a-z0-9\-~]+/[a-z0-9]{10,}/?$", re.I)


class CDPPage:
    """一个标签页，接口模仿 Playwright 的一小部分。

    底层用 chrome-cli 的 PageSession：一个标签页一条 WebSocket 连接，
    用到时才连，断了自动重连。同一个对象只能在一个线程里用。
    """

    def __init__(self, endpoint, target_id, url=""):
        self.endpoint = endpoint          # (host, port)：浏览器的调试地址
        self.target_id = target_id
        self._ps = None
        self._url = url
        self._closed = False

    def _page(self):
        if self._closed:
            raise RuntimeError("标签页已关闭")
        if self._ps is None or self._ps.closed:
            host, port = self.endpoint
            self._ps = PageSession(backend.page_ws_url(host, port, self.target_id),
                                   self.target_id, timeout=EVAL_TIMEOUT)
        return self._ps

    def disconnect(self):
        """只断开连接，标签页留着"""
        if self._ps is not None:
            try:
                self._ps.close()
            except Exception:
                pass
            self._ps = None

    def mark_gone(self):
        """标签页已经不存在了（被用户或脚本关掉）"""
        self.disconnect()
        self._closed = True

    def close(self):
        """关闭标签页"""
        self.disconnect()
        if self._closed:
            return
        self._closed = True
        try:
            host, port = self.endpoint
            backend.close_target(host, port, self.target_id)
        except Exception as e:
            dlog(f"CLOSE TAB ERROR: {e}")

    def is_closed(self):
        """检查页面是否已关闭"""
        return self._closed

    @property
    def url(self):
        """获取当前 URL"""
        return self._url

    def goto(self, url):
        """导航到指定 URL。新页面开始加载就返回，不等整页加载完
        （主循环每一轮都会看 document.readyState）。"""
        try:
            result = self._page().conn.send("Page.navigate", {"url": url}, timeout=NAV_TIMEOUT)
        except Exception as e:
            raise RuntimeError(f"Navigation failed: {e}")
        if result.get("errorText"):
            raise RuntimeError(f"Navigation failed: {result['errorText']}")
        self._url = url

    def evaluate(self, expr, *args, timeout=None):
        """执行 JavaScript，返回结果；出错时抛异常。

        和 Playwright 一样：expr 可以是表达式，也可以是函数（"() => ..."、
        "(a, b) => ..."），是函数时用 args 调用它。
        """
        code = (
            "(() => { const __f = (" + expr + "\n); "
            "return typeof __f === 'function' ? __f(..." + json.dumps(list(args)) + ") : __f; })()"
        )
        return self._page().evaluate(code, timeout=timeout)

    def run_script(self, source):
        """在当前文档里执行一整段脚本（可以有多条语句）。脚本报错时抛 JSError。"""
        return self._page().evaluate(source, await_promise=False)

    def check_syntax(self, source):
        """source 有语法错误时返回错误信息，否则返回 None"""
        return self._page().check_syntax(source)

    def context(self):
        """返回上下文（模拟 Playwright）"""
        return self


class Runner(threading.Thread):
    """后台引擎：注入脚本 + 名字调度 + 详情页限速开启
    使用 chrome-cli 代替 Playwright

    浏览器和页面只在这个线程里操作。界面线程只能调用 stop()、
    request_reset_done()、site_eval()、stop_browser()。
    """

    def __init__(self, ui_queue, session_name, proxy=None, worker_count=1, open_interval=DETAIL_OPEN_INTERVAL,
                 shard=0, nshards=1, rid=0):
        super().__init__(daemon=True)
        self.q = ui_queue
        self.session_name = session_name
        self.proxy = proxy
        self.rid = rid
        self.shard = shard
        self.nshards = nshards
        self.running = True
        self.worker_count = max(1, worker_count)
        self.open_interval = open_interval
        self.browser = None
        self.session = None
        self.endpoint = None             # (host, port)：浏览器的调试地址
        self.connected = False
        self.scripts = []
        self.names_mtime = 0
        self.chrome_process = None

        # 调度状态
        self.todo = deque()              # 待处理名字 slug
        self.inprogress = {}             # 标签页 id -> slug（正在跑的列表页）
        self.done_names = set()          # 已完成 slug
        self.done_loaded = False
        self.detail_queue = deque()      # 待开的详情页 URL
        self.next_detail_at = 0.0        # 下次允许开详情页的时间戳
        self.opened_pages = {}           # 标签页 id -> page（详情页，抓完自动关）
        self.auto_open_set = False

        self._pages = {}                 # 标签页 id -> CDPPage（同一个标签页始终是同一个对象）
        self._wake = threading.Event()   # stop() 用它叫醒正在等待的循环
        self._reset_done_req = threading.Event()
        self._stop_lock = threading.Lock()
        self._done_dirty = False         # 完成名单还没写回 localStorage
        self._retry_at = 0.0             # 开列表页失败后，这个时间之前不再开
        self._open_fails = {}            # 详情页 URL -> 连续失败次数
        self._collected = 0
        self._had_work = False
        self._all_done_msg = False

    # ---------- 工具 ----------
    def emit(self, msg):
        dlog("RUNNER " + msg)
        self.q.put(("log", f"[{time.strftime('%H:%M:%S')}] {msg}"))

    def scripts_mtime(self):
        """名单文件和脚本文件的"指纹"：文件有增删改，返回值就会变"""
        sig = []
        try:
            if os.path.exists(NAMES_FILE):
                sig.append(("", os.path.getmtime(NAMES_FILE)))
            for fn in sorted(os.listdir(SCRIPTS_DIR)):
                if fn.endswith(".user.js") and any(k in fn for k in SCRIPT_FILTER):
                    sig.append((fn, os.path.getmtime(os.path.join(SCRIPTS_DIR, fn))))
        except Exception:
            pass
        return tuple(sig)

    def reload_scripts_if_needed(self):
        mt = self.scripts_mtime()
        if mt != self.names_mtime:
            self.names_mtime = mt
            try:
                self.scripts, notes = load_scripts()
            except Exception as e:
                self.scripts, notes = [], [f"❌ 读不到脚本目录 {SCRIPTS_DIR}: {e}"]
            self.emit(f"配置已更新: {len(self.scripts)} 个脚本")
            if not self.scripts and not notes:
                notes = [f"⚠ {SCRIPTS_DIR} 里没有可用的脚本"
                         f"（文件名要以 .user.js 结尾，并包含 {' 或 '.join(SCRIPT_FILTER)}）"]
            for note in notes:
                self.emit(note)
        # 名单文件单独变化时重建队列
        try:
            nmt = os.path.getmtime(NAMES_FILE) if os.path.exists(NAMES_FILE) else 0
        except Exception:
            nmt = 0
        if nmt != getattr(self, "_names_mtime", -1):
            self._names_mtime = nmt
            self.emit("名单文件变化，重建队列")
            self.rebuild_todo()

    def all_pages(self):
        """获取所有标签页。同一个标签页每次返回的都是同一个 CDPPage 对象。"""
        if not self.endpoint:
            return []
        host, port = self.endpoint
        targets = backend.list_targets(host, port)
        out, seen = [], set()
        for target in targets:
            if target.get("type") != "page":
                continue
            tid = target["id"]
            seen.add(tid)
            page = self._pages.get(tid)
            if page is None:
                page = self._pages[tid] = CDPPage(self.endpoint, tid)
            if page.is_closed():
                continue
            page._url = target.get("url", "")
            out.append(page)
        # 已经不存在的标签页：断开连接并标记为关闭
        for tid in [t for t in self._pages if t not in seen]:
            self._pages.pop(tid).mark_gone()
        return out

    def new_page(self, url):
        """开一个新标签页并打开 url。打不开时关掉这个标签页并抛异常。"""
        host, port = self.endpoint
        target = backend.new_target(host, port)
        page = CDPPage(self.endpoint, target["id"])
        self._pages[page.target_id] = page
        try:
            page.goto(url)
        except Exception:
            page.close()
            raise
        return page

    def ev(self, page, expr, *args):
        """执行 JavaScript，失败返回 None"""
        try:
            return page.evaluate(expr, *args)
        except Exception as e:
            dlog(f"EVAL ERROR [{self.page_url(page)[:60]}]: {e}")
            return None

    def page_url(self, page):
        """获取页面 URL"""
        try:
            return page.url
        except Exception:
            return ""

    def is_list_url(self, url):
        m = re.search(r"searchpeoplefree\.com(/find/[^?#]*)", url)
        return bool(m and LIST_RE.match(m.group(1)))

    def slug_of(self, url):
        m = re.search(r"searchpeoplefree\.com(/find/[^?#]*)", url)
        if not m:
            return None
        lm = LIST_RE.match(m.group(1))
        return lm.group(1).lower() if lm else None

    def browser_alive(self):
        try:
            return bool(self.endpoint) and backend.is_alive(*self.endpoint)
        except Exception:
            return False

    # ---------- 名字队列 ----------
    def rebuild_todo(self):
        names = load_names()
        seen = set()
        for i, n in enumerate(names):
            # 多实例分片：第 i 个名字归 shard = i % nshards 的实例
            if self.nshards > 1 and i % self.nshards != self.shard:
                continue
            s = name_to_slug(n)
            if s and s not in seen and s not in self.done_names:
                seen.add(s)
                if s not in self.todo and s not in self.inprogress.values():
                    self.todo.append(s)
        self.emit(f"[实例{self.rid}] 队列重建: 待处理 {len(self.todo)}，已完成 {len(self.done_names)}，进行中 {len(self.inprogress)}")

    def load_done_names(self, spf_page):
        if self.done_loaded or spf_page is None:
            return
        v = self.ev(spf_page,
                    "() => { try { return JSON.parse(localStorage.getItem('" + DONE_KEY + "')||'[]'); } catch(e){ return []; } }")
        if not isinstance(v, list):
            return                       # 这一轮没读到（页面正在跳转等），下一轮再读
        self.done_names |= {s for s in v if isinstance(s, str)}
        self.done_loaded = True
        # 历史上已完成的名字不用再排队
        self.todo = deque(s for s in self.todo if s not in self.done_names)
        self.emit(f"已加载历史完成名单: {len(self.done_names)} 个")

    def save_done_names(self, spf_page):
        """把完成名单写回 localStorage，成功返回 True"""
        if spf_page is None:
            return False
        try:
            spf_page.evaluate(
                "(names) => localStorage.setItem('" + DONE_KEY + "', JSON.stringify(names))",
                sorted(self.done_names))
            return True
        except Exception as e:
            dlog(f"SAVE DONE ERROR: {e}")
            return False

    def request_reset_done(self):
        """界面线程调用：让后台循环在下一轮清空完成名单"""
        self._reset_done_req.set()
        self._wake.set()

    # ---------- 启动浏览器 ----------
    def start_chrome_with_cli(self):
        """使用 chrome-cli 启动浏览器"""
        if not CHROME_CLI_AVAILABLE:
            self.emit("❌ chrome-cli 不可用")
            return None

        try:
            session = Session(self.session_name)
            session.reload()

            # 如果浏览器已经在运行，先停止
            if session.is_running():
                self.emit(f"[实例{self.rid}] 上次的浏览器还开着，先关闭")
                with ActionContext(session) as ctx:
                    run_action(ctx, "browser.stop")

            # 启动浏览器
            with ActionContext(session) as ctx:
                params = {"headless": False}  # 显示窗口以便调试
                if self.proxy:
                    params["proxy"] = self.proxy
                result = run_action(ctx, "browser.start", params)

            self.endpoint = session.require_running()
            self.session = session
            return session
        except Exception as e:
            dlog("START FAIL: " + traceback.format_exc())
            self.emit(f"启动失败: {e}")
            return None

    # ---------- 线程入口 ----------
    def run(self):
        try:
            self.emit(f"[实例{self.rid}] 正在启动浏览器…")
            watchdog = threading.Timer(START_WATCHDOG, self.report_stuck)
            watchdog.daemon = True
            watchdog.start()
            try:
                started = self.start_chrome_with_cli()
            finally:
                watchdog.cancel()
            if started is None:
                return
            self.connected = True
            self.q.put(("status", self.rid))
            self.emit(f"[实例{self.rid}] 浏览器已启动（{self.proxy or '直连'}，调试端口 {self.endpoint[1]}）")
            while self.running:
                try:
                    self.tick()
                except Exception as e:
                    if not self.running:
                        break
                    dlog("LOOP ERR: " + traceback.format_exc())
                    if not self.browser_alive():
                        self.emit(f"[实例{self.rid}] 浏览器已关闭或连不上，本实例停止")
                        break
                    self.emit(f"循环异常: {e}")
                self._wake.wait(POLL_INTERVAL)
                self._wake.clear()
        except Exception:
            dlog("RUNNER FATAL: " + traceback.format_exc())
        finally:
            self.running = False
            self.connected = False
            self.shutdown()
            self.q.put(("status", self.rid))

    def report_stuck(self):
        """启动太久时，把后台线程此刻停在哪一行写进日志（方便定位问题）"""
        frame = sys._current_frames().get(self.ident)
        stack = traceback.extract_stack(frame) if frame is not None else []
        dlog("START STUCK:\n" + "".join(traceback.format_list(stack)))
        where = " <- ".join(f"{os.path.basename(f.filename)}:{f.lineno} {f.name}"
                            for f in reversed(stack[-4:]))
        self.emit(f"⚠ [实例{self.rid}] 启动浏览器已超过 {START_WATCHDOG:.0f} 秒，还在等。当前位置: {where or '未知'}")

    def tick(self):
        """主循环的一轮"""
        self.reload_scripts_if_needed()
        pages = self.all_pages()

        # 找一个 spf 页面用于读写 localStorage
        spf_page = next((pg for pg in pages if is_site_url(self.page_url(pg))), None)

        if self._reset_done_req.is_set():
            self._reset_done_req.clear()
            self.done_names.clear()
            self.done_loaded = True
            self._done_dirty = True
            self._all_done_msg = False
            self.rebuild_todo()
            # 空闲的列表页还留着上一轮的"已完成"标记，让它们直接去跑下一个名字
            for pg in pages:
                if (self.todo and len(self.inprogress) < self.worker_count
                        and pg.target_id not in self.inprogress
                        and pg.target_id not in self.opened_pages
                        and self.is_list_url(self.page_url(pg))):
                    self.assign_next(pg)
        self.load_done_names(spf_page)
        if self._done_dirty and self.done_loaded and spf_page is not None:
            self._done_dirty = not self.save_done_names(spf_page)
        self.skip_done_workers()

        # ---- 状态上报 ----
        auto_open = False
        if spf_page is not None:
            n = self.ev(spf_page,
                "() => { try { return JSON.parse(localStorage.getItem('spf_collected_data')||'[]').length; } catch(e){ return 0; } }")
            if isinstance(n, int):
                self._collected = n
            auto_open = bool(self.ev(spf_page,
                "() => localStorage.getItem('gm_spf_auto_open') === 'true'"))
            # 并发模式自动开启 F2 等效开关
            if self.worker_count > 0 and not self.auto_open_set:
                try:
                    spf_page.evaluate("() => localStorage.setItem('gm_spf_auto_open','true')")
                    self.auto_open_set = True
                except Exception:
                    pass
        self.q.put(("state", {
            "rid": self.rid,
            "collected": self._collected, "auto_open": auto_open,
            "open_details": [self.page_url(pp) for pp in self.opened_pages.values()],
            "pages": [self.page_url(pg) for pg in pages if self.page_url(pg).startswith("http")],
            "workers": {self.page_url(pg): self.inprogress[pg.target_id]
                        for pg in pages if pg.target_id in self.inprogress},
            "todo_left": len(self.todo), "done": len(self.done_names),
            "detail_queue": len(self.detail_queue),
        }))

        # ---- 注入脚本 ----
        for page in pages:
            url = self.page_url(page)
            if not url.startswith("http"):
                continue
            if not any(match_pattern(m, url) for s in self.scripts for m in s["matches"]):
                continue
            st = self.ev(page, "() => ({rs: document.readyState, href: location.href, "
                               "done: window.__spf_done || []})")
            if not isinstance(st, dict) or st.get("rs") == "loading":
                continue
            href = st.get("href") or url
            done = set(st.get("done") or [])
            for s in self.scripts:
                if s.get("broken") or s["name"] in done:
                    continue
                if any(match_pattern(m, href) for m in s["matches"]):
                    self.inject(page, s, href)

        # ---- 名字调度 ----
        self.manage_workers(pages, spf_page)

        # ---- 收详情页打开队列（全局限速） ----
        for page in pages:
            if not is_site_url(self.page_url(page)):
                continue
            # 取出并清空，一步完成，中间不会漏掉新加进来的
            q = self.ev(page, """() => {
                let q = (window.__gm_open_queue || []).splice(0);
                try {
                    q = q.concat(JSON.parse(sessionStorage.getItem('__gm_open_queue') || '[]'));
                    sessionStorage.removeItem('__gm_open_queue');
                } catch (e) {}
                return q;
            }""")
            for u in q or []:
                full = urljoin(self.page_url(page), u) if isinstance(u, str) else ""
                if full.startswith("http"):
                    self.detail_queue.append(full)
        if self.detail_queue and pages and time.time() >= self.next_detail_at:
            u = self.detail_queue.popleft()
            try:
                np = self.new_page(u)
                self.opened_pages[np.target_id] = np
                self._open_fails.pop(u, None)
                # 间隔随机化：设定值 ±40%，防止固定节奏被检测
                jitter = self.open_interval * random.uniform(0.6, 1.4)
                self.next_detail_at = time.time() + jitter
                self.emit(f"↗ 开详情页: {u[-50:]}（下次约{jitter:.0f}s后）")
            except Exception as e:
                fails = self._open_fails[u] = self._open_fails.get(u, 0) + 1
                self.next_detail_at = time.time() + RETRY_PAUSE
                if fails >= MAX_OPEN_FAILS:
                    del self._open_fails[u]
                    self.emit(f"开页失败 {fails} 次，放弃 {u[-50:]}: {e}")
                else:
                    self.detail_queue.append(u)      # 放到队尾，稍后再试
                    self.emit(f"开页失败（稍后重试）: {e}")

        # ---- 抓取完成自动关页 ----
        for tid, pp in list(self.opened_pages.items()):
            if pp.is_closed():
                del self.opened_pages[tid]
                continue
            if self.ev(pp, "() => !!document.getElementById('ai-capture-success-checkmark')"):
                pp.close()
                del self.opened_pages[tid]
                self.emit("✓ 抓取完成，关闭详情页")

    def inject(self, page, s, url):
        """把一个用户脚本注入到页面的当前文档"""
        source = build_injection(s)
        try:
            page.run_script(source)
            self.emit(f"注入 {s['name']} -> {url[:70]}")
        except JSError as e:
            syntax = None
            if "SyntaxError" in str(e):
                try:
                    # 只检查用户脚本本身，这样报出来的行号就是脚本文件里的行号
                    syntax = page.check_syntax("(function () {" + s["src"] + "\n})")
                except Exception:
                    pass
            if syntax:
                # 语法错误：整段都没执行。停用它，文件改好保存后会自动重新加载
                s["broken"] = True
                self.emit(f"❌ 脚本有语法错误，已停用 {s['file']}: {syntax}")
            else:
                # 脚本已经执行、中途报错：已记入 __spf_done，这个页面不会重复注入
                self.emit(f"⚠ 脚本执行报错 {s['name']} -> {url[:50]}: {e}")
        except Exception as e:
            # 页面正在跳转、连接断开等：下一轮会重试
            self.emit(f"注入失败 {s['name']}: {e}")

    # ---------- 多列表页调度 ----------
    def manage_workers(self, pages, spf_page):
        # 1) 认领/跟踪列表页
        for pg in pages:
            url = self.page_url(pg)
            if not (url.startswith("http") and is_site_url(url) and self.is_list_url(url)):
                continue
            tid = pg.target_id
            if tid in self.inprogress or tid in self.opened_pages:
                continue
            slug = self.slug_of(url)
            if not slug:
                continue
            # 已完成的名字不再当 worker
            if slug in self.done_names:
                continue
            self.inprogress[tid] = slug
            if slug in self.todo:
                self.todo.remove(slug)
            self.emit(f"👷 接管列表页: {slug}")

        # 2) 检查每个 worker 是否翻完
        for tid, slug in list(self.inprogress.items()):
            pg = self._pages.get(tid)
            if pg is None or pg.is_closed():
                # 标签被关：名字回队尾重试
                del self.inprogress[tid]
                if slug not in self.done_names and slug not in self.todo:
                    self.todo.append(slug)
                continue
            done = self.ev(pg, "() => window.__spf_done_name || null")
            if done == slug:
                self.done_names.add(slug)
                del self.inprogress[tid]
                self._done_dirty = not (self.done_loaded and self.save_done_names(spf_page))
                self.emit(f"🏁 名字完成: {slug}（累计 {len(self.done_names)}）")
                # 给这个标签页分配下一个名字
                self.assign_next(pg)

        # 3) 补齐 worker 数量
        if self.todo or self.inprogress:
            self._had_work = True
            self._all_done_msg = False
        while (len(self.inprogress) < self.worker_count and self.todo and pages
               and time.time() >= self._retry_at):
            slug = self.todo.popleft()
            try:
                np = self.new_page(f"{SITE_URL}/find/{slug}")
            except Exception as e:
                self.todo.appendleft(slug)
                self._retry_at = time.time() + RETRY_PAUSE
                self.emit(f"开列表页失败（{RETRY_PAUSE:.0f} 秒后重试）: {e}")
                break
            self.inprogress[np.target_id] = slug
            self.emit(f"🆕 开列表页: {slug}（待处理剩 {len(self.todo)}）")

        # 4) 队列耗尽提示（只提示一次）
        if self._had_work and not self.todo and not self.inprogress and not self._all_done_msg:
            self._all_done_msg = True
            self.emit("🎉 名单全部处理完毕")

    def skip_done_workers(self):
        """列表页是在读到历史完成名单之前开的：名字以前已经跑完的，直接换下一个"""
        for tid, slug in list(self.inprogress.items()):
            pg = self._pages.get(tid)
            if slug in self.done_names and pg is not None and not pg.is_closed():
                del self.inprogress[tid]
                self.emit(f"⏭ {slug} 以前已完成，跳过")
                self.assign_next(pg)

    def assign_next(self, page):
        if not self.todo:
            self.emit("📭 名单已空，列表页空闲")
            return
        slug = self.todo.popleft()
        try:
            page.goto(f"{SITE_URL}/find/{slug}")
            self.inprogress[page.target_id] = slug
            self.emit(f"🔁 复用标签页 → {slug}（剩 {len(self.todo)}）")
        except Exception as e:
            self.emit(f"跳转失败: {e}")
            # 失败时重新加入队列
            if slug not in self.done_names:
                self.todo.appendleft(slug)

    def _safe_url(self, page):
        return self.page_url(page)

    # ---------- 给界面线程用 ----------
    def site_eval(self, expr, *args):
        """在本实例任意一个 searchpeoplefree 页面上执行 JS，返回 (是否成功, 结果)。

        用临时连接，不碰后台循环的连接，所以可以在界面线程里调用。
        """
        endpoint = self.endpoint
        if not self.connected or not endpoint:
            return False, None
        try:
            targets = backend.list_targets(*endpoint)
        except Exception as e:
            dlog(f"SITE EVAL ERROR: {e}")
            return False, None
        for target in targets:
            if target.get("type") != "page" or not is_site_url(target.get("url", "")):
                continue
            page = CDPPage(endpoint, target["id"], target.get("url", ""))
            try:
                return True, page.evaluate(expr, *args, timeout=8.0)
            except Exception as e:
                dlog(f"SITE EVAL ERROR: {e}")
            finally:
                page.disconnect()
        return False, None

    def stop(self):
        """让后台线程退出；线程退出时自己关浏览器"""
        self.running = False
        self._wake.set()

    def shutdown(self):
        for page in list(self._pages.values()):
            page.disconnect()
        self._pages.clear()
        self.stop_browser()

    def stop_browser(self):
        """停止浏览器（重复调用没有副作用）"""
        with self._stop_lock:
            session, self.session = self.session, None
            if session is None or not CHROME_CLI_AVAILABLE:
                return
            try:
                with ActionContext(session) as ctx:
                    run_action(ctx, "browser.stop")
            except Exception as e:
                dlog(f"STOP ERROR: {e}")


class App:
    def __init__(self, root):
        self.root = root
        root.title(f"SPF 抓取器 [{APP_VERSION}]")
        root.geometry("1020x850")
        root.configure(bg="#1e1e2e")

        self.q = queue.Queue()
        self.runners = []          # 每个元素 = 一个 Chrome 实例的 Runner
        self.state_by_rid = {}     # rid -> 最近一次 state payload

        style = ttk.Style()
        try:
            style.theme_use("clam")
        except Exception:
            pass
        style.configure("TFrame", background="#1e1e2e")
        style.configure("TLabel", background="#1e1e2e", foreground="#cdd6f4", font=("Consolas", 10))
        style.configure("Title.TLabel", font=("Consolas", 13, "bold"), foreground="#89b4fa")
        style.configure("Big.TLabel", font=("Consolas", 22, "bold"), foreground="#f9e2af")
        style.configure("TButton", font=("Consolas", 10))

        # ===== 顶部状态栏 =====
        top = ttk.Frame(root)
        top.pack(fill="x", padx=10, pady=8)
        ttk.Label(top, text="SPF 抓取器", style="Title.TLabel").pack(side="left")
        self.lbl_conn = ttk.Label(top, text="● 未连接", foreground="#f38ba8")
        self.lbl_conn.pack(side="left", padx=20)
        self.lbl_count = ttk.Label(top, text="已抓取: 0", style="Big.TLabel")
        self.lbl_count.pack(side="right")

        # ===== 代理配置 =====
        pf = ttk.LabelFrame(root, text=" 代理配置（每行一条，支持 http://host:port 或 socks5://host:port） ")
        pf.pack(fill="x", padx=10, pady=4)
        
        # 手动代理输入
        proxy_input_frame = ttk.Frame(pf)
        proxy_input_frame.pack(fill="x", padx=6, pady=4)
        self.proxy_txt = scrolledtext.ScrolledText(proxy_input_frame, height=3, bg="#313244", fg="#cdd6f4",
                                                   insertbackground="#cdd6f4", font=("Consolas", 9))
        self.proxy_txt.pack(side="left", fill="both", expand=True, padx=(0, 6))
        proxy_btn_frame = ttk.Frame(proxy_input_frame)
        proxy_btn_frame.pack(side="right")
        ttk.Button(proxy_btn_frame, text="保存代理", command=self.save_proxies).pack(fill="x", pady=2)
        ttk.Button(proxy_btn_frame, text="清空", command=lambda: self.proxy_txt.delete("1.0", "end")).pack(fill="x", pady=2)
        self.btn_test_proxy = ttk.Button(proxy_btn_frame, text="测试代理", command=self.test_proxies)
        self.btn_test_proxy.pack(fill="x", pady=2)
        
        # 订阅地址
        sub_frame = ttk.Frame(pf)
        sub_frame.pack(fill="x", padx=6, pady=(0, 4))
        ttk.Label(sub_frame, text="订阅地址:").pack(side="left")
        self.sub_url_entry = ttk.Entry(sub_frame)
        self.sub_url_entry.pack(side="left", fill="x", expand=True, padx=6)
        ttk.Button(sub_frame, text="保存订阅", command=self.save_subscription).pack(side="left", padx=6)
        ttk.Button(sub_frame, text="更新订阅", command=self.update_subscription).pack(side="left")
        
        # 代理状态
        proxy_status_frame = ttk.Frame(pf)
        proxy_status_frame.pack(fill="x", padx=6, pady=(0, 4))
        self.lbl_proxy_status = ttk.Label(proxy_status_frame, text="", foreground="#6c7086")
        self.lbl_proxy_status.pack(side="left")
        
        # 加载代理配置
        self.load_proxy_config()

        # ===== 名单 + 并发设置 =====
        nf = ttk.LabelFrame(root, text=" 名单（每行一个名字，名 在前） ")
        nf.pack(fill="x", padx=10, pady=4)
        self.names_txt = scrolledtext.ScrolledText(nf, height=4, bg="#313244", fg="#cdd6f4",
                                                  insertbackground="#cdd6f4", font=("Consolas", 10))
        self.names_txt.pack(fill="x", padx=6, pady=4)
        names = load_names()
        if names:
            self.names_txt.insert("1.0", "\n".join(names))
        btn_row = ttk.Frame(nf)
        btn_row.pack(fill="x", padx=6, pady=(0, 6))
        ttk.Button(btn_row, text="保存名单", command=self.save_names).pack(side="left")
        ttk.Button(btn_row, text="清空名单", command=lambda: self.names_txt.delete("1.0", "end")).pack(side="left", padx=6)
        ttk.Label(btn_row, text="实例数:").pack(side="left", padx=(16, 4))
        self.spin_inst = ttk.Spinbox(btn_row, from_=1, to=8, width=3)
        self.spin_inst.delete(0, "end")
        self.spin_inst.insert(0, "1")
        self.spin_inst.pack(side="left")
        ttk.Label(btn_row, text="每实例并发:").pack(side="left", padx=(10, 4))
        self.spin_workers = ttk.Spinbox(btn_row, from_=1, to=6, width=4)
        self.spin_workers.delete(0, "end")
        self.spin_workers.insert(0, "1")
        self.spin_workers.pack(side="left")
        ttk.Label(btn_row, text="详情间隔(秒,随机±40%):").pack(side="left", padx=(10, 4))
        self.spin_interval = ttk.Entry(btn_row, width=6)
        self.spin_interval.insert(0, "8")
        self.spin_interval.pack(side="left")
        self.lbl_pool = ttk.Label(btn_row, text="", foreground="#6c7086")
        self.lbl_pool.pack(side="left", padx=10)

        # ===== 中部：标签页 =====
        mid = ttk.Frame(root)
        mid.pack(fill="both", expand=True, padx=10, pady=4)
        right = ttk.LabelFrame(mid, text=" 列表页 / 标签页 ")
        right.pack(side="left", fill="both", expand=True)
        self.pg_txt = scrolledtext.ScrolledText(right, height=10, bg="#11111b", fg="#89b4fa",
                                               font=("Consolas", 9), state="disabled")
        self.pg_txt.pack(fill="both", expand=True, padx=4, pady=4)

        # ===== 底部：日志 + 控制按钮 =====
        bot = ttk.Frame(root)
        bot.pack(fill="both", expand=True, padx=10, pady=4)
        logf = ttk.LabelFrame(bot, text=" 日志 ")
        logf.pack(side="left", fill="both", expand=True, padx=(0, 5))
        self.log_txt = scrolledtext.ScrolledText(logf, height=14, bg="black", fg="#cdd6f4",
                                                font=("Consolas", 9), state="disabled")
        self.log_txt.pack(fill="both", expand=True, padx=4, pady=4)
        ctrl = ttk.Frame(bot, width=170)
        ctrl.pack(side="left", fill="y", padx=(5, 0))
        self.btn_start = ttk.Button(ctrl, text="▶ 开始", command=self.start_runner)
        self.btn_start.pack(fill="x", pady=3)
        self.btn_stop = ttk.Button(ctrl, text="■ 停止", command=self.stop_runner, state="disabled")
        self.btn_stop.pack(fill="x", pady=3)
        ttk.Button(ctrl, text="导出 CSV", command=self.export_csv).pack(fill="x", pady=3)
        ttk.Button(ctrl, text="清空数据", command=self.clear_data).pack(fill="x", pady=3)
        ttk.Button(ctrl, text="重置完成名单", command=self.reset_done).pack(fill="x", pady=3)
        self.lbl_auto = ttk.Label(ctrl, text="-", foreground="#6c7086")
        self.lbl_auto.pack(pady=6)

        self.emit_log(f"程序版本: {APP_VERSION}（{os.path.abspath(__file__)}）")
        self.root.after(200, self.poll_queue)
        self.root.protocol("WM_DELETE_WINDOW", self.on_close)

    # ---------- 名单 ----------
    def save_names(self):
        names = [l.strip() for l in self.names_txt.get("1.0", "end").splitlines() if l.strip()]
        save_names(names)
        self.lbl_pool.config(text=f"已保存 {len(names)} 个名字")
        self.emit_log(f"名单已保存: {len(names)} 个")

    # ---------- 代理配置 ----------
    def load_proxy_config(self):
        """加载代理配置到 GUI"""
        config = load_proxies()
        # 手动代理
        manual = config.get("manual", [])
        if manual:
            self.proxy_txt.insert("1.0", "\n".join(manual))
        # 订阅地址
        sub_url = config.get("subscription", "")
        self.sub_url_entry.insert(0, sub_url)
        # 更新状态
        self.update_proxy_status()

    def save_proxies(self):
        """保存手动代理列表"""
        text = self.proxy_txt.get("1.0", "end")
        result = set_manual_proxies(text)
        if result["success"]:
            self.emit_log(f"代理已保存: {result['count']} 个")
            self.update_proxy_status()
        else:
            messagebox.showerror("错误", result["message"])

    def save_subscription(self):
        """保存订阅地址"""
        url = self.sub_url_entry.get().strip()
        result = set_subscription_url(url)
        if result["success"]:
            self.emit_log("订阅地址已保存")
        else:
            messagebox.showerror("错误", result["message"])

    def update_subscription(self):
        """更新订阅代理"""
        result = update_subscription()
        if result["success"]:
            self.emit_log(result["message"])
            self.update_proxy_status()
        else:
            messagebox.showerror("错误", result["message"])

    def test_proxies(self):
        """测试"开始"时会用到的那份代理列表（已保存的手动代理 + 订阅代理），结果写到日志"""
        if getattr(self, "_proxy_testing", False):
            return
        proxies = [str(p).strip() for p in (get_all_proxies() or []) if str(p).strip()]
        if not proxies:
            self.emit_log("没有可测试的代理（先填好并点保存代理，或者更新订阅）")
            return
        try:
            ni = int(self.spin_inst.get())
        except Exception:
            ni = 1
        self._proxy_testing = True
        self.btn_test_proxy.config(state="disabled")
        self.emit_log(f"开始测试 {len(proxies)} 个代理（经代理访问 {PROXY_TEST_URL}，"
                      f"每个最多等 {PROXY_TEST_TIMEOUT:.0f} 秒）…")
        threading.Thread(target=self._run_proxy_test, args=(proxies, ni), daemon=True).start()

    def _run_proxy_test(self, proxies, ni):
        # 在后台线程里跑：这里只往队列里放消息，不直接碰界面控件
        try:
            ok, info, direct_ip = test_proxy(None)
            self.emit_log(f"  直连（不走代理） {'✓' if ok else '✗'} {info}")
            total, good = len(proxies), 0
            results, shown = {}, 0
            with ThreadPoolExecutor(max_workers=max(1, min(PROXY_TEST_PARALLEL, total))) as pool:
                futures = {pool.submit(test_proxy, proxy): i for i, proxy in enumerate(proxies)}
                for future in as_completed(futures):
                    try:
                        results[futures[future]] = future.result()
                    except Exception as e:
                        results[futures[future]] = (False, f"测试出错: {e}", None)
                    # 同时测，但按列表顺序一行一行显示
                    while shown in results:
                        i, (ok, info, ip) = shown, results[shown]
                        shown += 1
                        good += 1 if ok else 0
                        if ok and ip and ip == direct_ip:
                            info += "  ⚠ 和直连的 IP 一样，代理可能没有起作用"
                        who = f"实例{i} 用" if i < ni else "当前实例数用不到"
                        addr = proxies[i] if len(proxies[i]) <= 60 else proxies[i][:57] + "…"
                        self.emit_log(f"  代理{i + 1}/{total} {'✓' if ok else '✗'} {addr} → {info}（{who}）")
            self.emit_log(f"代理测试完成: {good} 个可用，{total - good} 个不可用")
        except Exception as e:
            dlog("PROXY TEST ERR: " + traceback.format_exc())
            self.emit_log(f"代理测试出错: {e}")
        finally:
            self.q.put(("proxy_test_done", None))

    def update_proxy_status(self):
        """更新代理状态显示"""
        config = load_proxies()
        manual_count = len(config.get("manual", []))
        sub_count = len(config.get("subscription_proxies", []))
        last_update = config.get("last_update", "未更新")
        total = manual_count + sub_count
        status = f"手动: {manual_count} | 订阅: {sub_count} | 总计: {total} | 最后更新: {last_update}"
        self.lbl_proxy_status.config(text=status)

    def reset_done(self):
        alive = [r for r in self.runners if r.is_alive()]
        if not alive:
            self.emit_log("没有正在运行的实例。请先点开始，再重置完成名单")
            return
        for r in alive:
            r.request_reset_done()
        self.emit_log("已重置完成名单（所有名字将重新跑）")

    # ---------- 引擎控制 ----------
    def start_runner(self):
        if any(r.is_alive() for r in self.runners):
            self.emit_log("上一轮还没有完全停止，请等几秒再点开始")
            return
        self.save_names()
        
        # 检查 chrome-cli 是否可用
        if not CHROME_CLI_AVAILABLE:
            messagebox.showerror("错误", "chrome-cli 不可用，请确保已正确安装")
            return
        
        try:
            ni = int(self.spin_inst.get())
            wc = int(self.spin_workers.get())
            oi = float(self.spin_interval.get())
        except Exception:
            ni, wc, oi = 1, 1, 8.0
        
        # 获取代理列表
        proxies = get_all_proxies()
        if not proxies:
            self.emit_log("警告: 未配置代理，将使用直连")
        
        self.runners = []
        self.state_by_rid = {}
        for i in range(ni):
            # 为每个实例分配一个代理（如果有的话）
            proxy = proxies[i] if i < len(proxies) else None
            session_name = f"spf_instance_{i}"
            
            r = Runner(self.q, session_name=session_name, proxy=proxy,
                       worker_count=wc, open_interval=oi,
                       shard=i, nshards=ni, rid=i)
            r.start()
            self.runners.append(r)
        
        self.btn_start.config(state="disabled")
        self.btn_stop.config(state="normal")
        proxy_info = f"，共 {len(proxies)} 个代理" if proxies else "（无代理）"
        self.lbl_conn.config(text=f"● 启动中... ({ni} 实例{proxy_info})", foreground="#f9e2af")

    def stop_runner(self):
        for r in self.runners:
            r.stop()
        self.btn_start.config(state="normal")
        self.btn_stop.config(state="disabled")
        self.lbl_conn.config(text="● 已停止", foreground="#f38ba8")

    # ---------- 数据操作 ----------
    def export_csv(self):
        # 多实例数据分散在各 profile 的 localStorage，合并去重导出
        seen_urls = set()
        data = []
        for runner in self.runners:
            ok, rows = runner.site_eval(
                "() => JSON.parse(localStorage.getItem('spf_collected_data')||'[]')")
            if not ok or not isinstance(rows, list):
                continue
            for row in rows:
                if not isinstance(row, dict):
                    continue
                u = row.get("url", "")
                if u and u not in seen_urls:
                    seen_urls.add(u)
                    data.append(row)
        if not data:
            messagebox.showinfo("提示", "没有已抓取的数据\n（数据存在浏览器里：需要浏览器正在运行，并且开着该网站的页面）")
            return
        path = filedialog.asksaveasfilename(defaultextension=".csv",
                                            initialfile=f"SPF_{time.strftime('%Y%m%d')}.csv",
                                            filetypes=[("CSV", "*.csv")])
        if not path:
            return

        def joined(value):
            return " | ".join(str(x) for x in value) if isinstance(value, list) else str(value or "")

        with open(path, "w", newline="", encoding="utf-8-sig") as f:
            w = csv.writer(f)
            w.writerow(["name", "age", "phones", "emails", "addresses", "url", "scrapedAt"])
            for row in data:
                w.writerow([row.get("name",""), row.get("age",""),
                            joined(row.get("phones")), joined(row.get("emails")),
                            joined(row.get("addresses")), row.get("url",""), row.get("scrapedAt","")])
        self.emit_log(f"已导出 {len(data)} 条 -> {path}")

    def clear_data(self):
        cleared = 0
        for runner in self.runners:
            ok, _ = runner.site_eval("() => localStorage.setItem('spf_collected_data','[]')")
            cleared += 1 if ok else 0
        self.emit_log(f"已清空抓取数据（{cleared}/{len(self.runners)} 个实例）")

    # ---------- 日志/状态 ----------
    def emit_log(self, msg):
        dlog("GUI " + msg)
        self.q.put(("log", f"[{time.strftime('%H:%M:%S')}] {msg}"))

    def set_text(self, widget, text):
        widget.config(state="normal")
        widget.delete("1.0", "end")
        widget.insert("1.0", text)
        widget.config(state="disabled")

    def refresh_conn(self):
        """按各实例的实际状态更新左上角的连接状态"""
        alive = sum(1 for r in self.runners if r.connected)
        if alive:
            self.lbl_conn.config(text=f"● 已连接 {alive}/{len(self.runners)} 实例", foreground="#a6e3a1")
        elif any(r.running for r in self.runners):
            self.lbl_conn.config(text="● 启动中...", foreground="#f9e2af")
        else:
            self.lbl_conn.config(text="● 已停止" if self.runners else "● 未连接", foreground="#f38ba8")

    def poll_queue(self):
        try:
            while True:
                kind, payload = self.q.get_nowait()
                if kind == "log":
                    self.log_txt.config(state="normal")
                    self.log_txt.insert("end", payload + "\n")
                    self.log_txt.see("end")
                    self.log_txt.config(state="disabled")
                elif kind == "status":
                    self.refresh_conn()
                elif kind == "proxy_test_done":
                    self._proxy_testing = False
                    self.btn_test_proxy.config(state="normal")
                elif kind == "state":
                    rid = payload.get("rid", 0)
                    self.state_by_rid[rid] = payload
                    states = list(self.state_by_rid.values())
                    self.lbl_count.config(text=f"已抓取: {sum(s['collected'] for s in states)}")
                    self.refresh_conn()
                    todo_left = sum(s["todo_left"] for s in states)
                    done = sum(s["done"] for s in states)  # 各实例分片不重叠，求和即总数
                    dq = sum(s["detail_queue"] for s in states)
                    self.lbl_auto.config(
                        text=f"队列:{todo_left} 完成:{done} 详情排队:{dq}",
                        foreground="#89b4fa")
                    all_pages, all_workers = [], {}
                    for s in states:
                        all_pages += s["pages"]
                        all_workers.update(s["workers"])
                    others = [u for u in all_pages if u not in all_workers]
                    self.set_text(self.pg_txt, "\n".join(others) or "（无）")
        except queue.Empty:
            pass
        self.root.after(300, self.poll_queue)

    def on_close(self):
        for r in self.runners:
            r.stop()
        # 等后台线程自己把浏览器关掉；等不到就直接关
        deadline = time.time() + 6.0
        for r in self.runners:
            r.join(max(0.0, deadline - time.time()))
            if r.is_alive():
                r.stop_browser()
        self.root.destroy()


if __name__ == "__main__":
    dlog("=== GUI START (multi) ===")
    if not os.path.exists(NAMES_FILE):
        save_names([])
    try:
        root = tk.Tk()
        App(root)
        root.mainloop()
    except Exception:
        dlog("FATAL: " + traceback.format_exc())
        raise
