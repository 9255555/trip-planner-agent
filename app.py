# -*- coding: utf-8 -*-
"""M4 Web 入口：零依赖（标准库 http.server）的本地演示页。

    python app.py            # 打开 http://127.0.0.1:8000
    python app.py --port 8080

为什么不用 Gradio：评审环境不必装 100MB+ 依赖，一条命令就能在浏览器实测；
requirements.txt 里的 gradio 保留为可选，不参与主流程（见 docs/notes.md 的决定记录）。

页面流程：输入需求 → 生成行程 → 选触发条件重规划（先预览差异）→ 确认生效 / 放弃 / 撤销。
"""
import argparse
import html
import mimetypes
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, List

from agent import memory
from agent.replan import KIND_LABEL, Trigger, auto_detect, replan
from scheduler.budget import estimate
from scheduler.plan import DEMO_TEXT, PACE_LABEL, build, render_markdown, source_cell
from scheduler.rules import validate_plan
from scheduler.solver import load_sites
from tools import db
from tools.route_map import make_maps

ROOT = Path(__file__).resolve().parent

STATE: Dict[str, Any] = {
    "text": DEMO_TEXT, "prefs": None, "plan": None, "budget": None,
    "violations": [], "pending": None, "history": [], "flash": "",
    "itinerary_id": "", "maps": {},
}

CSS = """
:root{--fg:#1f2328;--muted:#6a737d;--line:#d8dee4;--bg:#f6f8fa;--acc:#0969da;--warn:#9a6700}
*{box-sizing:border-box}
body{margin:0;padding:24px;font:15px/1.6 -apple-system,"Segoe UI","Microsoft YaHei",sans-serif;color:var(--fg);max-width:1080px}
h1{font-size:22px;margin:0 0 4px}h2{font-size:17px;margin:28px 0 10px}h3{font-size:15px;margin:18px 0 8px}
.sub{color:var(--muted);margin:0 0 18px}
form{background:var(--bg);border:1px solid var(--line);border-radius:8px;padding:14px;margin:0 0 16px}
textarea,input,select{font:inherit;padding:7px 9px;border:1px solid var(--line);border-radius:6px;background:#fff}
textarea{width:100%;resize:vertical}
button{font:inherit;padding:7px 14px;margin:8px 8px 0 0;border:1px solid var(--line);border-radius:6px;background:#fff;cursor:pointer}
button.primary{background:var(--acc);border-color:var(--acc);color:#fff}
table{border-collapse:collapse;width:100%;font-size:14px;margin:6px 0 12px}
th,td{border:1px solid var(--line);padding:6px 8px;text-align:left;vertical-align:top}
th{background:var(--bg);font-weight:600}
.flash{background:#ddf4ff;border:1px solid #54aeff;border-radius:6px;padding:9px 12px;margin:0 0 16px}
.err{color:#cf222e}.warn{color:var(--warn)}.muted{color:var(--muted);font-size:13px}
.tag{display:inline-block;background:var(--bg);border:1px solid var(--line);border-radius:10px;padding:0 7px;font-size:12px;margin-right:4px}
img.map{width:100%;max-width:760px;border:1px solid var(--line);border-radius:6px;margin:4px 0}
.diff-removed{color:#cf222e}.diff-added{color:#1a7f37}
ul{margin:6px 0 12px;padding-left:22px}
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


# ------------------------------------------------------------------ 片段渲染
def _plan_html() -> str:
    plan, prefs = STATE["plan"], STATE["prefs"] or {}
    if plan is None:
        return ""
    budget, violations = STATE["budget"], STATE["violations"]
    out = ["<h2>行程单</h2>"]
    out.append(f"<p class='muted'>{_esc(plan.city)} · {_esc(plan.start_date)} ~ {_esc(plan.end_date)}"
               f" · {plan.days} 天 · 节奏 {_esc(PACE_LABEL.get(plan.pace, plan.pace))} · 偏好 "
               f"{_esc('、'.join(prefs.get('preferences') or ['未指定']))}</p>")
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
        out.append(f"<p class='muted'>当日门票 {dp.ticket_total:.0f} 元，体力累计 {dp.intensity_sum}</p>")
        png = STATE["maps"].get(dp.date)
        if png:
            out.append(f"<img class='map' src='/export/{urllib.parse.quote(png)}' alt='第 {i} 天路线图'>")
            out.append(f"<p class='muted'>第 {i} 天路线示意：标记按行程顺序编号，底图为高德静态地图。</p>")

    out.append("<h2>预算核算</h2><table><tr><th>项目</th><th>金额</th><th>说明</th></tr>")
    out.append(f"<tr><td>门票</td><td>{budget['tickets']['known']:.0f} 元</td>"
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
    return "\n".join(out)


def _replan_form_html() -> str:
    plan = STATE["plan"]
    if plan is None:
        return ""
    names = _site_names(plan.city_id)
    days = "".join(f"<option value='{i}'>{i + 1}</option>" for i in range(plan.days))
    kinds = "".join(f"<option value='{k}'>{v}</option>" for k, v in KIND_LABEL.items())
    options = "".join(f"<option value='{_esc(n)}'>{_esc(n)}</option>" for n in names)
    return f"""
<h2>动态重规划</h2>
<form method="post" action="/replan">
  <select name="kind">{kinds}</select>
  <select name="day">{days}</select>
  <select name="target"><option value="">（闭馆/加点用）选择景点</option>{options}</select>
  <input name="value" placeholder="天气情况，如：雨" style="width:180px">
  <button class="primary">生成新方案（先预览，不生效）</button>
</form>
<p class="muted">天气与临时闭馆属于外部事件，由你告知；预算超支可由系统自动检测。</p>
"""


def _pending_html() -> str:
    pending = STATE["pending"]
    if not pending:
        return ""
    result = pending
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
    out.append("""
<form method="post" action="/confirm"><button class="primary">确认生效</button></form>
<form method="post" action="/dismiss"><button>放弃</button></form>
""")
    return "\n".join(out)


def page(extra: str = "") -> str:
    flash = f"<div class='flash'>{_esc(STATE['flash'])}</div>" if STATE["flash"] else ""
    undo = ""
    if STATE["history"]:
        undo = ("<form method='post' action='/undo'><button>撤销上一次重规划"
                f"（{len(STATE['history'])} 步可回滚）</button></form>")
    text = _esc(STATE["text"])
    return f"""<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">
<title>旅游规划智能体 · 演示</title><style>{CSS}</style></head><body>
<h1>旅游规划智能体 · 演示</h1>
<p class="sub">偏好解析 → 带来源的候选检索 → CSP 排程 → 预算核算 → 动态重规划</p>
{flash}
<form method="post" action="/plan">
  <textarea name="text" rows="2">{text}</textarea>
  <button class="primary">生成行程</button>
</form>
{extra}{_plan_html()}{_replan_form_html()}{_pending_html()}{undo}
<p class="muted">AI 生成，仅供参考。价格与开放时间只来自核录数据，缺失显示「未核实」；通勤未配高德 Key 时为估算值；出行前请以官方渠道实时信息为准。</p>
</body></html>"""


# ------------------------------------------------------------------ 动作
def action_plan(form: Dict[str, str]) -> None:
    text = (form.get("text") or "").strip() or DEMO_TEXT
    STATE["text"] = text
    result = build(text=text, offline=False)
    if "error" in result:
        STATE.update({"plan": None, "pending": None,
                      "flash": "无法排程：" + result["error"]})
        return
    STATE.update({"prefs": result["prefs"], "plan": result["plan"],
                  "budget": result["budget"], "violations": result["violations"],
                  "pending": None, "history": []})
    STATE["itinerary_id"] = memory.save(result["prefs"], result["plan"])
    STATE["maps"] = make_maps(result["plan"])
    STATE["flash"] = "已生成行程并写入记忆层（" + STATE["itinerary_id"] + "）"


def action_replan(form: Dict[str, str]) -> None:
    plan, prefs = STATE["plan"], STATE["prefs"]
    if plan is None:
        STATE["flash"] = "请先生成行程"
        return
    trigger = Trigger(kind=form.get("kind") or "weather",
                      day_index=int(form.get("day") or 0),
                      target=(form.get("target") or "").strip(),
                      value=(form.get("value") or "").strip())
    STATE["pending"] = replan(plan, prefs, trigger)


def action_confirm() -> None:
    pending = STATE["pending"]
    if not pending or not pending.ok:
        STATE["flash"] = "没有待确认的新方案"
        return
    STATE["history"].append(STATE["plan"])
    STATE["plan"] = pending.new_plan
    STATE["budget"] = pending.budget_after
    STATE["violations"] = validate_plan(pending.new_plan, pending.budget_after, STATE["prefs"])
    STATE["maps"] = make_maps(pending.new_plan)
    memory.save(STATE["prefs"], pending.new_plan, replanned=1,
                feedback=pending.trigger.label())
    STATE["pending"] = None
    STATE["flash"] = "新方案已生效，原方案已保留可回滚"


def action_undo() -> None:
    if not STATE["history"]:
        STATE["flash"] = "没有可回滚的方案"
        return
    STATE["plan"] = STATE["history"].pop()
    STATE["budget"] = estimate(STATE["plan"], STATE["prefs"])
    STATE["violations"] = validate_plan(STATE["plan"], STATE["budget"], STATE["prefs"])
    STATE["pending"] = None
    STATE["flash"] = "已回滚到上一版方案"


class Handler(BaseHTTPRequestHandler):
    server_version = "TraPlan/0.4"

    def log_message(self, fmt: str, *args) -> None:      # 精简日志
        print("  " + fmt % args)

    def _send(self, body: str, status: int = 200, ctype: str = "text/html; charset=utf-8") -> None:
        data = body.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _redirect(self) -> None:
        self.send_response(303)
        self.send_header("Location", "/")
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
        path = self.path.split("?")[0]
        if path.startswith("/export/"):
            # 只允许 export 目录下的文件名，防目录穿越
            self._send_file(ROOT / "export" / Path(urllib.parse.unquote(path)).name)
            return
        if path in ("/", "/index.html"):
            self._send(page())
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
            self._send(page("<p class='err'>页面不存在</p>"), status=404)

    def do_POST(self) -> None:
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length).decode("utf-8")
        form = {k: v[0] for k, v in urllib.parse.parse_qs(raw).items()}
        path = self.path.split("?")[0]
        try:
            if path == "/plan":
                action_plan(form)
            elif path == "/replan":
                action_replan(form)
            elif path == "/confirm":
                action_confirm()
            elif path == "/undo":
                action_undo()
            elif path == "/dismiss":
                STATE["pending"] = None
                STATE["flash"] = "已放弃新方案，原方案不变"
            else:
                self._send(page("<p class='err'>未知操作</p>"), status=404)
                return
        except Exception as exc:                    # 演示页不隐藏错误
            STATE["flash"] = f"处理失败：{exc}"
        self._redirect()


def main() -> None:
    ap = argparse.ArgumentParser(description="旅游规划智能体 Web 入口（零依赖）")
    ap.add_argument("--port", type=int, default=8000)
    ap.add_argument("--host", default="127.0.0.1")
    args = ap.parse_args()
    server = ThreadingHTTPServer((args.host, args.port), Handler)
    print(f"Web 入口已启动：http://{args.host}:{args.port}  （Ctrl+C 停止）")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n已停止")


if __name__ == "__main__":
    main()
