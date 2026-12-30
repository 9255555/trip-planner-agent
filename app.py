# -*- coding: utf-8 -*-
"""M4 Web 入口：零依赖（标准库 http.server）的对话式演示页。

    python app.py            # 打开 http://127.0.0.1:8000
    python app.py --port 8080

界面为"左对话 + 右面板"双栏：左侧用自然语言下指令，右侧实时展示行程单，
并单独提供「运行轨迹」页签，把解析、候选筛选、打分、装箱、校验、工具调用
逐步摊开，说明智能体到底做了什么。全部依赖 Python 标准库，评审无需安装。

    /?tab=plan|trace|pending   指定右侧打开的页签（便于截图与复现）
    /?full=1                   取消固定高度，整页展开（用于长图截图与打印）
"""
import argparse
import argparse
import contextvars
import html
import mimetypes
import os
import threading
import time
import urllib.parse
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, List, Tuple

from agent import chat, memory
from agent.replan import KIND_LABEL, Trigger, auto_detect, replan
from scheduler.budget import day_ticket_text, estimate, ticket_text
from scheduler.plan import DEMO_TEXT, PACE_LABEL, build, render_markdown, source_cell
from scheduler.rules import validate_plan
from scheduler.solver import load_sites
from tools import db
from tools.route_map import make_maps

ROOT = Path(__file__).resolve().parent


# ---------------------------------------------------------------- 会话状态
# 公网部署后所有访客共用进程，状态必须按访客隔离：cookie 里放 sid，SESSIONS 存各自的
# 对话与方案。ContextVar 让 STATE[...] 这层写法保持不变，同时天然按请求线程隔离。
MAX_SESSIONS = 200          # 超出后淘汰最久未访问的会话，避免内存无限增长
SESSIONS: Dict[str, Dict[str, Any]] = {}
_session_lock = threading.Lock()
_current = contextvars.ContextVar("trip_state")


def _new_state() -> Dict[str, Any]:
    return {
        "text": DEMO_TEXT, "prefs": None, "plan": None, "budget": None,
        "violations": [], "pending": None, "history": [], "chat": [],
        "trace": [], "parse": None, "itinerary_id": "", "maps": {},
        "seen": 0.0,
    }


class _StateProxy:
    """把 STATE[...] 转发到当前请求的会话状态，避免把 state 参数穿到几十个函数里。"""

    def _d(self) -> Dict[str, Any]:
        return _current.get()

    def __getitem__(self, key: str) -> Any:
        return self._d()[key]

    def __setitem__(self, key: str, value: Any) -> None:
        self._d()[key] = value

    def __contains__(self, key: str) -> bool:
        return key in self._d()

    def get(self, key: str, default: Any = None) -> Any:
        return self._d().get(key, default)

    def update(self, *args: Any, **kwargs: Any) -> None:
        self._d().update(*args, **kwargs)


STATE = _StateProxy()


def session_state(sid: str) -> Dict[str, Any]:
    """取（或新建）会话状态；顺带淘汰最久未访问的会话。"""
    with _session_lock:
        st = SESSIONS.get(sid)
        if st is None:
            if len(SESSIONS) >= MAX_SESSIONS:
                oldest = min(SESSIONS, key=lambda k: SESSIONS[k]["seen"])
                SESSIONS.pop(oldest, None)
            st = SESSIONS[sid] = _new_state()
        st["seen"] = time.time()
        return st


def _new_sid() -> str:
    return uuid.uuid4().hex

GREETING = [
    "你好，我是旅游规划智能体。告诉我「去哪、几天、预算、跟谁去、想玩什么」，我直接给你可执行的行程。",
    "例如：2027年1月15-17日去洛阳玩3天，预算2000，带小孩，想去龙门石窟，别太累",
    "城市不限：说到库里没有的城市（如西安、天水），我会先用高德现场建候选库再排；"
    "这类新数据门票一律标「未核实」，不会编价格。",
]

CSS = """
:root{--fg:#1f2328;--muted:#6a737d;--line:#d8dee4;--bg:#f6f8fa;--acc:#0969da;--warn:#9a6700;--err:#cf222e;--ok:#1a7f37}
*{box-sizing:border-box}
html,body{margin:0;height:100%}
body{font:15px/1.65 -apple-system,"Segoe UI","Microsoft YaHei",sans-serif;color:var(--fg);background:#fff}
.wrap{display:grid;grid-template-columns:400px minmax(0,1fr);height:100vh}
.wrap.full{height:auto;display:block}
.left{display:flex;flex-direction:column;border-right:1px solid var(--line);background:#fbfcfd;min-height:0}
.brand{padding:14px 18px;border-bottom:1px solid var(--line)}
.brand h1{margin:0;font-size:16px}
.brand p{margin:2px 0 0;font-size:12px;color:var(--muted)}
#chat{flex:1;overflow:auto;padding:14px 14px 4px}
.wrap.full #chat{height:520px}
.msg{display:flex;gap:8px;margin:0 0 12px}
.who{flex:none;width:44px;font-size:12px;color:var(--muted);padding-top:3px;white-space:nowrap}
.bubble{background:#fff;border:1px solid #e4e8ec;border-radius:10px;padding:8px 11px;min-width:0}
.msg.user .bubble{background:#ddf4ff;border-color:#b6e3ff}
.bubble div+div{margin-top:3px}
.composer{border-top:1px solid var(--line);padding:10px 12px 12px;background:#fff}
.composer textarea{width:100%;height:64px;resize:vertical;font:inherit;padding:8px 10px;border:1px solid var(--line);border-radius:8px}
.composer .row{display:flex;justify-content:space-between;align-items:flex-end;margin-top:8px;gap:8px}
.chips{display:flex;flex-wrap:wrap;gap:6px;flex:1;min-width:0}
.chip{font-size:12px;padding:3px 9px;border:1px solid var(--line);border-radius:12px;background:#fff;cursor:pointer;color:#3d444d;white-space:nowrap}
.chip:hover{border-color:var(--acc);color:var(--acc)}
button{font:inherit;padding:7px 16px;border:1px solid var(--line);border-radius:8px;background:#fff;cursor:pointer;white-space:nowrap;flex:none}
button.primary{background:var(--acc);border-color:var(--acc);color:#fff}
.right{display:flex;flex-direction:column;min-width:0;min-height:0}
.tabs{display:flex;gap:4px;padding:10px 16px 0;border-bottom:1px solid var(--line);background:#fff}
.tab{padding:7px 15px;font-size:14px;color:#57606a;text-decoration:none;border:1px solid transparent;border-bottom:none;border-radius:8px 8px 0 0}
.tab.on{background:var(--bg);border-color:var(--line);color:var(--fg);font-weight:600}
.tab .badge{font-size:11px;margin-left:4px;color:#fff;background:var(--warn);border-radius:8px;padding:0 5px}
.panel{flex:1;overflow:auto;padding:8px 20px 48px}
.wrap.full .panel{overflow:visible}
.panel.hidden{display:none}
h2{font-size:17px;margin:18px 0 8px}h3{font-size:15px;margin:16px 0 6px}
.meta{color:var(--muted);font-size:13px;margin:0 0 10px}
table{border-collapse:collapse;width:100%;font-size:14px;margin:6px 0 12px}
th,td{border:1px solid var(--line);padding:6px 8px;text-align:left;vertical-align:top}
th{background:var(--bg);font-weight:600}
td:nth-child(3),td:nth-child(4){white-space:nowrap}
.tag{display:inline-block;background:var(--bg);border:1px solid var(--line);border-radius:10px;padding:0 7px;font-size:12px;margin-right:4px}
.muted{color:var(--muted);font-size:13px}.err{color:var(--err)}.warn{color:var(--warn)}.ok{color:var(--ok)}
img.map{width:100%;max-width:780px;border:1px solid var(--line);border-radius:8px;margin:6px 0}
.step{border:1px solid #e4e8ec;border-radius:10px;padding:11px 14px;margin:0 0 12px;background:#fff}
.step h4{margin:0 0 8px;font-size:14px;display:flex;align-items:center;gap:8px}
.no{display:inline-flex;align-items:center;justify-content:center;width:20px;height:20px;border-radius:50%;background:var(--acc);color:#fff;font-size:12px;flex:none}
.bar{height:6px;background:var(--acc);border-radius:3px;min-width:2px}
.diff-removed{color:var(--err)}.diff-added{color:var(--ok)}
.empty{border:1px dashed var(--line);border-radius:10px;padding:26px;text-align:center;color:var(--muted);background:#fcfcfd}
ul{margin:6px 0 10px;padding-left:20px}
.kv{display:grid;grid-template-columns:86px 1fr;gap:4px 10px;font-size:14px}
.kv .k{color:var(--muted)}
"""


def _esc(v: Any) -> str:
    return html.escape(str(v if v is not None else ""))


def _site_names(city_id: str) -> List[str]:
    if not city_id:
        return []
    db.init_db()
    conn = db.connect()
    try:
        return [s.name for s in load_sites(conn, city_id) if s.category == "景点"]
    finally:
        conn.close()


def _city_names() -> List[str]:
    db.init_db()
    conn = db.connect()
    try:
        rows = conn.execute("SELECT name FROM city ORDER BY city_id").fetchall()
        return [r["name"] for r in rows]
    finally:
        conn.close()


def _say(lines: List[str], role: str = "agent") -> None:
    STATE["chat"].append({"role": role, "lines": lines})


# ------------------------------------------------------------------ 左栏：对话
def chat_html() -> str:
    if not STATE["chat"]:
        _say(GREETING)
    out = []
    for m in STATE["chat"]:
        who = "你" if m["role"] == "user" else "智能体"
        body = "".join(f"<div>{_esc(x)}</div>" for x in m["lines"])
        out.append(f"<div class='msg {m['role']}'><div class='who'>{who}</div>"
                   f"<div class='bubble'>{body}</div></div>")
    hint = "可以继续说：第 2 天下雨了 / 加个白马寺 / 洛邑古城闭馆 / 超预算了 / 为什么这样排"
    return f"""<div id="chat">{''.join(out)}</div>
<div class="composer">
<form method="post" action="/chat">
  <textarea id="q" name="text" placeholder="用一句话说需求，或对当前行程下指令">{_esc(STATE['text'])}</textarea>
  <div class="row">
    <div class="chips">
      <span class="chip" onclick="chip(this)">生成演示行程</span>
      <span class="chip" onclick="chip(this)">第 2 天下雨了</span>
      <span class="chip" onclick="chip(this)">加个白马寺</span>
      <span class="chip" onclick="chip(this)">超预算了</span>
      <span class="chip" onclick="chip(this)">为什么这样排</span>
    </div>
    <button class="primary">发送</button>
  </div>
  <p class="muted" style="margin:6px 0 0">{_esc(hint)}</p>
</form>
</div>"""


# ------------------------------------------------------------------ 右栏：行程单
def plan_panel() -> str:
    plan, prefs = STATE["plan"], STATE["prefs"] or {}
    if plan is None:
        return """<div class="empty" style="text-align:left">
        <p style="margin:0 0 8px"><b class="muted">还没有生成行程</b></p>
        <p style="margin:0 0 10px">在左侧输入一句需求即可，例如「2027年1月15-17日去洛阳玩3天，预算2000，带小孩，想去龙门石窟，别太累」。库内没有的城市（如「2027年4月2-4日去西安玩3天，预算2500」）会先用高德建候选库再排。</p>
        <p class="muted" style="margin:0">生成后这里会出现：逐日行程单（每行带来源与获取时间）· 逐日路线图 · 分项预算与已知合计 · 约束校验；
        「运行轨迹」页签会摊开解析、候选筛选、打分与装箱的全过程。</p></div>"""
    budget, violations = STATE["budget"], STATE["violations"]
    out = [f"<h2>行程单</h2><p class='meta'>{_esc(plan.city)} · {_esc(plan.start_date)} ~ "
           f"{_esc(plan.end_date)} · {plan.days} 天 · 节奏 {_esc(PACE_LABEL.get(plan.pace, plan.pace))}"
           f" · 偏好 {_esc('、'.join(prefs.get('preferences') or ['未指定']))}</p>"]
    for i, dp in enumerate(plan.day_plans, start=1):
        out.append(f"<h3>第 {i} 天 · {_esc(dp.date)}（{_esc(dp.weekday)}）</h3>")
        if not dp.items:
            out.append("<p class='muted'>当日无可排入景点</p>")
            continue
        out.append("<table><tr><th>时间</th><th>安排</th><th>通勤</th><th>门票</th>"
                   "<th>来源（获取时间）</th><th>备注</th></tr>")
        for it in dp.items:
            travel = "首站" if it["travel_min_before"] == 0 else \
                f"{it['travel_min_before']} 分钟" + ("（估算）" if it["travel_estimated"] else "")
            notes = []
            if it.get("note"):
                notes.append(it["note"])
            if it["need_reserve"]:
                notes.append("需预约")
            if it["open_unknown"]:
                notes.append("开放时间未核实")
            if it["category"] == "景点":
                if it["price"] is None:
                    notes.append("门票未核实")
                elif not it["verified"]:
                    notes.append("门票来源待核实")
            out.append(f"<tr><td>{_esc(it['start'])}–{_esc(it['end'])}</td><td>{_esc(it['name'])}"
                       f"<div class='muted'><span class='tag'>{_esc(it['category'])}</span>"
                       f"{_esc('/'.join(it['tags']))}</div></td><td>{_esc(travel)}</td>"
                       f"<td>{_esc(it['price_text'])}</td><td class='muted'>{_esc(source_cell(it))}</td>"
                       f"<td>{_esc('；'.join(notes))}</td></tr>")
        out.append("</table>")
        out.append(f"<p class='muted'>当日门票 {day_ticket_text(dp)}，体力累计 {dp.intensity_sum}</p>")
        png = STATE["maps"].get(dp.date)
        if png:
            out.append(f"<img class='map' src='/export/{urllib.parse.quote(png)}' alt='第 {i} 天路线图'>")
            out.append(f"<p class='muted'>第 {i} 天路线示意：标记按行程顺序编号，底图为高德静态地图。</p>")

    out.append("<h2>预算核算</h2><table><tr><th>项目</th><th>金额</th><th>说明</th></tr>")
    out.append(f"<tr><td>门票</td><td>{ticket_text(budget)}</td>"
               f"<td>{len(budget['tickets']['items'])} 个景点，"
               f"{len(budget['tickets']['unknown'])} 项未核实</td></tr>")
    out.append(f"<tr><td>餐饮（估算）</td><td>{budget['meals']['amount']:.0f} 元</td>"
               f"<td>{budget['meals']['count']} 餐 × {budget['persons']} 人 × "
               f"{budget['meals']['per_person']:.0f} 元</td></tr>")
    out.append(f"<tr><td>市内交通（估算）</td><td>{budget['transport']['amount']:.0f} 元</td>"
               f"<td>{budget['transport']['legs']} 段 × {budget['transport']['per_leg']:.0f} 元</td></tr>")
    verdict = "未设预算上限" if budget["within"] is None else (
        f"预算内，余 {budget['remaining']:.0f} 元" if budget["within"]
        else f"<span class='err'>超预算 {-budget['remaining']:.0f} 元</span>")
    out.append(f"<tr><th>已知合计</th><th>{budget['total_known']:.0f} 元</th><th>{verdict}</th></tr></table>")

    hard = [v for v in violations if v.level == "硬约束"]
    out.append(f"<h2>约束校验（硬约束违反 {len(hard)} 项）</h2><ul>")
    for v in violations:
        cls = "err" if v.level == "硬约束" else "muted"
        out.append(f"<li class='{cls}'>[{_esc(v.level)}] {_esc(v.message)}</li>")
    if not violations:
        out.append("<li class='muted'>无</li>")
    out.append("</ul>")
    if plan.warnings:
        out.append("<ul>" + "".join(f"<li class='muted'>{_esc(w)}</li>" for w in plan.warnings) + "</ul>")
    out.append("<p class='muted'>AI 生成，仅供参考。价格只来自人工核录数据，缺失显示「未核实」；"
               "开放时间来自核录表或高德检索（库外城市未核实）；通勤未配高德 Key 时为估算值；"
               "出行前请以官方渠道实时信息为准。</p>")
    return "\n".join(out)


# ------------------------------------------------------------------ 右栏：运行轨迹
def _step(no: int, title: str, body: str) -> str:
    return f"<div class='step'><h4><span class='no'>{no}</span>{title}</h4>{body}</div>"


def trace_panel() -> str:
    prefs = STATE["prefs"] or {}
    if STATE["plan"] is None and not STATE["trace"]:
        return """<div class="empty">轨迹会在生成行程后出现：<br>
        需求解析 → 候选筛选 → 启发式打分 → 逐日装箱 → 预算与校验 → 工具与记忆。</div>"""
    parse = STATE["parse"] or {}
    out = ["<h2>运行轨迹</h2><p class='meta'>这一页展示的是智能体内部做了什么，而不是最终答案。</p>"]

    # 1 解析
    kids = (prefs.get("party") or {}).get("children")
    if isinstance(kids, list) and kids:
        party_text = f"{len(kids)} 名儿童"
    elif kids is not None:
        party_text = "含儿童（人数未说明）"
    else:
        party_text = "—"
    fields = [("城市", prefs.get("city") or "—"),
              ("日期", f"{prefs.get('start_date')} ~ {prefs.get('end_date')}"
               if prefs.get("start_date") else "—"),
              ("天数", prefs.get("days") or "—"),
              ("预算", f"{prefs['budget_total']:.0f} 元" if prefs.get("budget_total") else "未设"),
              ("同行人", party_text),
              ("偏好", "、".join(prefs.get("preferences") or []) or "—"),
              ("必去", "、".join(prefs.get("must_visit") or []) or "—"),
              ("避开", "、".join(prefs.get("avoid") or []) or "—"),
              ("节奏", PACE_LABEL.get(prefs.get("pace") or "", prefs.get("pace") or "—"))]
    kv = "".join(f"<div class='k'>{_esc(k)}</div><div>{_esc(v)}</div>" for k, v in fields)
    body = [f"<p class='muted'>解析来源：{_esc('规则层 + 模型层' if parse.get('source') == 'llm' else '规则层')}"
            f"；两层结果过同一套 Schema 校验。</p><div class='kv'>{kv}</div>"]
    for c in (parse.get("clarifications") or []):
        if c.get("resolved") is None:
            body.append(f"<p class='warn'>· 「{_esc(c['raw'])}」无法量化（置信度 {c['confidence']:.2f}）："
                        f"{_esc(c['reason'])}</p>")
        else:
            body.append(f"<p class='muted'>· 「{_esc(c['raw'])}」→ {_esc(c['field'])}="
                        f"{_esc(c['resolved'])}（置信度 {c['confidence']:.2f}）</p>")
    out.append(_step(1, "需求解析与模糊表述量化", "".join(body)))

    # 2 候选筛选
    cand = next((s for s in STATE["trace"] if s.get("step") == "候选筛选"), None)
    if cand:
        dropped = cand["dropped"]
        rows = "".join(f"<li>{_esc(d['name'])}：{_esc(d['reason'])}</li>" for d in dropped) or "<li>无</li>"
        out.append(_step(2, "候选筛选（避雷 / 交通枢纽 / 体力）", (
            f"<p>库内共 {cand['total']} 条，保留 <b>{cand['kept']}</b> 条候选；餐饮候选 {cand['meals']} 家。"
            f"单日景点上限 {cand['per_day']}，单日体力上限 {cand['int_cap']}。</p>"
            f"<p class='muted'>被排除：</p><ul>{rows}</ul>")))

    # 3 打分
    sc = next((s for s in STATE["trace"] if s.get("step") == "启发式打分"), None)
    if sc and sc["items"]:
        top = sc["items"][0]["score"] or 1
        rows = "".join(
            f"<tr><td>{_esc(i['name'])}</td><td>{i['score']}</td>"
            f"<td><div class='bar' style='width:{max(2, int(i['score'] / top * 100))}%'></div></td>"
            f"<td class='muted'>{_esc('/'.join(i['tags']))}</td></tr>" for i in sc["items"])
        out.append(_step(3, "启发式打分", (
            f"<p>f = 3×偏好标签命中 + 20×必去 − 0.5×需预约 − 0.2×门票未核实；共 {sc['total']} 条候选参与排序，"
            f"展示前 {len(sc['items'])} 名。</p>"
            f"<table><tr><th>景点</th><th>得分</th><th></th><th>标签</th></tr>{rows}</table>")))

    # 4 逐日装箱
    days = [s for s in STATE["trace"] if s.get("step") == "逐日装箱"]
    if days:
        rows = "".join(
            f"<tr><td>{_esc(d['date'])}（{_esc(d['weekday'])}）</td>"
            f"<td>{_esc('、'.join(d['chosen']) or '无')}</td>"
            f"<td>{d['intensity']}/{d['int_cap']}</td>"
            f"<td class='muted'>{_esc('；'.join(d['skipped']) or '—')}</td></tr>" for d in days)
        out.append(_step(4, "逐日装箱与回溯修复", (
            "<p>每天按得分降序尝试插入，插不进就跳过该点、试下一个；闭馆日与体力超限直接跳过。</p>"
            f"<table><tr><th>日期</th><th>排入</th><th>体力累计/上限</th><th>跳过原因</th></tr>{rows}</table>")))

    # 5 预算与校验
    budget, violations = STATE["budget"], STATE["violations"]
    if budget:
        hard = [v for v in violations if v.level == "硬约束"]
        out.append(_step(5, "预算核算与独立校验", (
            f"<p>门票 {ticket_text(budget)}（{len(budget['tickets']['unknown'])} 项未核实）、"
            f"餐饮估算 {budget['meals']['amount']:.0f} 元、交通估算 {budget['transport']['amount']:.0f} 元，"
            f"已知合计 <b>{budget['total_known']:.0f} 元</b>。</p>"
            f"<p>硬约束违反 <b>{len(hard)}</b> 项，软约束 {len(violations) - len(hard)} 条。"
            f"校验由 scheduler/rules.py 独立执行，不复用求解器的中间状态。</p>")))

    # 6 工具与记忆
    plan = STATE["plan"]
    if plan:
        est = sum(1 for dp in plan.day_plans for i in dp.items if i["travel_estimated"])
        real = sum(1 for dp in plan.day_plans for i in dp.items if i["travel_min_before"] > 0) - est
        out.append(_step(6, "工具调用与记忆写入", (
            f"<p>高德驾车路线：{real} 段真实结果、{est} 段估算（无 Key 或超时降级）；"
            f"静态路线图 {len(STATE['maps'])} 张；记忆层写入 "
            f"<code>{_esc(STATE['itinerary_id'] or '—')}</code>（保留最近 20 条）。</p>")))

    # 7 重规划
    pend = STATE["pending"]
    if pend:
        out.append(_step(7, "重规划对比（预览未生效）", (
            f"<p class='warn'>{_esc(pend.trigger.label())}："
            f"{_esc('；'.join(pend.reasons) or pend.message)}</p>")))
    if STATE["history"]:
        out.append(f"<p class='muted'>回滚栈：{len(STATE['history'])} 步可回滚。</p>")
    return "\n".join(out)


# ------------------------------------------------------------------ 右栏：重规划预览
def pending_panel() -> str:
    result = STATE["pending"]
    if not result:
        return """<div class="empty">当前没有待确认的新方案。<br>
        在左侧说「第 2 天下雨了」「洛邑古城闭馆」「超预算了」，我会先给出对比预览，再等你确认。</div>"""
    out = [f"<h2>新方案预览 · {_esc(result.trigger.label())}</h2>"]
    if not result.ok:
        out.append(f"<p class='err'>无法重规划：{_esc(result.message)}</p>")
        out.append("<form method='post' action='/dismiss'><button>关闭</button></form>")
        return "\n".join(out)
    out.append("<ul>" + "".join(f"<li>{_esc(r)}</li>" for r in result.reasons) + "</ul>")
    before, after = result.budget_before, result.budget_after
    out.append(f"<p>已知花费：<b>{before['total_known']:.0f} 元 → "
               f"{after['total_known']:.0f} 元</b>（"
               f"{'预算内' if after['within'] else '仍超预算' if after['within'] is False else '未设预算'}）</p>")
    for day in result.diff["days"]:
        if not (day["removed"] or day["added"] or day["moved"]):
            continue
        out.append(f"<h3>{_esc(day['date'])}（{_esc(day['weekday'])}）</h3>")
        out.append("<table><tr><th>变化</th><th>原方案 → 新方案</th></tr>")
        removed = "".join(f"<li class='diff-removed'>{_esc(i['name'])} "
                          f"{_esc(i['start'])}–{_esc(i['end'])}</li>" for i in day["removed"]) or "—"
        added = "".join(f"<li class='diff-added'>{_esc(i['name'])} "
                        f"{_esc(i['start'])}–{_esc(i['end'])}</li>" for i in day["added"]) or "—"
        moved = "、".join(day["moved"]) or "—"
        out.append(f"<tr><td>移除</td><td><ul>{removed}</ul></td></tr>")
        out.append(f"<tr><td>新增</td><td><ul>{added}</ul></td></tr>")
        out.append(f"<tr><td>时间调整</td><td>{_esc(moved)}</td></tr>")
        out.append("</table>")
    out.append("""<form method="post" action="/confirm" style="display:inline">
<button class="primary">确认生效</button></form>
<form method="post" action="/dismiss" style="display:inline"><button>放弃</button></form>""")
    return "\n".join(out)


# ------------------------------------------------------------------ 页面
def page(tab: str = "plan", full: bool = False) -> str:
    if tab == "pending" and not STATE["pending"]:
        tab = "plan"
    if tab == "trace" and STATE["plan"] is None and not STATE["trace"]:
        tab = "plan"
    undo = ""
    if STATE["history"]:
        undo = ("<form method='post' action='/undo' style='margin:0 0 12px'>"
                f"<button>撤销上一次重规划（{len(STATE['history'])} 步可回滚）</button></form>")
    pending_badge = " <span class='badge'>新</span>" if STATE["pending"] and STATE["pending"].ok else ""
    tabs = [("plan", "行程单", ""), ("trace", "运行轨迹", ""),
            ("pending", "新方案预览", pending_badge)]
    tab_html = "".join(
        f"<a class='tab{' on' if tab == key else ''}' href='/?tab={key}'>{label}{badge}</a>"
        for key, label, badge in tabs)
    panels = {
        "plan": undo + plan_panel(), "trace": trace_panel(), "pending": pending_panel(),
    }
    panel_html = "".join(f"<div class='panel{' hidden' if tab != k else ''}' id='{k}'>{v}</div>"
                         for k, v in panels.items())
    return f"""<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">
<title>旅游规划智能体 · 对话演示</title><style>{CSS}</style></head>
<body><div class="wrap{' full' if full else ''}">
  <div class="left">
    <div class="brand"><h1>旅游规划智能体</h1>
      <p>解析 → 带来源的候选检索 → 约束排程 → 预算 → 重规划</p></div>
    {chat_html()}
  </div>
  <div class="right">
    <div class="tabs">{tab_html}</div>
    {panel_html}
  </div>
</div>
<script>
function chip(el){{var a=document.getElementById('q');a.value=el.textContent;a.form.submit();}}
var c=document.getElementById('chat');if(c){{c.scrollTop=c.scrollHeight;}}
</script>
</body></html>"""


# ------------------------------------------------------------------ 动作
def act_plan(text: str) -> None:
    STATE["text"] = text
    trace: List[dict] = []
    result = build(text=text, offline=False, trace=trace)
    if "error" in result and result["error"].startswith("未建城"):
        result = _bootstrap_then_build(text, result, trace)
    if "error" in result:
        STATE.update({"plan": None, "pending": None, "trace": [], "parse": result.get("parse")})
        if result.get("questions"):
            _say(chat.say_clarify(result))
        else:
            _say(["这次排不了：" + result["error"],
                  "可能原因是该城市的候选数据没建起来，或必填日期不完整。"])
        return
    STATE.update({"prefs": result["prefs"], "plan": result["plan"],
                  "budget": result["budget"], "violations": result["violations"],
                  "pending": None, "history": [], "trace": trace,
                  "parse": result.get("parse")})
    STATE["itinerary_id"] = memory.save(result["prefs"], result["plan"])
    STATE["maps"] = make_maps(result["plan"])
    _say(chat.say_plan(result))


def _bootstrap_then_build(text: str, result: Dict[str, Any],
                          trace: List[dict]) -> Dict[str, Any]:
    """库外城市：先用高德现建候选库，再重新排程。建不起来就如实说，不硬凑方案。"""
    prefs = result.get("prefs") or {}
    city = prefs.get("city")
    if not city:
        return result
    _say([f"库里还没有「{city}」的候选景点，我先用高德给这座城市建一份候选库，再排行程。"])
    from tools import city_bootstrap
    steps: List[str] = []
    boot = city_bootstrap.bootstrap(city, city_id=prefs.get("city_id"), progress=steps)
    _say(steps or ["高德检索中…"])
    if not boot.get("ok"):
        _say([f"自动建城没成功：{boot.get('error')}",
              "没有可核查的候选就排不出行程，我不会用模型编景点和营业时间来凑一份完整的方案。",
              f"可以换一座城市，或先在命令行排查：python -m tools.city_bootstrap --city {city}"])
        return {"error": boot.get("error") or "建城失败", "prefs": prefs, "questions": []}
    if boot.get("skipped"):
        _say([f"「{city}」库里已有 {boot.get('exist')} 条候选，但排程没读到，"
              "请先检查数据是否完整（或加 --force 重建）。"])
        return result
    _say([f"建库完成：景点 {boot['sights']} 个、餐厅 {boot['meals']} 家"
          f"（来源：高德，获取于 {boot['fetched_at'][:10]}）。",
          "这些是新检索的数据，门票与人工核录状态为「未核实」，行程单会逐行标注；"
          "开放时间来自高德，出行前请以官方渠道为准。",
          "现在按你的需求排行程…"])
    trace.clear()
    return build(text=text, offline=False, trace=trace)


def act_replan(kind: str, day: int, target: str = "", value: str = "") -> None:
    plan, prefs = STATE["plan"], STATE["prefs"]
    if plan is None:
        _say(["还没有行程可以改。先说一句需求，我先生成一版。"])
        return
    trigger = Trigger(kind=kind or "weather", day_index=int(day or 0),
                      target=(target or "").strip(), value=(value or "").strip())
    result = replan(plan, prefs, trigger)
    STATE["pending"] = result
    _say(chat.say_replan(result))


def act_confirm() -> None:
    pending = STATE["pending"]
    if not pending or not pending.ok:
        _say(chat.say_confirm(False))
        return
    STATE["history"].append(STATE["plan"])
    STATE["plan"] = pending.new_plan
    STATE["budget"] = pending.budget_after
    STATE["violations"] = validate_plan(pending.new_plan, pending.budget_after, STATE["prefs"])
    STATE["maps"] = make_maps(pending.new_plan)
    memory.save(STATE["prefs"], pending.new_plan, replanned=1, feedback=pending.trigger.label())
    STATE["pending"] = None
    _say(chat.say_confirm(True))


def act_undo() -> None:
    if not STATE["history"]:
        _say(chat.say_undo(False))
        return
    STATE["plan"] = STATE["history"].pop()
    STATE["budget"] = estimate(STATE["plan"], STATE["prefs"])
    STATE["violations"] = validate_plan(STATE["plan"], STATE["budget"], STATE["prefs"])
    STATE["pending"] = None
    _say(chat.say_undo(True))


def act_explain() -> None:
    """回答"为什么这样排"：直接用求解轨迹与校验结果，不复述营销话术。"""
    plan, prefs = STATE["plan"], STATE["prefs"] or {}
    if plan is None:
        _say(["还没有方案可以解释。先生成一版，我再逐步说明。"])
        return
    days = [s for s in STATE["trace"] if s.get("step") == "逐日装箱"]
    lines = [f"这一版是按「{PACE_LABEL.get(plan.pace, plan.pace)}」排的，依据有三层："]
    if prefs.get("must_visit"):
        lines.append("· 必去优先：" + "、".join(prefs["must_visit"]) + " 在打分里加 20 分，先占位再补其他点。")
    if days:
        lines.append("· 逐日装箱：" + "；".join(
            f"{d['date']} 排入 {'、'.join(d['chosen']) or '无'}" for d in days) + "。")
    for d in days:
        if d.get("skipped"):
            lines.append(f"· {d['date']} 跳过：{'；'.join(d['skipped'])}")
    hard = [v for v in STATE["violations"] if v.level == "硬约束"]
    lines.append(f"· 硬约束违反 {len(hard)} 项；价格与开放时间只来自人工核录数据，"
                 f"未核实的在行程单里逐行标注。")
    _say(lines)


def act_chat(text: str) -> str:
    """返回应跳转的页签。"""
    text = (text or "").strip()
    if not text:
        _say(["说点什么吧，比如「2027年1月15-17日去洛阳玩3天，预算2000，带小孩，别太累」。"])
        return "plan"
    _say([text], role="user")
    plan = STATE["plan"]
    names = _site_names(plan.city_id) if plan else []
    action = chat.route(text, has_plan=plan is not None,
                        has_pending=bool(STATE["pending"]), site_names=names,
                        city_names=_city_names())
    intent = action["intent"]
    if intent == "plan":
        act_plan(action["text"])
        return "plan"
    if intent == "replan":
        act_replan(action["kind"], action.get("day", 0),
                   action.get("target", ""), action.get("value", ""))
        return "pending"
    if intent == "confirm":
        act_confirm()
        return "plan"
    if intent == "dismiss":
        STATE["pending"] = None
        _say(["已放弃新方案，原方案不变。"])
        return "plan"
    if intent == "undo":
        act_undo()
        return "plan"
    if intent == "explain":
        act_explain()
        return "trace"
    _say([action["text"]])
    return "plan"


class Handler(BaseHTTPRequestHandler):
    server_version = "TraPlan/0.6"

    def log_message(self, fmt: str, *args) -> None:      # 精简日志
        print("  " + fmt % args)

    # ------------------------------------------------------------ 会话
    def _bind_session(self) -> None:
        """请求开始时绑定会话：cookie 里有 sid 就用它，没有就发一个新的。"""
        sid = ""
        raw = self.headers.get("Cookie") or ""
        for part in raw.split(";"):
            k, _, v = part.strip().partition("=")
            if k == "sid" and v.strip():
                sid = v.strip()
                break
        self._new_cookie = not sid
        if not sid:
            sid = _new_sid()
        self._sid = sid
        _current.set(session_state(sid))

    def _cookie_header(self) -> Dict[str, str]:
        if not getattr(self, "_new_cookie", False):
            return {}
        return {"Set-Cookie": f"sid={self._sid}; Path=/; HttpOnly; SameSite=Lax; Max-Age=86400"}

    def _send(self, body: str, status: int = 200, ctype: str = "text/html; charset=utf-8") -> None:
        data = body.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        for k, v in self._cookie_header().items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(data)

    def _redirect(self, location: str = "/") -> None:
        self.send_response(303)
        self.send_header("Location", location)
        for k, v in self._cookie_header().items():
            self.send_header(k, v)
        self.end_headers()

    def _send_file(self, path: Path) -> None:
        if not path.is_file():
            self._send("文件不存在", status=404, ctype="text/plain; charset=utf-8")
            return
        data = path.read_bytes()
        ctype = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self) -> None:
        self._bind_session()
        parsed = urllib.parse.urlparse(self.path)
        path, qs = parsed.path, urllib.parse.parse_qs(parsed.query)
        tab = (qs.get("tab") or ["plan"])[0]
        full = (qs.get("full") or ["0"])[0] == "1"
        if path.startswith("/export/"):
            # 只允许 export 目录下的文件名，防目录穿越
            self._send_file(ROOT / "export" / Path(urllib.parse.unquote(path)).name)
            return
        if path in ("/", "/index.html"):
            self._send(page(tab, full))
        elif path == "/health":
            self._send("ok", ctype="text/plain; charset=utf-8")
        elif path == "/api/markdown":
            if STATE["plan"] is None:
                self._send("尚未生成行程", ctype="text/plain; charset=utf-8")
            else:
                self._send(render_markdown({"prefs": STATE["prefs"], "plan": STATE["plan"],
                                            "budget": STATE["budget"],
                                            "violations": STATE["violations"]}),
                           ctype="text/plain; charset=utf-8")
        elif path == "/api/auto_detect":
            triggers = auto_detect(STATE["plan"], STATE["prefs"]) if STATE["plan"] else []
            self._send("<br>".join(_esc(t.label()) for t in triggers) or "无自动触发项",
                       ctype="text/html; charset=utf-8")
        else:
            self._send(page("plan"), status=404)

    def do_POST(self) -> None:
        self._bind_session()
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length).decode("utf-8")
        form = {k: v[0] for k, v in urllib.parse.parse_qs(raw).items()}
        path = self.path.split("?")[0]
        tab = "plan"
        try:
            if path == "/chat":
                tab = act_chat(form.get("text") or "")
            elif path == "/plan":
                act_plan((form.get("text") or "").strip() or DEMO_TEXT)
            elif path == "/replan":
                act_replan(form.get("kind") or "weather", int(form.get("day") or 0),
                           form.get("target") or "", form.get("value") or "")
                tab = "pending"
            elif path == "/confirm":
                act_confirm()
            elif path == "/undo":
                act_undo()
            elif path == "/dismiss":
                STATE["pending"] = None
                _say(["已放弃新方案，原方案不变。"])
            else:
                self._send(page("plan"), status=404)
                return
        except Exception as exc:                    # 演示页不隐藏错误
            _say([f"处理失败：{exc}", "如果反复出现，请查看启动窗口的日志。"])
        self._redirect(f"/?tab={tab}")


def ensure_db() -> None:
    """部署环境没有 data/local.db（生成物且不入库）：缺库时按离线清单+核录表补一份。

    只用仓库里的 keywords_*.json 与 verify_*.csv，不联网；库外城市仍由高德按需建城。
    """
    path = Path(db.DB_PATH)
    if path.exists() and path.stat().st_size > 0:
        try:
            conn = db.connect()
            try:
                if db.stats(conn)["total"]:
                    return
            finally:
                conn.close()
        except Exception as exc:                  # 空表或文件损坏：按缺库重建
            print(f"库文件不可用（{exc}），按缺库重建")
    from tools import fetch_pois, import_verify
    print("库内无数据，正在用离线清单与核录表初始化…")
    for city_id in ("luoyang", "nanjing"):
        fetch_pois.run(city_id, offline=True)
        try:
            import_verify.run(city_id)
        except Exception as exc:                  # 核录表缺失时保留骨架，不阻塞启动
            print(f"  [跳过核录] {city_id}: {exc}")
        if _fill_coords(city_id):
            print(f"  [坐标] {city_id}: 已用高德回填，通勤按真实路线计算")


def _fill_coords(city_id: str) -> bool:
    """有 AMAP_KEY 时给离线骨架补坐标；失败不影响启动（通勤退回估算）。

    没有坐标时排程会退回"同城 25 分钟估算"，演示数字与报告对不上（如洛阳 930 vs 955），
    所以部署端也要把这一步做掉。
    """
    from tools import env
    if not env.get("AMAP_KEY"):
        return False
    try:
        from tools import fetch_pois
        fetch_pois.run(city_id, offline=False)
        return True
    except Exception as exc:
        print(f"  [坐标] {city_id}: 回填失败，按估算通勤继续（{exc}）")
        return False


def main() -> None:
    ap = argparse.ArgumentParser(description="旅游规划智能体 Web 入口（零依赖）")
    # 云平台会注入 PORT；此时默认监听 0.0.0.0，本地运行仍只监听回环地址
    default_host = os.getenv("HOST") or ("0.0.0.0" if os.getenv("PORT") else "127.0.0.1")
    ap.add_argument("--port", type=int, default=int(os.getenv("PORT", "8000")))
    ap.add_argument("--host", default=default_host,
                    help="部署到云平台时默认 0.0.0.0；本地默认 127.0.0.1")
    args = ap.parse_args()
    ensure_db()
    server = ThreadingHTTPServer((args.host, args.port), Handler)
    print(f"Web 入口已启动：http://{args.host}:{args.port}  （Ctrl+C 停止）")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n已停止")


if __name__ == "__main__":
    main()
