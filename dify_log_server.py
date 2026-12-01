# -*- coding: utf-8 -*-
"""Dify 调用日志页面：Flask + SSE。

用法：
    python dify_log_server.py
    浏览器打开 http://127.0.0.1:5050

包含两个视图：
1. 实时调用：读取 default/dify_api_calls.jsonl，SSE 实时推送中通脚本的每次调用；
2. Dify 历史记录：直接查询 Dify 的 PostgreSQL，展示应用全部历史消息（可分页、搜索）。
"""

import json
import os
import subprocess
import time

from flask import Flask, Response, jsonify, render_template_string, request

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
LOG_PATH = os.path.join(BASE_DIR, "default", "dify_api_calls.jsonl")

# Dify 数据库位于 WSL 的 Docker 中，通过 wsl + docker exec + psql 读取
WSL_DISTRO = os.getenv("DIFY_WSL_DISTRO", "DifyUbuntu")
DIFY_DB_CONTAINER = os.getenv("DIFY_DB_CONTAINER", "docker-db_postgres-1")
DIFY_DB_NAME = os.getenv("DIFY_DB_NAME", "dify")
DIFY_APP_ID = os.getenv("DIFY_APP_ID", "effb57f5-94c1-46ad-8bda-728c8ff4a48e")

app = Flask(__name__)

PAGE = r"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<title>Dify 调用日志</title>
<style>
  * { box-sizing: border-box; }
  body { margin: 0; background: #0f1115; color: #e6e8ee;
         font-family: "Microsoft YaHei UI", -apple-system, Segoe UI, sans-serif; }
  header { position: sticky; top: 0; z-index: 9; background: #161a22;
           border-bottom: 1px solid #262b36; padding: 12px 20px; }
  .row { display: flex; align-items: center; gap: 14px; flex-wrap: wrap; min-height: 30px; }
  .row + .row { margin-top: 10px; }
  h1 { font-size: 17px; margin: 0 6px 0 0; font-weight: 600; }
  .tabs { display: flex; gap: 4px; background: #10141b; border: 1px solid #262b36;
          border-radius: 7px; padding: 3px; }
  .tab { background: transparent; border: none; color: #9aa4b5; padding: 5px 14px;
         border-radius: 5px; cursor: pointer; font-size: 13px; }
  .tab.active { background: #22314a; color: #cfe2ff; }
  .dot { width: 9px; height: 9px; border-radius: 50%; background: #f05a5a; display: inline-block; }
  .dot.on { background: #35c07a; }
  .stat { color: #8f98a8; font-size: 13px; }
  .stat b { color: #e6e8ee; font-weight: 600; }
  button { background: #222835; color: #d7dbe4; border: 1px solid #333a49;
           border-radius: 6px; padding: 5px 12px; cursor: pointer; font-size: 13px; }
  button:hover { background: #2b3444; }
  button:disabled { opacity: .45; cursor: default; }
  input { background: #10141b; color: #e6e8ee; border: 1px solid #333a49;
          border-radius: 6px; padding: 6px 10px; width: 220px; font-size: 13px; }
  main { max-width: 1080px; margin: 0 auto; padding: 16px 20px 60px; }
  .card { background: #161a22; border: 1px solid #242a36; border-left: 3px solid #3d7dd6;
          border-radius: 8px; padding: 12px 14px; margin-bottom: 10px; }
  .card.err { border-left-color: #d64d4d; }
  .card.his { border-left-color: #3fb98a; }
  .meta { display: flex; gap: 12px; font-size: 12px; color: #8f98a8; margin-bottom: 6px;
          flex-wrap: wrap; }
  .kind { color: #7fb3ff; background: #14243c; border-radius: 4px; padding: 1px 7px; }
  .kind.his { color: #7fdcb4; background: #14332a; }
  .q, .a, .src { font-size: 13.5px; line-height: 1.65; margin: 4px 0; white-space: pre-wrap;
                 word-break: break-word; }
  .q::before { content: "请求  "; color: #8f98a8; }
  .a::before { content: "回答  "; color: #8f98a8; }
  .a { color: #d9e6d9; }
  .src { color: #93a3b8; font-size: 12.5px; }
  .src::before { content: "来源  "; color: #6f7a8c; }
  .err-text { color: #ff8f8f; }
  .empty { color: #6f7a8c; text-align: center; padding: 60px 0; font-size: 14px; }
  .hidden { display: none !important; }
</style>
</head>
<body>
<header>
  <div class="row">
    <h1>Dify 调用日志</h1>
    <div class="tabs">
      <button class="tab active" id="tab-rt">实时调用</button>
      <button class="tab" id="tab-his">Dify 历史记录</button>
    </div>
    <span class="dot rt-only" id="dot"></span><span class="stat rt-only" id="status">连接中…</span>
    <span class="stat rt-only">调用 <b id="calls">0</b> 次</span>
    <span class="stat rt-only">Token <b id="tokens">0</b></span>
    <span style="flex:1"></span>
    <input id="filter" class="rt-only" placeholder="过滤关键词…">
    <button id="pause" class="rt-only">暂停</button>
    <button id="clear" class="rt-only">清屏</button>
  </div>
  <div class="row his-only hidden" id="his-toolbar">
    <input id="hkw" placeholder="搜索提问 / 回答关键词…">
    <button id="hsearch">查询</button>
    <span class="stat">共 <b id="htotal">0</b> 条</span>
    <button id="hprev">上一页</button>
    <span class="stat" id="hpage">1 / 1</span>
    <button id="hnext">下一页</button>
    <span class="stat" id="hmsg"></span>
  </div>
</header>
<main>
  <div id="rt-list"><div class="empty" id="rt-empty">等待 Dify 调用…（在脚本里点“开始 AI 对话”）</div></div>
  <div id="his-list" class="hidden"><div class="empty" id="his-empty">正在加载 Dify 历史记录…</div></div>
</main>
<script>
const rtList = document.getElementById('rt-list');
const hisList = document.getElementById('his-list');
const dot = document.getElementById('dot');
const statusEl = document.getElementById('status');
const callsEl = document.getElementById('calls');
const tokensEl = document.getElementById('tokens');
const filterEl = document.getElementById('filter');
let paused = false, calls = 0, tokens = 0, keyword = '', mode = 'rt';
let hisPage = 1, hisLimit = 20, hisTotal = 0, hisKeyword = '', hisLoading = false;

function el(tag, cls, text) {
  const n = document.createElement(tag);
  if (cls) n.className = cls;
  if (text !== undefined) n.textContent = text;
  return n;
}

/* ---------- 实时调用 ---------- */
function renderRealtime(item) {
  const empty = document.getElementById('rt-empty');
  if (empty) empty.remove();
  const card = el('div', item.error ? 'card err' : 'card');
  const meta = el('div', 'meta');
  meta.appendChild(el('span', 'kind', item.kind || '调用'));
  meta.appendChild(el('span', '', item.ts || ''));
  if (item.tokens !== undefined && item.tokens !== null) {
    meta.appendChild(el('span', '', 'token ' + item.tokens));
  }
  if (item.latency !== undefined && item.latency !== null) {
    meta.appendChild(el('span', '', Number(item.latency).toFixed(2) + 's'));
  }
  card.appendChild(meta);
  card.appendChild(el('div', 'q', item.query || ''));
  if (item.error) {
    card.appendChild(el('div', 'a err-text', '调用失败：' + item.error));
  } else {
    card.appendChild(el('div', 'a', item.answer || ''));
  }
  const sources = (item.sources || []).slice(0, 3).map(s => {
    const score = (typeof s.score === 'number') ? '（' + s.score.toFixed(2) + '）' : '';
    return (s.document || s.dataset || '知识库') + score;
  });
  if (sources.length) card.appendChild(el('div', 'src', sources.join('；')));
  card.dataset.text = (item.query || '') + (item.answer || '');
  if (keyword && card.dataset.text.indexOf(keyword) < 0) card.style.display = 'none';
  rtList.insertBefore(card, rtList.firstChild);
  while (rtList.children.length > 300) rtList.removeChild(rtList.lastChild);
}

const es = new EventSource('/stream');
es.onopen = () => { dot.classList.add('on'); statusEl.textContent = '已连接'; };
es.onerror = () => { dot.classList.remove('on'); statusEl.textContent = '连接断开，重试中…'; };
es.onmessage = (e) => {
  const item = JSON.parse(e.data);
  calls += 1;
  tokens += (item.tokens || 0);
  callsEl.textContent = calls;
  tokensEl.textContent = tokens;
  if (!paused) renderRealtime(item);
};

document.getElementById('pause').onclick = (e) => {
  paused = !paused;
  e.target.textContent = paused ? '继续' : '暂停';
};
document.getElementById('clear').onclick = () => {
  rtList.innerHTML = '';
  rtList.appendChild(el('div', 'empty', '已清屏，等待新的调用…'));
};
filterEl.oninput = () => {
  keyword = filterEl.value.trim();
  for (const card of rtList.children) {
    card.style.display = (!keyword || (card.dataset.text || '').indexOf(keyword) >= 0) ? '' : 'none';
  }
};

/* ---------- Dify 历史记录 ---------- */
function renderHistory(item) {
  const isErr = (item.status || '').toLowerCase() === 'error';
  const card = el('div', 'card his' + (isErr ? ' err' : ''));
  const meta = el('div', 'meta');
  meta.appendChild(el('span', 'kind his', isErr ? '失败' : '成功'));
  meta.appendChild(el('span', '', (item.created_at || '').replace('T', ' ').slice(0, 19)));
  const pt = item.message_tokens || 0, ct = item.answer_tokens || 0;
  if (pt || ct) meta.appendChild(el('span', '', 'token ' + (pt + ct)));
  if (item.provider_response_latency !== null && item.provider_response_latency !== undefined) {
    meta.appendChild(el('span', '', Number(item.provider_response_latency).toFixed(2) + 's'));
  }
  if (item.from_source) meta.appendChild(el('span', '', '来源 ' + item.from_source));
  card.appendChild(meta);
  card.appendChild(el('div', 'q', item.query || ''));
  if (isErr) {
    card.appendChild(el('div', 'a err-text', '调用失败：' + (item.error || '未知错误')));
  } else {
    card.appendChild(el('div', 'a', item.answer || ''));
  }
  card.dataset.text = ((item.query || '') + (item.answer || '')).toLowerCase();
  return card;
}

function updateHisPager() {
  const pages = Math.max(1, Math.ceil(hisTotal / hisLimit));
  if (hisPage > pages) hisPage = pages;
  document.getElementById('hpage').textContent = hisPage + ' / ' + pages;
  document.getElementById('htotal').textContent = hisTotal;
  document.getElementById('hprev').disabled = hisPage <= 1;
  document.getElementById('hnext').disabled = hisPage >= pages;
}

async function loadHistory() {
  if (hisLoading) return;
  hisLoading = true;
  const msg = document.getElementById('hmsg');
  msg.textContent = '加载中…';
  try {
    const url = '/api/history?page=' + hisPage + '&limit=' + hisLimit
              + '&keyword=' + encodeURIComponent(hisKeyword);
    const resp = await fetch(url);
    const data = await resp.json();
    hisList.innerHTML = '';
    if (!data.ok) {
      hisList.appendChild(el('div', 'empty', '读取失败：' + (data.error || '未知错误')));
      msg.textContent = '';
      return;
    }
    hisTotal = data.total || 0;
    const items = data.items || [];
    if (!items.length) {
      hisList.appendChild(el('div', 'empty', hisKeyword ? '没有匹配的记录' : '暂无历史记录'));
    } else {
      for (const item of items) hisList.appendChild(renderHistory(item));
    }
    msg.textContent = '';
    updateHisPager();
  } catch (err) {
    hisList.innerHTML = '';
    hisList.appendChild(el('div', 'empty', '请求出错：' + err));
    msg.textContent = '';
  } finally {
    hisLoading = false;
  }
}

document.getElementById('hsearch').onclick = () => {
  hisKeyword = document.getElementById('hkw').value.trim();
  hisPage = 1;
  loadHistory();
};
document.getElementById('hkw').onkeydown = (e) => {
  if (e.key === 'Enter') document.getElementById('hsearch').click();
};
document.getElementById('hprev').onclick = () => {
  if (hisPage > 1) { hisPage -= 1; loadHistory(); }
};
document.getElementById('hnext').onclick = () => {
  const pages = Math.max(1, Math.ceil(hisTotal / hisLimit));
  if (hisPage < pages) { hisPage += 1; loadHistory(); }
};

/* ---------- 视图切换 ---------- */
function setMode(next) {
  mode = next;
  const isRt = mode === 'rt';
  document.getElementById('tab-rt').classList.toggle('active', isRt);
  document.getElementById('tab-his').classList.toggle('active', !isRt);
  rtList.classList.toggle('hidden', !isRt);
  hisList.classList.toggle('hidden', isRt);
  document.querySelectorAll('.rt-only').forEach(n => n.classList.toggle('hidden', !isRt));
  document.getElementById('his-toolbar').classList.toggle('hidden', isRt);
  if (!isRt) loadHistory();
}
document.getElementById('tab-rt').onclick = () => setMode('rt');
document.getElementById('tab-his').onclick = () => setMode('his');
</script>
</body>
</html>
"""


def read_tail(limit=100):
    """读取日志文件最后 limit 条有效记录。"""
    if not os.path.exists(LOG_PATH):
        return []
    try:
        with open(LOG_PATH, "r", encoding="utf-8") as f:
            lines = f.readlines()[-limit:]
    except Exception:
        return []
    records = []
    for line in lines:
        line = line.strip()
        if not line:
            continue
        try:
            records.append(json.loads(line))
        except Exception:
            continue
    return records


def _psql_json(sql, timeout=25):
    """在 WSL 的 Dify 数据库中执行 SQL，返回 (数据, 错误信息)。"""
    inner = 'docker exec %s psql -U postgres -d %s -A -t -c "%s"' % (
        DIFY_DB_CONTAINER,
        DIFY_DB_NAME,
        sql.replace('"', '""'),
    )
    try:
        proc = subprocess.run(
            ["wsl", "-d", WSL_DISTRO, "-e", "bash", "-lc", inner],
            capture_output=True,
            timeout=timeout,
        )
    except Exception as exc:
        return None, "执行失败：%s" % exc
    if proc.returncode != 0:
        err = proc.stderr.decode("utf-8", "replace").strip()
        alt = proc.stdout.decode("utf-8", "replace").strip()
        return None, (err or alt or "psql 退出码 %d" % proc.returncode)[:500]
    text = proc.stdout.decode("utf-8", "replace").strip()
    if not text:
        return None, "psql 无输出，Dify 可能在重启"
    try:
        return json.loads(text), None
    except Exception as exc:
        return None, "解析失败：%s | %s" % (exc, text[:200])


def fetch_history(page=1, limit=20, keyword=""):
    """分页查询 Dify messages 表中该应用的历史消息。"""
    page = max(1, page)
    limit = min(100, max(1, limit))
    where = "app_id = '%s'" % DIFY_APP_ID
    kw = (keyword or "").strip()
    if kw:
        esc = kw.replace("'", "''")
        where += " AND (query ILIKE '%%%s%%' OR coalesce(answer, '') ILIKE '%%%s%%')" % (esc, esc)
    offset = (page - 1) * limit
    sql = (
        "SELECT json_build_object("
        "'total', (SELECT count(*) FROM messages WHERE %s),"
        "'items', (SELECT COALESCE(json_agg(t), '[]'::json) FROM ("
        "SELECT id, conversation_id, query, answer, status, error,"
        " message_tokens, answer_tokens, total_price, currency,"
        " provider_response_latency, from_source, created_at"
        " FROM messages WHERE %s ORDER BY created_at DESC OFFSET %d LIMIT %d) t)"
        ")::text" % (where, where, offset, limit)
    )
    data, err = _psql_json(sql)
    if err:
        return {
            "ok": False,
            "error": err,
            "total": 0,
            "items": [],
            "page": page,
            "limit": limit,
        }
    return {
        "ok": True,
        "total": data.get("total", 0),
        "items": data.get("items") or [],
        "page": page,
        "limit": limit,
    }


@app.route("/")
def index():
    return render_template_string(PAGE)


@app.route("/api/logs")
def api_logs():
    return jsonify(read_tail(200))


@app.route("/api/history")
def api_history():
    try:
        page = int(request.args.get("page", 1))
        limit = int(request.args.get("limit", 20))
    except ValueError:
        page, limit = 1, 20
    return jsonify(fetch_history(page, limit, request.args.get("keyword", "")))


@app.route("/stream")
def stream():
    def gen():
        # 先把历史记录推给页面
        for item in read_tail(50):
            yield "data: " + json.dumps(item, ensure_ascii=False) + "\n\n"
        pos = os.path.getsize(LOG_PATH) if os.path.exists(LOG_PATH) else 0
        last_ping = time.time()
        while True:
            if os.path.exists(LOG_PATH):
                size = os.path.getsize(LOG_PATH)
                if size < pos:
                    pos = 0  # 文件被清空/重建
                if size > pos:
                    with open(LOG_PATH, "r", encoding="utf-8") as f:
                        f.seek(pos)
                        chunk = f.read()
                        pos = f.tell()
                    for line in chunk.splitlines():
                        line = line.strip()
                        if line:
                            yield "data: " + line + "\n\n"
            if time.time() - last_ping > 15:
                yield ": ping\n\n"
                last_ping = time.time()
            time.sleep(0.5)

    return Response(
        gen(),
        mimetype="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


if __name__ == "__main__":
    print("Dify 调用日志页面: http://127.0.0.1:5050")
    print("实时日志文件:", LOG_PATH)
    print("历史记录来源: %s / %s (app %s)" % (DIFY_DB_CONTAINER, DIFY_DB_NAME, DIFY_APP_ID))
    app.run(host="127.0.0.1", port=5050, debug=False, threaded=True)
