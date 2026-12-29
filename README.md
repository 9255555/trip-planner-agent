# 旅游规划智能体（AI 大作业 · 选题二）

《数智编程技术基础及应用》个人标志性成果 · 选题二「旅游规划智能体」

| 项目 | 内容 |
|---|---|
| 班级 | 数字经济 2503 |
| 学号 | 1025007507 |
| 姓名 | 杨梓涵 |
| 仓库名 | AI-1025007507-杨梓涵-旅游规划智能体 |

## 一、项目简介

给定出发地、目的地、日期、预算与偏好（亲子 / 摄影 / 美食 / 低强度），智能体输出**可执行级行程单**：偏好结构化 → 带来源的 POI 与票务检索 → 多约束排程（开放时间 / 通勤 / 体力 / 预算）→ 预算核算 → 行程单与预算表，并支持天气突变、景点闭馆、预算超支、临时加点四类触发条件下的**动态重规划**（新旧方案并列对比、用户确认后可回滚）。

**核心承诺（真实性红线）**：价格、营业时间、距离一律来自工具返回并逐条标注 `source_url` 与 `fetched_at`；无法核实的字段输出「未核实」，**模型不得生成价格与营业时间**。

## 二、总体架构

![总体架构](docs/架构图-v1.svg)

六层框架（详见 [docs/architecture.md](docs/architecture.md)）：

| 层 | 职责 | 课程知识单元 |
|---|---|---|
| 感知与理解 | 意图解析、偏好结构化、模糊指令澄清 | 不确定性推理、机器学习（意图抽取） |
| 规划与排程 | 任务分解、CSP 约束建模、最佳优先启发式 + 回溯修复、规则校验、预算核算 | 搜索求解、逻辑与推理 |
| 工具调用 | POI / 天气 / 路线 / 票务检索，唯一数据入口 | 智能体架构（工具调用） |
| 执行与输出 | 行程单、预算表、路线示意、导出与 Web 入口 | — |
| 反思与重规划 | 触发检测、差异对比、确认与回滚 | 智能体架构（反思重试） |
| 记忆 | 偏好、历史反馈、承诺与避雷、澄清记录、写入压缩 | 智能体架构（记忆） |

## 三、功能清单（与架构图编号对应）

| 编号 | 功能 | 输入 | 输出 |
|---|---|---|---|
| ① | 用户输入 | 自然语言指令 / 表单 | 结构化请求 |
| ② | 偏好结构化与可核查检索 | 用户文本 | 偏好 JSON + 带来源的候选 POI/票务 |
| ③ | 多约束排程 | 候选集合 + 约束 | 逐日时间轴 |
| ④ | 动态重规划 | 触发事件 | 新方案 + 新旧差异对比 |
| ⑤ | 行程单与预算表输出 | 时间轴 + 费用 | Markdown 行程单（含逐条来源与获取时间）、逐日路线图、分项预算 |

## 四、目录结构

```
agent/          智能体主流程：解析、规划编排、反思重规划；prompts/ 存提示词模板
tools/          工具层：POI 检索、天气、路线、票务（数据唯一入口）
scheduler/      CSP 约束建模、A*/启发式排序、规则校验
data/           离线样本库（SQLite/JSON）与数据来源说明、schema.sql
docs/           架构说明、架构图、开发日志
tests/          测试用例与结果记录（≥10 条，含对抗输入）
export/         行程单 / 预算表导出
app.py          Web 入口（Gradio），供评审在线实测
```

## 五、运行与部署

当前进度为骨架阶段，运行方式随各里程碑补齐：

```bash
python -m venv .venv
.venv\Scripts\activate
pip install -r requirements.txt

# 1. 生成人工核录表（门票/开放时间逐条到官网核对）
python -m tools.make_verify_sheet --all

# 2. 采集 POI：有高德 Key 则回填地址与坐标（每次调用写入 fetch_log），无 Key 则只建离线骨架
python -m tools.fetch_pois --all            # 需要 AMAP_KEY（写在 .env）
python -m tools.fetch_pois --all --offline  # 无 Key 时

# 3. 把核录表写回数据库
python -m tools.import_verify --city luoyang
python -m tools.import_verify --city nanjing

# 4. 查看候选清单（含核验状态）
python -m tools.demo --city luoyang
python -m tools.demo --city nanjing --tag 室内

# 5. 偏好解析（M2）：自然语言 → 结构化偏好 JSON（缺字段标 missing，模糊项标 ambiguous）
python -m agent.parser --demo                          # 演示输入：2027-01-15~17 洛阳 3 天
python -m agent.parser "洛阳3天，预算2000，带小孩" --offline

# 6. 模糊表述澄清（M2）：「别太累 / 下周 / 随便逛逛」量化并二次确认
python -m agent.clarify "下周去洛阳，别太累，随便逛逛" --offline

# 7. 排程引擎（M3）：偏好 → 逐日时间轴 + 预算核算 + 约束校验
python -m scheduler.plan --demo                 # 演示：2027-01-15~17 洛阳 3 天
python -m scheduler.plan --demo --offline       # 不调 LLM，只用规则解析
python -m scheduler.plan --json --demo --offline

# 8. Web 入口（M4）：零依赖，浏览器里实测「生成 → 重规划 → 确认 / 回滚」
python app.py                 # 打开 http://127.0.0.1:8000
python app.py --port 8080

# 9. 量化评估（M5）：4 项指标一次跑完，输出报告用的 markdown 表
python -m tools.eval --with-llm
```

Web 入口与全部命令行工具只用 Python 标准库；`requirements.txt` 里的第三方包为可选项（Gradio 版本未启用，原因见 [docs/notes.md](docs/notes.md) M4 记录）。

密钥统一通过环境变量注入（`.env` 已在 `.gitignore` 中排除），仓库不含任何 Key：

```
LLM_API_KEY=
LLM_BASE_URL=
LLM_MODEL=
AMAP_KEY=
```

## 六、数据来源

见 [data/数据来源说明.md](data/数据来源说明.md)。原则：只用公开可核查渠道，字段级记录 `source_url` 与 `fetched_at`，采集结果标注 `verified` 状态；不采集任何个人隐私数据。

## 七、进度记录

| 里程碑 | 计划日期 | 状态 |
|---|---|---|
| M0 骨架与架构 | 2026-12-28 | 已完成 |
| M1 数据层与工具层 | 2026-12-30 | 已完成：37 条候选，35 条有门票数据（17 条经官网/政府核实），2 条未核实 |
| M2 偏好解析与澄清 | 2027-01-02 | 已完成：规则 + LLM 双层解析、Schema 校验、模糊项量化与追问，10 条用例（含 2 条对抗）见 [tests/test_parser.md](tests/test_parser.md) |
| M3 排程引擎 | 2027-01-04 | 已完成：CSP 约束建模 + 最佳优先启发式 + 回溯修复，输出逐日时间轴、预算表与约束校验，6 组场景见 [tests/test_scheduler.md](tests/test_scheduler.md) |
| M4 重规划与输出 | 2027-01-06 | 已完成：四类触发（天气/闭馆/超支/加点）+ 新旧方案差异对比 + 确认与回滚 + 记忆层落库；Web 入口零依赖可跑，见 [tests/test_replan.md](tests/test_replan.md) |
| M5 验证与测试 | 2027-01-08 | 已完成：35 条用例（正常 26/边界 6/对抗 3）+ 4 项量化指标 + 5 个失败案例闭环，见 [tests/test_summary.md](tests/test_summary.md) |
| M6 报告与交付 | 2027-01-10 | 待开始 |

## 八、AI 工具使用声明

本项目开发过程中使用 AI 编程助手辅助完成：项目骨架搭建、注释与文档草稿、调试建议。所有 AI 生成的代码与文字均经本人逐项核验、修改与重构，功能实现与仓库代码一致；核心设计（架构分层、约束建模、重规划策略）由本人完成并负责。
