# -*- coding: utf-8 -*-
"""Dify 对话应用 API 客户端（零第三方依赖，直接用标准库）。

默认连接本机 Dify 的“电商投诉Agent”，配置从环境变量或同目录 `.env` 读取：
    DIFY_BASE_URL   默认 http://localhost/v1
    DIFY_API_KEY    应用密钥（必填，格式 app-xxxx）
    DIFY_USER       默认 after-sale-001

代码里使用：
    from dify_client import DifyClient

    client = DifyClient()
    r = client.chat("中通 78123456789 三天没派送")
    print(r.answer)
    # 多轮对话，把上一轮的 conversation_id 传回去
    r2 = client.chat("客服说放驿站了", conversation_id=r.conversation_id)

命令行使用：
    python dify_client.py "中通 78123456789 三天没派送"
    python dify_client.py --stream "极兔快递客服电话多少"
    python dify_client.py --interactive
"""

import argparse
import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field

def _load_env_file(path):
    """读取同目录 .env（KEY=VALUE），不覆盖已存在的环境变量。"""
    if not os.path.exists(path):
        return
    with open(path, encoding="utf-8") as fp:
        for line in fp:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            os.environ.setdefault(key.strip(), value.strip().strip("'\""))


_load_env_file(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env"))

BASE_URL = os.getenv("DIFY_BASE_URL", "http://localhost/v1")
API_KEY = os.getenv("DIFY_API_KEY", "")
DEFAULT_USER = os.getenv("DIFY_USER", "after-sale-001")

# deepseek 推理模型的思维链会混在正文里，调用前统一剥掉
_THINK_RE = re.compile(r"<think>[\s\S]*?</think>|<think>[\s\S]*$", re.I)


class DifyError(RuntimeError):
    """接口返回非 2xx 或网络异常。"""

    def __init__(self, status, body):
        self.status = status
        self.body = body
        super().__init__(f"Dify API 调用失败：HTTP {status} {str(body)[:300]}")


@dataclass
class ChatResult:
    answer: str
    conversation_id: str
    message_id: str
    task_id: str = ""
    usage: dict = field(default_factory=dict)
    sources: list = field(default_factory=list)
    raw: dict = field(default_factory=dict)


def _parse_sources(metadata):
    """从响应 metadata 中提取知识库引用来源。"""
    sources = []
    for item in (metadata or {}).get("retriever_resources") or []:
        sources.append(
            {
                "dataset": item.get("dataset_name", ""),
                "document": item.get("document_name", ""),
                "score": item.get("score"),
                "segment": (item.get("content") or "").strip()[:80],
            }
        )
    return sources


def strip_think(text):
    """去掉 <think>...</think> 推理片段。"""
    return _THINK_RE.sub("", text or "").strip()


class DifyClient:
    def __init__(self, base_url=BASE_URL, api_key=API_KEY, user=DEFAULT_USER, timeout=120):
        if not api_key:
            raise DifyError(
                -1, "缺少 DIFY_API_KEY：请在环境变量或同目录 .env 中配置应用密钥（app-xxxx）"
            )
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.user = user
        self.timeout = timeout
        self.last_result = None

    # ---------- 基础请求 ----------
    def _open(self, path, payload=None, method=None):
        data = None
        headers = {"Authorization": "Bearer " + self.api_key}
        if payload is not None:
            data = json.dumps(payload).encode("utf-8")
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(
            self.base_url + path,
            data=data,
            headers=headers,
            method=method or ("POST" if data is not None else "GET"),
        )
        return urllib.request.urlopen(req, timeout=self.timeout)

    def _request(self, path, payload=None, method=None):
        try:
            with self._open(path, payload, method) as resp:
                body = resp.read().decode("utf-8")
                return resp.status, json.loads(body) if body else {}
        except urllib.error.HTTPError as exc:
            raise DifyError(exc.code, exc.read().decode("utf-8", "replace")) from None
        except urllib.error.URLError as exc:
            raise DifyError(-1, str(exc.reason)) from None

    # ---------- 能力接口 ----------
    def get_parameters(self):
        """查询应用参数：开场白、建议问题、输入变量、文件上传配置等。"""
        return self._request("/parameters")[1]

    def chat(self, query, conversation_id="", inputs=None, user=None):
        """一次性返回（blocking 模式）。"""
        payload = {
            "inputs": inputs or {},
            "query": query,
            "response_mode": "blocking",
            "conversation_id": conversation_id or "",
            "user": user or self.user,
        }
        _, data = self._request("/chat-messages", payload)
        meta = data.get("metadata", {}) or {}
        return ChatResult(
            answer=strip_think(data.get("answer", "")),
            conversation_id=data.get("conversation_id", ""),
            message_id=data.get("message_id", ""),
            task_id=data.get("task_id", ""),
            usage=meta.get("usage", {}) or {},
            sources=_parse_sources(meta),
            raw=data,
        )

    def chat_stream(self, query, conversation_id="", inputs=None, user=None):
        """流式返回，逐段 yield 文本；完整结果在迭代结束后从 self.last_result 取。"""
        payload = {
            "inputs": inputs or {},
            "query": query,
            "response_mode": "streaming",
            "conversation_id": conversation_id or "",
            "user": user or self.user,
        }
        chunks = []
        end_event = {}
        task_id = ""
        pending = ""          # 尚未判断完是否属于思维链的文本
        thinking_done = False  # 是否已跳过 <think> 段
        try:
            with self._open("/chat-messages", payload) as resp:
                for raw_line in resp:
                    line = raw_line.decode("utf-8", "replace").strip()
                    if not line.startswith("data:"):
                        continue
                    data_str = line[5:].strip()
                    if data_str == "[DONE]":
                        break
                    event = json.loads(data_str)
                    name = event.get("event")
                    if name in ("message", "agent_message"):
                        task_id = event.get("task_id", task_id)
                        piece = event.get("answer", "")
                        if not piece:
                            continue
                        chunks.append(piece)
                        if thinking_done:
                            yield piece
                            continue
                        pending += piece
                        head = pending.lstrip()
                        if "</think>" in pending:
                            rest = pending.split("</think>", 1)[1]
                            pending = ""
                            thinking_done = True
                            if rest:
                                yield rest
                        elif not head:
                            continue
                        elif head.startswith("<think") or "<think>".startswith(head):
                            # 仍在思维链中，或只收到半个 "<think" 标签
                            if len(pending) > 50000:
                                thinking_done = True
                                yield pending
                                pending = ""
                        else:
                            thinking_done = True
                            yield pending
                            pending = ""
                    elif name == "message_end":
                        end_event = event
                    elif name == "error":
                        raise DifyError(event.get("status", 500), json.dumps(event, ensure_ascii=False))
        except urllib.error.HTTPError as exc:
            raise DifyError(exc.code, exc.read().decode("utf-8", "replace")) from None
        except urllib.error.URLError as exc:
            raise DifyError(-1, str(exc.reason)) from None

        full = "".join(chunks)
        meta = end_event.get("metadata", {}) or {}
        self.last_result = ChatResult(
            answer=strip_think(full),
            conversation_id=end_event.get("conversation_id", conversation_id),
            message_id=end_event.get("id", ""),
            task_id=task_id,
            usage=meta.get("usage", {}) or {},
            sources=_parse_sources(meta),
            raw=end_event,
        )
        return self.last_result

    def stop(self, task_id, user=None):
        """停止正在流式生成的消息。"""
        return self._request(
            "/chat-messages/%s/stop" % task_id, {"user": user or self.user}
        )[1]

    def feedback(self, message_id, rating="like", content="", user=None):
        """对某条回复点赞/点踩：rating 取 like / dislike。"""
        return self._request(
            "/messages/%s/feedbacks" % message_id,
            {"rating": rating, "content": content, "user": user or self.user},
        )[1]

    def list_conversations(self, user=None, limit=20):
        query = urllib.parse.urlencode({"user": user or self.user, "limit": limit})
        return self._request("/conversations?" + query)[1]

    def get_messages(self, conversation_id, user=None, limit=20):
        query = urllib.parse.urlencode(
            {"conversation_id": conversation_id, "user": user or self.user, "limit": limit}
        )
        return self._request("/messages?" + query)[1]


def _run_cli():
    parser = argparse.ArgumentParser(description="Dify 对话应用命令行客户端")
    parser.add_argument("query", nargs="?", help="要发送的问题")
    parser.add_argument("--stream", action="store_true", help="流式输出")
    parser.add_argument("--interactive", action="store_true", help="多轮交互模式")
    args = parser.parse_args()

    client = DifyClient()

    if args.interactive:
        conversation_id = ""
        print("多轮对话模式，输入 exit 退出。")
        while True:
            try:
                text = input("你：").strip()
            except (EOFError, KeyboardInterrupt):
                break
            if not text or text.lower() in ("exit", "quit"):
                break
            try:
                r = client.chat(text, conversation_id=conversation_id)
            except DifyError as exc:
                print("错误：", exc)
                continue
            conversation_id = r.conversation_id
            print("助手：", r.answer, "\n")
        return

    if not args.query:
        parser.print_help()
        return

    try:
        if args.stream:
            for piece in client.chat_stream(args.query):
                sys.stdout.write(piece)
                sys.stdout.flush()
            sys.stdout.write("\n")
            if client.last_result:
                print("[conversation_id]", client.last_result.conversation_id)
        else:
            r = client.chat(args.query)
            print(r.answer)
            print("[conversation_id]", r.conversation_id)
            print("[tokens]", r.usage.get("total_tokens"), "[latency]", r.usage.get("latency"))
    except DifyError as exc:
        print("错误：", exc)


if __name__ == "__main__":
    _run_cli()
