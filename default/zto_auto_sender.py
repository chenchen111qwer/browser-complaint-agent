# -*- coding: utf-8 -*-
"""中通在线客服自动发送助手：tkinter 界面 + Playwright 控制本机 Edge 浏览器。

使用步骤：
1. 点击“启动 Edge 并打开中通客服”，程序会自动从官网“智能客服”入口进入在线客服界面；
2. 首次使用若提示登录，请在该窗口人工登录（脚本不处理登录）；
3. 填写快递单号、选择/填写投诉原因，点击“开始 AI 对话”，之后与中通客服的
   多轮对话全部由 Dify 自动生成并发送。

AI 自动回复逻辑：
- 脚本先根据“快递单号 + 投诉原因”拼出开场诉求发给中通客服；
- 之后轮询消息区，检测到对方新消息就转发给 Dify（复用 dify_client.py），
  再把 AI 回复按 200 字分段发回去，实现多轮自动对话；
- Dify 地址与 API Key 内置在脚本中，不在界面显示；
- Dify 的 conversation_id 会保存到 zto_dify_session.json，重启后继续同一会话；
- 点击“新会话”会清空 conversation_id，下一轮从零开始。

登录状态除了保存在固定的 Edge 资料目录中，还会额外备份到本目录下的
zto_state.json（含会话 Cookie），即使 Edge 完全退出、资料目录被重置，
下次启动也会自动恢复，通常只需人工登录一次。
"""

import json
import os
import queue
import re
import subprocess
import sys
import threading
import time
import tkinter as tk
from tkinter import messagebox, scrolledtext, ttk

from playwright.sync_api import sync_playwright

SITE_URL = "https://kf.zto.com"
# 官网首页：客服界面需要从这里的“智能客服”入口进入（会带登录令牌打开）
PORTAL_URL = "https://www.zto.com/"
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
# 固定的浏览器资料目录：登录状态保存于此，脚本重启后仍然有效
PROFILE_DIR = os.path.join(BASE_DIR, "edge_profile_zto")
# 登录态备份文件：保存 Cookie（含会话 Cookie），用于跨重启恢复登录
STATE_FILE = os.path.join(BASE_DIR, "zto_state.json")
# 固定调试端口：用于发现并复用已在运行的 Edge 窗口
DEBUG_PORT = 9222
CDP_URL = "http://127.0.0.1:%d" % DEBUG_PORT

INPUT_SELECTOR = "#sendText"
SEND_SELECTOR = "#sendBtn"
# 中通输入框限制 200 字，AI 回复需要分段发送
SEND_LIMIT = 200
# Dify 会话与默认配置
DIFY_SESSION_FILE = os.path.join(BASE_DIR, "zto_dify_session.json")
# 每次调用 Dify 的明细日志，供 dify_log_server.py 的网页实时展示
DIFY_LOG_FILE = os.path.join(BASE_DIR, "dify_api_calls.jsonl")
DEFAULT_DIFY_URL = os.getenv("DIFY_BASE_URL", "http://localhost/v1")
DEFAULT_DIFY_KEY = os.getenv("DIFY_API_KEY", "")
# Dify 跑在 WSL 的 Docker 里：连不上时脚本自动拉起，并用常驻进程避免 WSL 空闲退出
WSL_DISTRO = "DifyUbuntu"
DIFY_COMPOSE_DIR = "/mnt/f/DockerSetup/dify/docker"
# 投诉原因预设项：界面可下拉选择，也可直接输入自定义内容
REASON_OPTIONS = (
    "快件长时间未派送",
    "显示签收但未收到（虚假签收）",
    "快件丢失",
    "快件破损",
    "物流轨迹长时间未更新",
    "需要修改收件地址",
    "派送员服务态度问题",
)


def find_edge_exe():
    """定位本机 Edge 可执行文件。"""
    candidates = [
        os.path.expandvars(r"%ProgramFiles(x86)%\Microsoft\Edge\Application\msedge.exe"),
        os.path.expandvars(r"%ProgramFiles%\Microsoft\Edge\Application\msedge.exe"),
        os.path.expandvars(r"%LocalAppData%\Microsoft\Edge\Application\msedge.exe"),
    ]
    for path in candidates:
        if os.path.isfile(path):
            return path
    try:
        import winreg

        key = r"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths\msedge.exe"
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, key) as handle:
            return winreg.QueryValue(handle, None)
    except Exception:
        return None


class ZtoBot(threading.Thread):
    """独立的 Playwright 线程：所有浏览器操作都在本线程内完成（sync API 要求）。"""

    def __init__(self, log_func):
        super().__init__(daemon=True)
        self.log = log_func
        self.cmds = queue.Queue()
        self.stop_flag = threading.Event()
        self.pw = None
        self.browser = None
        self.ctx = None
        self.page = None
        self.edge_proc = None
        self._dify_proc = None

    # ---------- 对外接口（GUI 线程调用） ----------
    def start_browser(self):
        self.cmds.put(("start",))

    def check_input(self):
        self.cmds.put(("check",))

    def close_browser(self):
        self.cmds.put(("close",))

    def ai_start(self, cfg):
        self.cmds.put(("ai", cfg))

    def ai_new_session(self):
        self.cmds.put(("ai_new",))

    def stop_send(self):
        self.stop_flag.set()

    def quit(self):
        self.stop_flag.set()
        self.cmds.put(("quit",))

    # ---------- 线程主体 ----------
    def run(self):
        while True:
            try:
                cmd = self.cmds.get(timeout=0.2)
            except queue.Empty:
                continue
            name = cmd[0]
            try:
                if name == "start":
                    self._start_browser()
                elif name == "check":
                    self._check_input()
                elif name == "close":
                    self._close_browser(force=True)
                elif name == "ai":
                    self._ai_loop(cmd[1] if len(cmd) > 1 else {})
                elif name == "ai_new":
                    self._ai_new_session()
                elif name == "quit":
                    break
            except Exception as exc:  # 任何异常都只写日志，不崩线程
                self.log(f"错误：{exc}")
        # 退出程序时不关闭 Edge，下次启动直接复用同一窗口，登录状态得以保留
        self._close_browser(force=False)

    # ---------- 具体动作 ----------
    def _connect_cdp(self, timeout=5):
        """尝试接管已在运行的 Edge（带固定调试端口），失败返回 None。"""
        deadline = time.time() + timeout
        while True:
            try:
                return self.pw.chromium.connect_over_cdp(CDP_URL, timeout=3000)
            except Exception:
                if time.time() >= deadline:
                    return None
                time.sleep(0.5)

    def _connection_alive(self):
        """校验 CDP 连接是否仍可用（用户手动关闭 Edge 后会失效）。"""
        if self.browser is None or self.ctx is None:
            return False
        try:
            if not self.browser.is_connected():
                return False
            self.ctx.pages
            return True
        except Exception:
            return False

    def _reset_connection(self):
        self.browser = None
        self.ctx = None
        self.page = None
        try:
            if self.pw is not None:
                self.pw.stop()
        except Exception:
            pass
        self.pw = None

    def _start_browser(self):
        if self.ctx is not None:
            if self._connection_alive():
                try:
                    self._goto_chat()
                    self.log("已复用正在运行的 Edge 窗口（登录状态保留），无需重复启动")
                    return
                except Exception as exc:
                    self.log(f"复用原有浏览器失败（{exc}），正在重新启动 ...")
            else:
                self.log("原有浏览器连接已断开，正在重新连接 ...")
            self._reset_connection()
        self.log("正在连接 / 启动本机 Edge 浏览器 ...")
        if self.pw is None:
            self.pw = sync_playwright().start()
        browser = self._connect_cdp(timeout=2)
        if browser is None:
            edge_exe = find_edge_exe()
            if not edge_exe:
                self.log("未找到本机 Edge 浏览器，请确认已安装 Microsoft Edge")
                return
            self.log("未发现已开启的 Edge，正在启动新窗口（首次需人工登录）...")
            try:
                self.edge_proc = subprocess.Popen(
                    [
                        edge_exe,
                        "--remote-debugging-port=%d" % DEBUG_PORT,
                        "--user-data-dir=%s" % PROFILE_DIR,
                        "--no-first-run",
                        "--no-default-browser-check",
                        "--start-maximized",
                        PORTAL_URL,
                    ]
                )
            except Exception as exc:
                self.log(f"启动 Edge 失败：{exc}")
                return
            browser = self._connect_cdp(timeout=25)
        if browser is None:
            self.log("连接 Edge 失败。若已有本工具打开的 Edge 窗口，请先关闭该窗口再重试")
            return
        self.browser = browser
        self.ctx = browser.contexts[0] if browser.contexts else browser.new_context()
        try:
            self._goto_chat()
        except Exception as exc:
            self.log(f"进入在线客服失败：{exc}，请关闭 Edge 后重新点击“启动”")

    def _find_chat_page(self):
        """在所有标签页里查找已经打开的在线客服界面（含 iframe）。"""
        try:
            pages = list(self.ctx.pages)
        except Exception:
            return None
        for page in reversed(pages):
            try:
                for frame in page.frames:
                    if frame.query_selector(INPUT_SELECTOR):
                        return page
            except Exception:
                continue
        return None

    def _portal_body(self, page):
        try:
            return page.inner_text("body")
        except Exception:
            return ""

    def _portal_logged_in(self, page):
        """已登录时右上角会显示脱敏手机号，如 187****3243。"""
        return bool(re.search(r"\d{3}\*{4}\d{4}", self._portal_body(page)))

    def _wait_login(self, portal, timeout=300):
        """未登录时自动点开登录入口，由人工完成登录，登录成功返回 True。"""
        if self._portal_logged_in(portal):
            return True
        self.log("检测到中通官网未登录，正在打开登录入口，请手动完成登录")
        try:
            portal.wait_for_selector("text=登录", timeout=15000)
        except Exception:
            pass
        if self._portal_logged_in(portal):
            return True
        clicked = False
        deadline_click = time.time() + 20
        while not clicked and time.time() < deadline_click:
            for selector in ("text=登录/注册", "text=登录", ".login-btn"):
                link = portal.locator(selector).first
                try:
                    if link.count() == 0:
                        continue
                except Exception:
                    continue
                try:
                    link.click(timeout=3000)
                    clicked = True
                except Exception:
                    try:
                        link.click(timeout=2000, force=True)
                        clicked = True
                    except Exception:
                        try:
                            link.evaluate("el => el.click()")
                            clicked = True
                        except Exception:
                            pass
                if clicked:
                    self.log("已打开登录窗口，请扫码或输入短信验证码登录")
                    break
            if not clicked:
                time.sleep(1)
        if not clicked:
            self.log("未找到登录按钮，请在浏览器中手动登录")
        self.log("登录成功后会自动进入在线客服，请稍候 ...")
        deadline = time.time() + timeout
        while time.time() < deadline:
            if self.stop_flag.is_set():
                return False
            if self._find_chat_page() is not None:
                return True
            if self._portal_logged_in(portal) or self._masked_phone_anywhere():
                self.log("登录成功，正在进入在线客服 ...")
                return True
            time.sleep(2)
        self.log("等待登录超时，请登录后重新点击“启动”")
        return False

    def _masked_phone_anywhere(self):
        """登录可能发生在其他标签页，检测任意页面上的脱敏手机号。"""
        try:
            pages = list(self.ctx.pages)
        except Exception:
            return False
        for page in pages:
            if page is None:
                continue
            try:
                if re.search(r"\d{3}\*{4}\d{4}", page.inner_text("body")):
                    return True
            except Exception:
                continue
        return False

    def _save_state(self):
        """把当前登录态（含会话 Cookie）备份到 zto_state.json。"""
        try:
            state = self.ctx.storage_state()
            with open(STATE_FILE, "w", encoding="utf-8") as f:
                json.dump(state, f, ensure_ascii=False)
            self.log("已保存登录状态，下次启动通常无需重新登录")
        except Exception as exc:
            self.log(f"保存登录状态失败：{exc}")

    def _restore_state(self):
        """用备份的 Cookie 恢复登录态。"""
        if not os.path.exists(STATE_FILE):
            return False
        try:
            with open(STATE_FILE, "r", encoding="utf-8") as f:
                state = json.load(f)
        except Exception:
            return False
        cookies = state.get("cookies") or []
        if not cookies:
            return False
        restored = False
        for cookie in cookies:
            try:
                self.ctx.add_cookies([cookie])
                restored = True
            except Exception:
                continue
        return restored

    def _goto_chat(self):
        """直接进入在线客服界面：已有则复用，没有则从官网“智能客服”入口进入。"""
        chat = self._find_chat_page()
        if chat is not None:
            self.page = chat
            try:
                chat.bring_to_front()
            except Exception:
                pass
            self.log("已进入在线客服界面，可直接开始发送")
            return

        self.log("正在打开中通官网并进入在线客服 ...")
        portal = None
        try:
            pages = list(self.ctx.pages)
        except Exception:
            pages = []
        for item in reversed(pages):
            try:
                if "www.zto.com" in item.url:
                    portal = item
                    break
            except Exception:
                continue
        created = portal is None
        if created:
            portal = self.ctx.new_page()
            try:
                portal.goto(PORTAL_URL, wait_until="domcontentloaded", timeout=60000)
            except Exception as exc:
                self.log(f"打开中通官网超时：{exc}")
        try:
            portal.bring_to_front()
        except Exception:
            pass

        if not self._portal_logged_in(portal):
            # 先尝试用上次备份的登录态自动恢复，避免重复登录
            if self._restore_state():
                try:
                    portal.goto(PORTAL_URL, wait_until="domcontentloaded", timeout=60000)
                    time.sleep(2)
                except Exception:
                    pass
                if self._portal_logged_in(portal):
                    self.log("已自动恢复上次的登录状态，无需重新登录")
            if not self._portal_logged_in(portal):
                if not self._wait_login(portal):
                    self.page = portal
                    return
                self._save_state()
                chat = self._find_chat_page()
                if chat is None:
                    # 登录后回到官网首页，确保能点到“在线客服”入口
                    try:
                        portal.goto(PORTAL_URL, wait_until="domcontentloaded", timeout=60000)
                        time.sleep(1.5)
                    except Exception:
                        pass

        if chat is None:
            chat = self._find_chat_page()
        if chat is None:
            candidates = [
                portal.locator(".bar-btn.online-service", has_text="在线客服").first,
                portal.locator("#onlineServiceIcon").first,
                portal.locator(".tabar-item", has_text="智能客服").first,
                portal.locator(".sash-link-item", has_text="智能客服").first,
            ]
            clicked = False
            for entry in candidates:
                try:
                    if entry.count() == 0:
                        continue
                    entry.scroll_into_view_if_needed(timeout=3000)
                except Exception:
                    pass
                try:
                    portal.locator(".bar-cont").first.hover(timeout=2000)
                except Exception:
                    pass
                try:
                    entry.click(timeout=8000)
                    clicked = True
                    break
                except Exception:
                    try:
                        entry.click(timeout=5000, force=True)
                        clicked = True
                        break
                    except Exception:
                        continue

            if clicked:
                deadline = time.time() + 25
                while time.time() < deadline:
                    chat = self._find_chat_page()
                    if chat is not None:
                        break
                    time.sleep(0.5)

        if chat is not None:
            self.page = chat
            try:
                chat.bring_to_front()
            except Exception:
                pass
            self.log("已进入在线客服界面，可直接开始发送")
            self._save_state()
            if created and chat is not portal:
                try:
                    portal.close()
                except Exception:
                    pass
        else:
            self.page = portal
            self.log("未能自动进入在线客服。请在打开的官网页面点击“在线客服”图标后再试")

    def _close_browser(self, force=True):
        """force=True 真正关闭 Edge；force=False 仅断开连接，Edge 保持打开以保留登录状态。"""
        if force:
            try:
                if self.browser is not None:
                    self.browser.close()
            except Exception:
                pass
            try:
                if self.edge_proc is not None and self.edge_proc.poll() is None:
                    self.edge_proc.terminate()
            except Exception:
                pass
            self.edge_proc = None
        self.browser = None
        self.ctx = None
        self.page = None
        try:
            if self.pw is not None:
                self.pw.stop()
        except Exception:
            pass
        self.pw = None

    def _find_input_frame(self, timeout=10):
        """客服窗口可能是新标签页 / 弹窗，输入框也可能在 iframe 中，逐个查。"""
        if self.ctx is None:
            return None, None
        deadline = time.time() + timeout
        while time.time() < deadline:
            try:
                pages = list(self.ctx.pages)
            except Exception:
                return None, None
            for page in reversed(pages):  # 新打开的页面优先
                try:
                    for frame in page.frames:
                        if frame.query_selector(INPUT_SELECTOR):
                            return page, frame
                except Exception:
                    continue
            time.sleep(0.5)
        return None, None

    def _check_input(self):
        page, frame = self._find_input_frame(timeout=8)
        if frame is None:
            self.log("未找到输入框，请确认已在浏览器中登录并进入人工客服会话")
        else:
            self.log(f"已找到输入框 {INPUT_SELECTOR}（页面：{page.url or '主页面'}）")

    def _send_once(self, text):
        page, frame = self._find_input_frame()
        if frame is None:
            self.log("未找到输入框 #sendText，本次跳过")
            return False
        try:
            page.bring_to_front()
        except Exception:
            pass
        textarea = frame.locator(INPUT_SELECTOR).first
        button = frame.locator(SEND_SELECTOR).first
        textarea.click()
        # 用真实键盘事件输入，确保页面（Vue）能感知内容变化并激活发送按钮
        textarea.fill("")
        textarea.press_sequentially(text, delay=10)
        time.sleep(0.3)
        button_class = (button.get_attribute("class") or "") if button.count() else ""
        try:
            if "not" in button_class:
                # 发送按钮仍为不可点状态时，改用回车发送
                textarea.press("Enter")
            else:
                button.click(timeout=3000)
        except Exception:
            try:
                textarea.press("Enter")
            except Exception as exc:
                self.log(f"发送失败：{exc}")
                return False
        time.sleep(0.3)
        try:
            left = textarea.input_value()
        except Exception:
            left = ""
        if left:
            self.log(f"已点击发送，但输入框仍有内容，请人工确认：{text}")
        else:
            self.log(f"已发送：{text}")
        return True

    # ---------- Dify AI 自动回复 ----------
    def _incoming_messages(self, frame):
        """读取当前会话里对方（中通客服/小通）发来的全部消息，按时间顺序。"""
        return frame.evaluate(
            """
            () => {
              const conts = document.querySelectorAll('.message-cont');
              const root = conts.length ? conts[conts.length - 1] : document;
              return Array.from(root.querySelectorAll('.message-box'))
                .filter(b => !b.classList.contains('right') && !b.classList.contains('time'))
                .map(b => {
                  const m = b.querySelector('.message');
                  return m ? (m.innerText || '').trim() : '';
                })
                .filter(t => t);
            }
            """
        )

    def _split_text(self, text, limit=SEND_LIMIT):
        """把回复拆成不超过 200 字的若干段，避开中通输入框长度限制。"""
        text = re.sub(r"\r\n?", "\n", text or "").strip()
        parts = []
        for para in text.split("\n"):
            para = para.strip()
            while len(para) > limit:
                window = para[:limit]
                cut = max(window.rfind("。"), window.rfind("；"), window.rfind("，"))
                if cut < limit // 3:
                    cut = limit - 1
                parts.append(para[: cut + 1].strip())
                para = para[cut + 1 :].lstrip()
            if para:
                parts.append(para)
        return [p for p in parts if p]

    def _load_conversation_id(self):
        try:
            with open(DIFY_SESSION_FILE, "r", encoding="utf-8") as f:
                return (json.load(f) or {}).get("conversation_id", "")
        except Exception:
            return ""

    def _save_conversation_id(self, conversation_id):
        try:
            with open(DIFY_SESSION_FILE, "w", encoding="utf-8") as f:
                json.dump(
                    {
                        "conversation_id": conversation_id,
                        "updated": time.strftime("%Y-%m-%d %H:%M:%S"),
                    },
                    f,
                    ensure_ascii=False,
                )
        except Exception as exc:
            self.log(f"保存 Dify 会话失败：{exc}")

    def _log_dify_call(self, kind, query, result=None, error=None):
        """把一次 Dify 调用写入 jsonl，供 dify_log_server.py 网页实时展示。"""
        record = {"ts": time.strftime("%Y-%m-%d %H:%M:%S"), "kind": kind, "query": query}
        if error is not None:
            record["error"] = str(error)
        if result is not None:
            usage = result.usage or {}
            record.update(
                {
                    "answer": result.answer,
                    "conversation_id": result.conversation_id,
                    "tokens": usage.get("total_tokens"),
                    "latency": usage.get("latency"),
                    "sources": [
                        {
                            "dataset": s.get("dataset"),
                            "document": s.get("document"),
                            "score": s.get("score"),
                        }
                        for s in (getattr(result, "sources", None) or [])
                    ],
                }
            )
        try:
            with open(DIFY_LOG_FILE, "a", encoding="utf-8") as f:
                f.write(json.dumps(record, ensure_ascii=False) + "\n")
        except Exception:
            pass

    def _ai_new_session(self):
        try:
            if os.path.exists(DIFY_SESSION_FILE):
                os.remove(DIFY_SESSION_FILE)
        except Exception as exc:
            self.log(f"清除 Dify 会话失败：{exc}")
            return
        self.log("已开启新的 Dify 会话，下一轮对话将从头开始")

    def _make_dify_client(self, cfg):
        root = os.path.dirname(BASE_DIR)
        if root not in sys.path:
            sys.path.insert(0, root)
        from dify_client import API_KEY as ENV_DIFY_KEY
        from dify_client import DifyClient

        return DifyClient(
            base_url=cfg.get("url") or DEFAULT_DIFY_URL,
            api_key=cfg.get("key") or DEFAULT_DIFY_KEY or ENV_DIFY_KEY,
            user=cfg.get("user") or "zto-agent",
        )

    def _probe_dify(self, client, timeout=5):
        """短超时探测 Dify 是否可用（端口没开时会立刻拒绝）。"""
        old = client.timeout
        client.timeout = timeout
        try:
            client.get_parameters()
            return True
        except Exception:
            return False
        finally:
            client.timeout = old

    def _keep_wsl_alive(self):
        """在 WSL 里开一个常驻会话：启动 Dify 容器后保持不退出，避免 WSL 空闲被回收。"""
        if self._dify_proc is not None and self._dify_proc.poll() is None:
            return True
        try:
            self._dify_proc = subprocess.Popen(
                [
                    "wsl.exe",
                    "-d",
                    WSL_DISTRO,
                    "-e",
                    "bash",
                    "-lc",
                    "cd %s && docker compose up -d && exec sleep infinity"
                    % DIFY_COMPOSE_DIR,
                ],
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            return True
        except Exception as exc:
            self.log(f"启动 Dify 会话失败：{exc}")
            return False

    def _ensure_dify(self, client, timeout=300):
        """确保 Dify 可用：未运行则自动拉起容器并等待就绪。"""
        if not self._probe_dify(client):
            self.log("Dify 未运行，正在自动启动（首次约需 1~3 分钟）...")
        start = time.time()
        if not self._keep_wsl_alive():
            return False
        last_report = 0
        while time.time() - start < timeout and not self.stop_flag.is_set():
            if self._probe_dify(client):
                waited = int(time.time() - start)
                if waited >= 10:
                    self.log(f"Dify 已就绪（等待 {waited} 秒）")
                return True
            waited = int(time.time() - start)
            if waited - last_report >= 30:
                self.log(f"等待 Dify 启动中… 已等待 {waited} 秒")
                last_report = waited
            time.sleep(5)
        if self.stop_flag.is_set():
            return False
        self.log("Dify 启动超时，请检查 Docker / Dify 容器状态后重试")
        return False

    def _ai_loop(self, cfg):
        self.stop_flag.clear()
        if self.ctx is None:
            self.log("请先点击“启动 Edge 并打开中通客服”")
            return
        try:
            client = self._make_dify_client(cfg)
        except Exception as exc:
            self.log(f"加载 Dify 客户端失败（需要同目录上层的 dify_client.py）：{exc}")
            return
        if not self._ensure_dify(client):
            return
        page, frame = self._find_input_frame(timeout=8)
        if frame is None:
            self.log("未找到客服输入框，请确认已进入在线客服会话")
            return

        poll = max(1.0, float(cfg.get("poll") or 3))
        max_rounds = int(cfg.get("rounds") or 0)
        opener = (cfg.get("opener") or "").strip()
        number = (cfg.get("number") or "").strip()
        reason = (cfg.get("reason") or "").strip()
        conversation_id = self._load_conversation_id()
        if conversation_id:
            self.log(f"沿用上次的 Dify 会话：{conversation_id[:8]}…")

        try:
            baseline = len(self._incoming_messages(frame))
        except Exception as exc:
            self.log(f"读取消息列表失败：{exc}")
            return

        if opener or number:
            # 首轮先让 Dify 把“单号 + 问题”改写成普通用户的口语表达
            first_text = ""
            if number:
                first_prompt = (
                    "我是中通的寄件客户，需要找在线客服处理问题。"
                    "请把下面的信息改写成普通人在线咨询客服时的一句话，"
                    "要口语化、自然、有礼貌，必须带上快递单号，"
                    "只输出这句话，不要解释、不要分点、不要加引号："
                    "快递单号 %s，问题：%s" % (number, reason or "快递异常")
                )
                self.log(f"正在让 Dify 优化首轮诉求（单号 {number}，原因 {reason}）...")
                try:
                    r0 = client.chat(first_prompt, conversation_id=conversation_id)
                    if r0.conversation_id:
                        conversation_id = r0.conversation_id
                        self._save_conversation_id(conversation_id)
                    first_text = (r0.answer or "").strip().strip("\"“”'")
                    self._log_dify_call("首轮改写", first_prompt, result=r0)
                except Exception as exc:
                    self.log(f"Dify 优化首轮诉求失败：{exc}")
                    self._log_dify_call("首轮改写", first_prompt, error=exc)
            if not first_text:
                first_text = opener or (
                    "你好，我的快递单号%s，%s，麻烦帮我核实处理一下。" % (number, reason or "快递异常")
                )
            self.log(f"首轮消息：{first_text[:100]}")
            for chunk in self._split_text(first_text):
                if not self._send_once(chunk):
                    self.log("首轮消息发送失败，AI 对话未启动")
                    return
                time.sleep(1.0)
            try:
                baseline = len(self._incoming_messages(frame))
            except Exception:
                pass

        rounds = 0
        self.log(
            f"AI 自动回复已启动（每 {poll:g} 秒检查一次，最大轮数 {max_rounds or '无限'}）"
        )
        while not self.stop_flag.is_set():
            try:
                texts = self._incoming_messages(frame)
            except Exception:
                # 页面跳转/刷新后重新定位客服窗口
                page, frame = self._find_input_frame(timeout=5)
                if frame is None:
                    self.log("客服页面已关闭或跳转，AI 自动回复停止")
                    return
                self.stop_flag.wait(poll)
                continue
            if len(texts) > baseline:
                time.sleep(1.0)  # 等对方消息输出完整
                try:
                    fresh = self._incoming_messages(frame)
                except Exception:
                    fresh = texts
                new_items = fresh[baseline:]
                baseline = len(fresh)
                query = "\n".join(t for t in new_items if t).strip()
                if not query:
                    self.stop_flag.wait(poll)
                    continue
                self.log(f"对方：{query[:120]}{'…' if len(query) > 120 else ''}")
                if number:
                    ask = (
                        "当前投诉的快递单号：%s，快递公司：中通。客服刚刚回复：%s\n"
                        "请直接给出我作为客户接下来要对客服说的一句话（自然口语，"
                        "不要反问，不要再要单号，不要解释），200 字以内。"
                        % (number, query)
                    )
                else:
                    ask = (
                        "客服刚刚回复：%s\n请直接给出我作为客户接下来要对客服说的一句话"
                        "（自然口语，不要反问，不要解释），200 字以内。" % query
                    )
                try:
                    result = client.chat(ask, conversation_id=conversation_id)
                except Exception as exc:
                    self.log(f"调用 Dify 失败：{exc}")
                    self._log_dify_call("对话回复", ask, error=exc)
                    self.stop_flag.wait(poll)
                    continue
                self._log_dify_call("对话回复", ask, result=result)
                if result.conversation_id:
                    conversation_id = result.conversation_id
                    self._save_conversation_id(conversation_id)
                answer = result.answer
                if not answer:
                    self.log("Dify 返回内容为空，本轮跳过")
                    self.stop_flag.wait(poll)
                    continue
                if getattr(result, "sources", None):
                    for src in result.sources[:3]:
                        score = src.get("score")
                        score_txt = (
                            "%.2f" % score if isinstance(score, (int, float)) else "-"
                        )
                        self.log(
                            "参考来源：%s / %s（相似度 %s）"
                            % (
                                src.get("dataset") or "知识库",
                                src.get("document") or "-",
                                score_txt,
                            )
                        )
                else:
                    self.log("参考来源：无（本轮未命中知识库）")
                self.log(f"AI：{answer[:150]}{'…' if len(answer) > 150 else ''}")
                for chunk in self._split_text(answer):
                    if self.stop_flag.is_set():
                        break
                    if not self._send_once(chunk):
                        self.log("AI 回复发送失败，已停止")
                        return
                    time.sleep(1.2)
                rounds += 1
                if max_rounds and rounds >= max_rounds:
                    self.log(f"已达到最大轮数 {max_rounds}，AI 自动回复结束")
                    break
            self.stop_flag.wait(poll)
        self.log("AI 自动回复已停止")


class App(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title("中通客服自动发送助手")
        self.geometry("800x780")
        self.minsize(720, 680)
        self.log_queue = queue.Queue()
        self.bot = ZtoBot(self._log_from_thread)
        self.bot.start()

        self._build_ui()
        self.after(100, self._drain_log)
        self.protocol("WM_DELETE_WINDOW", self._on_close)

    def _build_ui(self):
        style = ttk.Style(self)
        try:
            style.theme_use("vista")
        except tk.TclError:
            pass
        default_font = ("Microsoft YaHei UI", 10)
        self.option_add("*Font", default_font)

        # 浏览器控制区
        browser_frame = ttk.LabelFrame(self, text=" 浏览器 ")
        browser_frame.pack(fill="x", padx=10, pady=(10, 6))
        ttk.Button(
            browser_frame, text="启动 Edge 并打开中通客服", command=self.bot.start_browser
        ).pack(side="left", padx=6, pady=8)
        ttk.Button(browser_frame, text="检测发送框", command=self.bot.check_input).pack(
            side="left", padx=6, pady=8
        )
        ttk.Button(browser_frame, text="关闭浏览器", command=self.bot.close_browser).pack(
            side="left", padx=6, pady=8
        )

        # AI 投诉对话（Dify 地址与密钥内置，不在界面显示）
        ai_frame = ttk.LabelFrame(self, text=" AI 投诉对话 ")
        ai_frame.pack(fill="x", padx=10, pady=6)

        ai_line1 = ttk.Frame(ai_frame)
        ai_line1.pack(fill="x", padx=6, pady=(10, 4))
        ttk.Label(ai_line1, text="快递单号：").pack(side="left")
        self.tracking_var = tk.StringVar()
        ttk.Entry(ai_line1, textvariable=self.tracking_var, width=20).pack(side="left")
        ttk.Label(ai_line1, text="  投诉原因：").pack(side="left")
        self.reason_var = tk.StringVar()
        ttk.Combobox(
            ai_line1,
            textvariable=self.reason_var,
            width=30,
            values=REASON_OPTIONS,
            state="normal",
        ).pack(side="left")
        ttk.Label(ai_line1, text="（可下拉，也可直接输入）", foreground="gray").pack(
            side="left", padx=6
        )

        ai_line2 = ttk.Frame(ai_frame)
        ai_line2.pack(fill="x", padx=6, pady=4)
        ttk.Label(ai_line2, text="检查间隔(秒)：").pack(side="left")
        self.ai_poll_var = tk.StringVar(value="3")
        ttk.Spinbox(ai_line2, from_=1, to=60, width=5, textvariable=self.ai_poll_var).pack(
            side="left"
        )
        ttk.Label(ai_line2, text="  最大轮数(0=无限)：").pack(side="left")
        self.ai_rounds_var = tk.StringVar(value="0")
        ttk.Spinbox(ai_line2, from_=0, to=999, width=5, textvariable=self.ai_rounds_var).pack(
            side="left"
        )
        ttk.Label(
            ai_line2, text="  每一轮：抓取客服回复 → Dify 处理 → 发回客服", foreground="gray"
        ).pack(side="left", padx=6)

        ai_line3 = ttk.Frame(ai_frame)
        ai_line3.pack(fill="x", padx=6, pady=(4, 10))
        ttk.Button(ai_line3, text="开始 AI 对话", command=self._start_ai).pack(
            side="left", padx=(0, 6)
        )
        ttk.Button(ai_line3, text="停止", command=self._stop_send).pack(side="left", padx=6)
        ttk.Button(ai_line3, text="新会话", command=self._new_ai_session).pack(
            side="left", padx=6
        )

        # 日志区
        log_frame = ttk.LabelFrame(self, text=" 运行日志 ")
        log_frame.pack(fill="both", expand=True, padx=10, pady=(6, 10))
        self.log_text = scrolledtext.ScrolledText(log_frame, height=12, state="disabled")
        self.log_text.pack(fill="both", expand=True, padx=6, pady=6)

    # ---------- 日志 ----------
    def _log_from_thread(self, msg):
        self.log_queue.put(msg)

    def _log(self, msg):
        stamp = time.strftime("%H:%M:%S")
        self.log_text.configure(state="normal")
        self.log_text.insert("end", f"[{stamp}] {msg}\n")
        self.log_text.see("end")
        self.log_text.configure(state="disabled")

    def _drain_log(self):
        while True:
            try:
                self._log(self.log_queue.get_nowait())
            except queue.Empty:
                break
        self.after(100, self._drain_log)

    # ---------- 运行控制 ----------
    def _stop_send(self):
        self.bot.stop_send()

    # ---------- AI 自动回复控制 ----------
    def _start_ai(self):
        number = self.tracking_var.get().strip()
        reason = self.reason_var.get().strip()
        if not number:
            messagebox.showwarning("提示", "请先填写快递单号")
            return
        if not reason:
            messagebox.showwarning("提示", "请选择或填写投诉原因")
            return
        if not re.fullmatch(r"\d{12,15}", number):
            if not messagebox.askyesno(
                "确认", "中通运单号通常为 12/14/15 位数字，仍按“%s”发送吗？" % number
            ):
                return
        try:
            poll = float(self.ai_poll_var.get())
            if poll < 1:
                raise ValueError
        except ValueError:
            messagebox.showwarning("提示", "检查间隔必须是不小于 1 的数字")
            return
        try:
            rounds = int(self.ai_rounds_var.get())
            if rounds < 0:
                raise ValueError
        except ValueError:
            messagebox.showwarning("提示", "最大轮数必须是不小于 0 的整数")
            return
        opener = "快递单号：%s，投诉原因：%s。请协助核实处理。" % (number, reason)
        self.bot.ai_start(
            {
                "poll": poll,
                "rounds": rounds,
                "number": number,
                "reason": reason,
                "opener": opener,
            }
        )

    def _new_ai_session(self):
        self.bot.ai_new_session()

    def _on_close(self):
        self.bot.quit()
        self.after(300, self.destroy)


if __name__ == "__main__":
    App().mainloop()
