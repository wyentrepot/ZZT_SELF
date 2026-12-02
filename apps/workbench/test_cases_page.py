"""REQS-0042 §3.7 UI-1..7：用例库页面的契约。

静态断言（不启浏览器、不连后端）：页面文件存在、导航表口径、
页面引用的静态资源真实存在、主题只用 var(--color-*) 令牌、
四态着色与断点可视化的 DOM 约定齐全、API 未挂载时降级路径存在；
另加一条无浏览器运行时冒烟（node + 最小 DOM 桩，见 testdata/cases_smoke.js）。
"""

import re
import shutil
import subprocess
from pathlib import Path

import pytest

APP_DIR = Path(__file__).resolve().parent
STATIC = APP_DIR / "static"
PAGE_DIR = STATIC / "pages" / "cases"
HTML_PATH = PAGE_DIR / "cases.html"
JS_PATH = PAGE_DIR / "cases.js"
APP_JS_PATH = STATIC / "app.js"
SMOKE_PATH = APP_DIR / "testdata" / "cases_smoke.js"

RAW_COLOR = re.compile(r"#[0-9a-fA-F]{3,8}\b|\b(?:rgb|rgba|hsl|hsla)\s*\(")
COLOR_TOKEN_USE = re.compile(r"var\(--color-[a-z0-9-]+")


def html_text() -> str:
    return HTML_PATH.read_text(encoding="utf-8")


def js_text() -> str:
    return JS_PATH.read_text(encoding="utf-8")


def app_js_text() -> str:
    return APP_JS_PATH.read_text(encoding="utf-8")


# ---------- UI-1 页面与导航 ----------


def test_cases_page_files_exist():
    assert HTML_PATH.is_file(), "缺少 apps/workbench/static/pages/cases/cases.html"
    assert JS_PATH.is_file(), "缺少 apps/workbench/static/pages/cases/cases.js"
    html = html_text()
    assert "用例库" in html
    # 引用必须带版本号（2026-11-30）：cases.html 曾漏带 ?v=，后端修好而浏览器
    # 还在跑旧 JS，表现为"改了代码页面没变"。这里只要求 cases.js 带 ?v=，
    # 具体版本串允许随改动递增。
    assert re.search(r'src="cases\.js\?v=[^"]+"', html), (
        "cases.js 引用必须带 ?v= 版本号，避免浏览器缓存旧脚本")


def test_nav_registers_cases_page():
    app = app_js_text()
    assert '"/static/pages/cases/cases.html"' in app
    assert '{ id: "cases", title: "用例库"' in app
    # 分组归属：与 trace/dict/scenario 同组（辅助）
    assert '{ name: "辅助", pages: ["trace", "dict", "scenario", "cases"] }' in app
    # 图标表里有对应条目（否则侧栏渲染成空白图标）
    assert "cases:" in app


def test_nav_no_longer_lists_autotest():
    app = app_js_text()
    # D2-11：旧「自动测试」页从导航移除……
    assert "自动测试" not in app
    assert '"/static/pages/autotest/autotest.html"' not in app
    assert '"autotest"' not in app
    # ……但页面文件本身保留、不删（回归保护）
    assert (STATIC / "pages" / "autotest" / "autotest.html").is_file()


def test_page_referenced_static_assets_exist():
    html = html_text()
    refs = re.findall(r'(?:href|src)="(/static/[^"]+)"', html)
    assert refs, "页面没有引用任何 /static 资源"
    for ref in refs:
        rel = ref[len("/static/"):]
        target = STATIC / rel
        assert target.is_file(), f"页面引用的静态资源不存在：{ref}"


# ---------- UI-7 主题合规 ----------


def test_theme_tokens_only_no_raw_colors():
    for name, text in (("cases.html", html_text()), ("cases.js", js_text())):
        raw = RAW_COLOR.findall(text)
        assert not raw, f"{name} 出现裸色值（只允许 var(--color-*) 令牌）：{sorted(set(raw))}"
    html = html_text()
    assert "/static/tokens-v2.css" in html
    assert "/static/tokens.css" not in html
    assert COLOR_TOKEN_USE.search(html), "页面样式里没有使用任何 var(--color-*) 令牌"


def test_theme_boot_script_follows_shell_contract():
    html = html_text()
    # 与 autotest/simeter 同口径：先按白名单恢复保存的主题，再接收壳广播
    assert 'localStorage.getItem("wb-theme")' in html
    assert "document.documentElement.dataset.theme" in html
    assert "wb-theme-change" in html
    assert "--theme-registry" in html


# ---------- UI-1 用例列表 ----------


def test_case_list_rows_are_minimal_with_expandable_detail():
    """清单卡片 144 台账极简口径（2026-11-25 用户裁决：「只用显示用例名即可」）。

    覆盖行为说明（改前 8 层卡面 → 改后 收敛为 用例名 + 一句话描述 + 展开箭头）：
    ① 卡面只渲染用例名（id 收进悬浮提示 title 属性）与声明 description 一句话描述
       （.case-sum 描述行；后端未透传 / 与用例名相同时不渲染，卡片退为「名 + 箭头」）；
    ② 反向守卫：步数芯片（n 步）、业务动作链摘要、分类标签组（case-cat/.tag）从卡面
       与样式表一并移除，不新增任何视觉元素；
    ③ 步骤 do/expect 只进展开区：data-hook="case-steps" 默认 hidden、「期望：」文案保留；
    ④ kind 徽标收敛为一枚低调徽标：kindBadge 词典与三态文案保留（徽标说明删除的
       既有守卫沿用），卡面仅 scenario / setup 渲染，回归（默认态）不亮徽标；
    ⑤ step_count 仍在数据层（normCase 归一化 + 「排序：步骤数」），只是不再上卡面。
    """
    js = js_text()
    html = html_text()
    assert 'data-hook="case-list"' in html
    # ① 卡面 = 用例名 + 一句话描述 + 展开箭头
    assert "item.description" in js, "normCase 必须读取声明 description 字段"
    assert 'class="case-sum"' in js and "case-title" in js, "卡片缺少描述行/用例名"
    assert '"▸"' in js and '"▾"' in js, "展开入口必须是箭头（展开/收起两态）"
    # ② 反向守卫：堆叠信息层确实从卡面与样式表移除
    assert "步</span>" not in js, "步数芯片应从卡面移除"
    assert "stepSummary" not in js and "STEP_ACTION" not in js, "业务动作链摘要应整体移除"
    assert "case-cat" not in js and 'class="tag"' not in js, "分类标签组应从卡面移除"
    assert ".case-cat" not in html and ".tag{" not in html and ".case-steps{" not in html, (
        "已删元素的样式规则应一并移除"
    )
    # ③ 步骤 do / expect 只进展开区（展开区保留原文，不裁剪排查信息）
    assert 'data-hook="case-steps"' in js
    assert "step.expect" in js
    assert "期望：" in js
    # ⑤ step_count 保留在数据层
    assert "step_count" in js


# ---------- D10-2 分类分组与筛选 ----------


def test_category_dimensions_and_filters():
    js = js_text()
    html = html_text()
    for dim in ("usage", "domain", "scene", "region"):
        assert f'"{dim}"' in js
        assert f'id="f-{dim}"' in html
    assert 'id="f-protocol"' in html
    assert 'id="group-by"' in html
    # 取值口径（D10-2）
    assert "common" in js and "normal" in js and "rare" in js
    assert '"CCO"' in js and '"STA"' in js and '"ECU"' in js and '"bench"' in js
    assert "组网" in js and "抄表" in js
    assert "国网通用" in js and "南网通用" in js


def test_category_missing_falls_back_to_uncategorized():
    """分类缺失 → 「未分类」兜底（144 极简后：兜底只在分组/筛选维度，不上卡面）。

    覆盖行为说明：卡面分类标签组（含卡面「未分类」标签 data-hook="uncategorized"）
    已按 2026-11-25 用户裁决随标签组整体移除；「未分类」兜底保留在分组渲染
    （data-group 组头，未分类组仍排最后可见）与筛选下拉（fillFilter / rail 末项），
    用例仍可见、可筛、可分组（不过滤掉）。
    """
    js = js_text()
    assert "未分类" in js
    # 缺失的维度返回空串 → 归入「未分类」，用例仍可见（不过滤掉）
    assert 'return UNCAT_LABEL;' in js
    assert 'data-hook="uncategorized"' not in js, "卡面未分类标签应随分类标签组移除"
    assert 'data-group="' in js  # 分组渲染仍会输出该组
    assert "UNCAT" in js and "fillFilter(" in js, "筛选下拉仍保留未分类兜底"


def test_default_sort_order_is_usage_domain_scene_title():
    js = js_text()
    # 只看「默认排序」那一段：先用常用度，再设备域，再场景，最后名称兜底
    block = js[js.index("// 默认排序（D10-2）"):]
    block = block[: block.index("\n    };")]
    order = ["USAGE_ORDER", "DOMAIN_ORDER", "SCENE_ORDER", "localeCompare"]
    positions = [block.index(token) for token in order]
    assert positions == sorted(positions), "默认排序必须是 常用度 → 设备域 → 场景 → 名称"
    assert 'sort === "steps"' in js and 'sort === "name"' in js


# ---------- UI-2 台架就绪横幅 ----------


def test_bench_banner_and_run_gating():
    js = js_text()
    html = html_text()
    assert "/api/cases/bench" in js
    assert 'data-hook="bench-ports"' in html
    assert 'data-hook="bench-facts"' in html
    assert 'data-hook="bench-reasons"' in html
    # 三态事实取值 + 端口 usable/errors
    assert "usable" in js and "errors" in js
    assert '"yes"' in js and '"no"' in js and '"unknown"' in js
    # 不满足 → 置灰运行按钮 + 逐项原因
    assert "function gate()" in js
    assert "disabled = !decision.ok" in js
    assert "台架未就绪" in js


def test_bench_banner_collapses_when_ready_and_autoexpands_when_blocked():
    """工位 E 反馈 2/3：就绪态横幅收成一行「✓ 就绪」+「▸ 详情」；不就绪才自动展开。

    覆盖行为说明（收起 ≠ 删除）：口状态 / 事实芯片 / 逐项原因整体搬进 `bench-details`
    折叠容器，元素与数据渲染全部保留（可展开、可断言）；原「运行闸门：5 口可用 +
    必需事实成立」说明文字删除（反馈 5 删冗余说明）。本用例新增三条实质断言替代旧的
    「芯片平铺在默认区」的隐含预期：
    ① 详情容器 + 展开/收起按键存在且默认 hidden；
    ② 折叠口径 = 不就绪自动展开（blocked），用户点过「详情」以用户为准；
    ③ 事实芯片默认不进横幅一行（反馈 3：默认不展示任何事实芯片）。
    """
    js = js_text()
    html = html_text()
    # ① 详情折叠容器 + 按键（默认收起：hidden）
    assert 'data-hook="bench-details"' in html and " hidden" in html.split('data-hook="bench-details"')[1][:200]
    assert 'data-hook="bench-detail-toggle"' in html
    assert 'aria-controls="bench-details"' in html
    assert "▸ 详情" in js and "▾ 详情" in js, "详情按键必须有展开/收起两个态"
    # ② 自动展开口径：只有不就绪（blocked）才展开；用户选择优先
    assert "benchDetailsOpen" in js
    assert 'S.benchMode === "blocked"' in js, "不就绪（unmet_required 非空 / 口不可用）必须自动展开"
    assert "benchDetailsShouldOpen" in js and "setBenchDetails(" in js
    # ③ 折叠后的芯片仍被渲染（收进折叠 ≠ 不渲染）：bench-ports / bench-facts 的填充逻辑还在
    assert 'data-hook="bench-ports"' in js and 'data-hook="bench-facts"' in js
    # 冗余说明确实删掉（反向守卫，注明覆盖行为：横幅一行不再带任何解释文字）
    for gone in ("运行闸门：5 口可用", "口全通 · ", "条关键事实成立"):
        assert gone not in js and gone not in html, f"冗余说明未删除：{gone}"


def test_bench_banner_renders_immediately_marks_probing_and_polls():
    """横幅慢修（2026-11-25）：秒开契约。

    覆盖行为说明：后端 /api/cases/bench 改为进程级缓存 + stale-while-revalidate 后，
    页面侧三条守卫——
    ① loadBench 拿到快照**立即渲染横幅**（不等 loadCases/loadSuites 的 Promise.all），
       stale / 占位快照也先渲染（端口芯片可见）；
    ② stale=true 时显示轻量「事实检测中…」徽标（bench-probing），不阻塞清单/按钮渲染，
       闸门口径（ready 置灰）不变；
    ③ 每 30s 自动重取 bench 更新横幅（后台刷新写完缓存后下一轮自动取回真结论），
       页面隐藏（document.hidden）时跳过本轮。
    """
    js = js_text()
    html = html_text()
    # ① 快照先渲染：loadBench 成功/失败两条路径都落 renderBench()
    assert "computeBench();\n      renderBench();" in js.replace("\r\n", "\n"), \
        "loadBench 必须拿到快照立即渲染横幅（不等其余加载）"
    # ② stale 徽标：元素在 html、状态位与渲染在 js
    assert 'id="bench-probing"' in html and "事实检测中…" in html
    assert "S.benchStale" in js and "bench.stale === true" in js
    assert 'probingEl.hidden = !S.benchStale' in js
    # ③ 30s 自动轮询 + 页面隐藏跳过
    assert "setInterval" in js and "30000" in js, "必须有 30s bench 自动轮询"
    assert "document.hidden" in js, "页面隐藏时应跳过轮询"


# ---------- UI-3 勾选 → 存方案 → 刷新恢复 ----------


def test_selection_survives_reload_via_suite_and_localstorage():
    js = js_text()
    html = html_text()
    assert 'id="btn-save-suite"' in html
    assert "/api/cases/suites" in js
    assert 'id="suite-select"' in html
    assert "restoreState" in js
    assert 'localStorage.setItem(STORE_KEY' in js
    assert 'var STORE_KEY = "wb-cases-state"' in js
    assert "suite_id" in js


# ---------- REQS-0044 工位 E：默认参数入口（反馈 4） ----------


def test_defaults_entry_modal_and_save_flow():
    """默认参数：一行当前默认 +「修改」；小表单保存走 PUT，成功后刷新默认值显示。

    覆盖行为说明：原工具条上的逐轮覆盖输入框 p-meter-addr **移除**（工位 E 反馈 5
    「默认信息没有改动的地方」——默认值改由 config/case_defaults.json 承载，运行参数
    不再平铺第二个入口；collectParams 保留但恒空，运行能力不回退）。表单键与业务文案
    全部来自 GET /api/cases/defaults 下发（后端白名单 = config 里已存在的键），页面
    **不造键**：「STA 通信地址」等无配置键的项不得在前端硬编码。
    """
    js = js_text()
    html = html_text()
    # 入口：一行默认值 + 修改按键（后端 404 时整行隐藏，不占默认视图）
    assert 'data-hook="defaults-line"' in html and " hidden" in html
    assert 'data-hook="defaults-edit"' in html
    assert 'id="defaults-text"' in html
    assert "默认参数：" in js, "入口一行必须以「默认参数：」开头"
    # 小表单 + 保存链路
    assert 'data-hook="defaults-modal"' in html
    assert 'id="defaults-form"' in html
    assert 'id="defaults-save"' in html and 'id="defaults-cancel"' in html
    assert '"GET", "/api/cases/defaults"' in js
    assert '"PUT", "/api/cases/defaults"' in js
    assert "values: values" in js, "PUT 请求体必须是 {values: {...}}"
    assert "renderDefaults();" in js and "保存成功后刷新页面默认值显示" in js
    # 键与文案都吃后端下发的 items（label 由后端给），前端不维护键表、不造键
    assert "S.defaults = arr(obj(data).items)" in js
    assert 'data-key="\' + esc(item.key)' in js, "表单 input 必须带后端下发的 data-key"
    # 反向守卫：前端不得出现任何硬编码配置键/造出来的键
    for invented in ("sta_addr", "sta通信地址", "STA 通信地址", "p-meter-addr"):
        assert invented not in js and invented not in html, f"前端硬编码/残留键：{invented}"
    # 逐轮覆盖输入框确实移除，collectParams 不再读任何输入框
    assert 'id="p-meter-addr"' not in html
    assert "function collectParams()" in js
    assert "meter_addr = input.value" not in js


# ---------- 工位 E 反馈 5：删冗余说明（反向守卫） ----------


def test_redundant_explanations_are_gone():
    """图例 / 大段解释 / 徽标说明删除；初始视图只留【清单 + 运行 + 结果】。

    覆盖行为说明：以下文字从默认视图删除（有的连 title 悬浮说明一起删）；
    被删文字承载的信息保留在原能力里——产品通过率分母口径在「台架准备 n 项
    （不计入分母）」芯片里仍可见，历史运行入口文字与下拉保留。
    """
    js = js_text()
    html = html_text()
    for gone in (
        "点击卡片展开步骤",                       # listbar 说明
        "防「永真用例」",                         # sumbar 大段解释
        "setup 行不计入产品通过率分母（REQS-0044",  # sumbar 解释（芯片短文案保留）
        "（REQS-0044 §4.4）",                     # 证据路径 title 里的文档引用
        "常驻回归（计入产品通过率）",               # kind 徽标悬浮说明
        "一次性方案验证（不进回归方案）",
        "台架准备型流程（不计入产品通过率）",
    ):
        assert gone not in js and gone not in html, f"冗余说明未删除：{gone}"
    # 历史运行入口 title 里的 API 细节（用户可见口径已删；js 内部代码注释不属用户层，不查）
    assert "GET /api/cases/runs?limit=10" not in html
    assert "（GET /api/cases/runs/{run_id}）" not in html
    # 徽标本身保留（删的是说明，不是徽标）；144 极简口径（工位 S，2026-11-25）再把
    # 卡面收敛为一枚低调徽标：词典与三态文案仍在 js，仅 scenario/setup 渲染（回归不亮）
    assert "kind-badge" in js and '"回归"' in js and '"场景"' in js and '"台架准备"' in js
    # 汇总条芯片短文案仍在（承载分母口径的一句话）
    assert "台架准备 " in js and "（不计入分母）" in js


# ---------- UI-4 两级运行 + 轮询 ----------


def test_two_level_run_and_job_polling():
    js = js_text()
    html = html_text()
    assert 'data-hook="run-now"' in html
    assert 'data-hook="run-suite"' in html
    assert "/api/cases/run" in js
    assert "suite_id" in js and "case_ids" in js
    assert "/api/cases/jobs/" in js
    assert "setTimeout(pollJob" in js
    assert 'data-hook="job-panel"' in html


def test_job_panel_single_line_and_collapsed_done():
    """工位 E 反馈 1：运行中只显示单行进度；完成后自动收起为一行，点击该行才展开。

    覆盖行为说明（收起 ≠ 删除）：
    - 运行中单行 = 方案名（job-line）+ 进度 n/m + 当前用例名（job-progress-line）；
      原进度条 / job-current / 逐卡结果全部保留在 job-collapsible 里（展开可见）；
    - 终态自动收起一行 = ✔/✘（jobDoneGlyph）+ run_id + verdict + 耗时（job-done-line）；
    - 点击 job-collapsed 才展开（setJobExpanded），且仅终态可点（S.jobTerminal）；
    - job 终态**不再整页自动跳转**结果视图：renderRunReport 改由「查看完整报表」
      （btn-open-report → loadRun）与历史运行下拉进入——结果视图本身保留（六列表 +
      汇总条 + 开发者详情一个不少，见 test_report_card_dom_hooks / test_two_level_run）。
    """
    js = js_text()
    html = html_text()
    # 单行结构：折叠行 + 运行中进度短语 + 终态一行
    assert 'data-hook="job-collapsed"' in html and 'role="button"' in html
    assert 'data-hook="job-progress-line"' in html
    assert 'data-hook="job-done-line"' in html
    assert 'data-hook="job-collapsible"' in html and "hidden" in html
    # 运行中单行 = 方案名 + 进度 n/m + 当前用例名
    assert "进度 " in js and 'done + "/" + total' in js and "　当前：" in js
    # 终态自动收起 + 一行内容四要素
    assert "function collapseJobDone(" in js
    assert "function jobDoneGlyph(" in js
    assert '"✔"' in js and '"✘"' in js
    assert "duration_seconds" in js, "终态一行须带耗时"
    assert "setJobExpanded(false)" in js, "完成后必须自动收起"
    # 点击该行才展开（且仅终态可展开；运行中保持单行）
    assert "S.jobTerminal" in js
    assert 'if (!S.jobTerminal) return;' in js
    assert "setJobExpanded(!S.jobExpanded)" in js
    # 结果视图入口保留：查看完整报表 → loadRun（按 run_id 打开 Excel 式结果视图）
    assert 'data-hook="job-open-report"' in html
    assert 'openReport.onclick = function () { loadRun(clean(job.run_id)); };' in js
    # 终态不再自动跳转结果视图（旧的 renderRunReport(job) 自动切换已按工位 E 口径移除）
    assert "renderRunReport(job);" not in js, "job 终态不得自动整页切结果视图（改为收起一行）"


# ---------- UI-5 断点可视化 ----------


def test_breakpoint_visualization_fields():
    js = js_text()
    for field in ("failed_block", "blocked_block", "unmet_facts", "self_healed"):
        assert field in js, f"断点可视化缺少字段 {field}"
    assert 'data-hook="breakpoint"' in js
    assert 'class="bp-item bp-failed"' in js
    assert 'class="bp-item bp-blocked"' in js
    assert 'class="bp-item bp-fact"' in js
    assert 'class="bp-item bp-heal"' in js
    # 问题块在步骤表里高亮
    assert "is-problem" in js


# ---------- UI-6 四态着色 ----------


def test_four_state_verdict_coloring():
    js = js_text()
    html = html_text()
    for cls in ("verdict-pass", "verdict-fail", "verdict-blocked", "verdict-inconclusive"):
        assert f".{cls}" in html, f"缺少四态样式类 .{cls}"
    # 四态语义文案
    for label in ("PASS", "FAIL", "BLOCKED", "INCONCLUSIVE"):
        assert label in js
    assert "台架问题" in html or "台架" in js
    # blocked 用灰（不是红/绿）：配色取自中性令牌
    blocked_rule = [line for line in html.splitlines() if line.startswith(".verdict-blocked")]
    assert blocked_rule, "缺少 .verdict-blocked 样式规则"
    assert "var(--color-fg-muted)" in blocked_rule[0]
    assert "var(--color-status-fail)" not in blocked_rule[0]
    # inconclusive 用 warn（黄）语义令牌
    inconclusive_rule = [line for line in html.splitlines() if line.startswith(".verdict-inconclusive")]
    assert inconclusive_rule, "缺少 .verdict-inconclusive 样式规则"
    assert "var(--color-status-warn)" in inconclusive_rule[0]


# ---------- 后端未就绪时优雅降级 ----------


def test_graceful_degradation_when_api_missing():
    js = js_text()
    html = html_text()
    assert "后端未就绪" in js
    assert "error.status === 404" in js  # 404 单独识别，不当成白屏
    assert 'data-hook="api-state"' in html
    # 轮询 404 时停止而不是无限重试
    assert "已停止轮询" in js


# ---------- 守卫：旧「自动测试」逻辑不许被粘回用例库页 ----------


def test_cases_page_has_no_autotest_leftovers():
    """REQS-0042 D2-11：旧「自动测试」页只是保留文件，不许把它的逻辑粘回用例库。

    导航注册的反向断言在 test_app.py；这里守住页面自身——pages/cases/ 下
    任何文件都不应再出现 autotest 字样（旧页的 /api/autotest/* 调用、旧钩子等）。
    """
    leftovers = []
    for path in sorted(PAGE_DIR.rglob("*")):
        if not path.is_file():
            continue
        text = path.read_text(encoding="utf-8")
        if "autotest" in text.lower():
            leftovers.append(path.name)
    assert not leftovers, f"pages/cases/ 残留旧「自动测试」引用：{leftovers}"


# ---------- REQS-0042 v11 D11-1..3 报告式呈现 ----------

REPORT_DEFAULT_BEGIN = "报告卡默认区 BEGIN"
REPORT_DEFAULT_END = "报告卡默认区 END"
# D11-2 点名的内部块名（含事实 id）：默认展示区一个都不许出现
BLOCK_IDS = (
    "archive.add",
    "nwk.topology",
    "meter.read_645",
    "meter.addr_probe",
    "reset.sta",
    "fix.simcon_session",
    "fix.simeter_session",
    "archive.contains",
    "nwk.nodes_online_min",
    "bench.sta_online",
)


def report_default_region() -> str:
    """取 cases.js 里「报告卡默认区」标记之间的源码（默认展示区的 DOM 模板都在这段）。"""
    js = js_text()
    assert REPORT_DEFAULT_BEGIN in js, "cases.js 缺少「报告卡默认区 BEGIN」反向守卫标记"
    assert REPORT_DEFAULT_END in js, "cases.js 缺少「报告卡默认区 END」反向守卫标记"
    start = js.index(REPORT_DEFAULT_BEGIN)
    start = js.index("\n", start) + 1          # 从标记行之后开始
    end = js.index(REPORT_DEFAULT_END)
    return js[start:end]


def test_report_card_dom_hooks():
    """D11-1：每条用例一张报告卡——标题行 / 原因行 / 证据行 / 开发者详情折叠。"""
    js = js_text()
    html = html_text()
    for hook in ("case-report", "report-headline", "report-reasons", "report-evidence", "dev-details"):
        assert f'data-hook="{hook}"' in js, f"报告卡缺少钩子 data-hook=\"{hook}\""
    # 逐步明细默认收起（hidden）
    assert 'data-hook="dev-details" hidden' in js, "开发者详情必须默认 hidden（收起）"
    assert 'data-hook="dev-toggle"' in js and "rc-dev-toggle" in js, "开发者详情缺少展开入口"
    # 折叠内仍保留现有 step/block/detail 表（排查口径不回退）
    assert "resultRowsHtml" in js and "run-steps" in js
    assert 'data-hook="breakpoint"' in js
    # 四态标题文案口径
    for text in ("VERDICT_HEAD", "未通过", "台架不具备", "说不清", "PASS"):
        assert text in js, f"报告式标题缺少文案 {text}"
    assert 'clip(reasons.join("；"), TITLE_REASON_MAX)' in js, "非通过结论应拼成人话原因（多条用「；」连接，且标题限长）"
    # 证据路径可点击/可复制
    assert 'data-hook="evidence-path"' in js
    assert "rc-copy" in js and "function copyText" in js
    # 样式沿用四态 token（不新增裸色值），见 test_theme_tokens_only_no_raw_colors
    for token in ("--color-status-pass", "--color-status-fail",
                  "--color-status-warn", "--color-fg-muted"):
        assert f"var({token})" in html, f"报告卡样式未复用令牌 {token}"


def test_report_default_area_never_shows_block_ids():
    """D11-2 反向守卫：默认展示区（dev-details 折叠之外）不得出现任何内部块名。"""
    js = js_text()
    region = report_default_region()
    assert len(region) > 1500, f"报告卡默认区代码段过短，守卫形同虚设：{len(region)} 字符"

    leaked = [block_id for block_id in BLOCK_IDS if block_id in region]
    assert not leaked, f"默认展示区出现内部块名（只允许出现在开发者详情）：{leaked}"
    assert "data-block=" not in region, "默认展示区不许输出 data-block（块名属性）"
    assert 'data-hook="dev-details"' not in region, "开发者详情折叠不应在默认展示区模板里拼接"
    # 卡片模板本身也在被守卫的区间里（否则守卫只是摆设）
    for hook in ("case-report", "report-headline", "report-reasons", "report-evidence"):
        assert f'data-hook="{hook}"' in region, f"报告卡模板 {hook} 不在受守卫的默认区区间内"

    # 块名 → 业务动作的词典确实存在（且按 D11-2 口径翻译），只是不在默认区
    for block_id, label in (
        ("archive.add", "档案下发"),
        ("nwk.topology", "组网"),
        ("meter.read_645", "抄表"),
        ("meter.addr_probe", "绑表（取表地址）"),
    ):
        assert f'["{block_id}", "{label}"]' in js, f"缺少块名翻译 {block_id} → {label}"
    assert "actionLabel(" in region, "默认展示区必须经 actionLabel() 翻成人话"
    assert "function actionLabel(" in js, "缺少块名 → 业务动作的翻译函数"


def test_report_accepts_summary_or_flat_fields():
    """D11-1/D11-3 数据来源：result.summary 对象或平铺 headline/reasons/evidence_paths。"""
    region = report_default_region()
    assert "obj(result.summary)" in region, "未读取 result.summary"
    for field in ("headline", "reasons", "evidence_paths"):
        assert field in region, f"未兼容平铺字段 {field}"
    for field in ("result.headline", "result.reasons", "result.evidence_paths"):
        assert field in region, f"未兼容平铺字段 {field}"
    # 证据条目支持 {path, kind, label} 与纯字符串两种形状
    for field in ("entry.path", "entry.kind", "EVIDENCE_KIND"):
        assert field in region, f"证据路径归一化缺少 {field}"
    # summary 里的 reason 单值/数组都要吃
    assert "summary.reason" in region


def test_report_degrades_without_summary():
    """降级：没有 summary 也要出人话、不白屏、不泄漏块 id。"""
    region = report_default_region()
    for field in ("failed_block", "blocked_block", "unmet_facts", "skipped_reason"):
        assert field in region, f"降级逻辑未消费断点字段 {field}"
    assert "DEV_HINT" in region and "详情见开发者详情" in region
    assert "function sanitizeHuman(" in region, "缺少人话护栏（把混进文案的块 id 换掉）"
    assert "blockReason(" in region and "problemRowReason(" in region
    assert "unmetFactReasons(" in region
    # 标题永远有兜底：没有用例名/结论也不许白屏
    assert '"未命名用例"' in region
    assert "function reportHeadline(" in region
    # 证据行没路径时给一句人话，而不是空白
    assert "证据路径未提供" in region


def test_report_reason_is_single_sentence():
    """① 原因行只保留一句人话：截到「——」/「（」前，单条 ≤40 字，最多 3 条；全文只进开发者详情。"""
    region = report_default_region()
    for token in ("REASON_MAX", "TITLE_REASON_MAX", "oneLineReason", "tightenReason", "clip"):
        assert token in region, f"缺少原因收敛能力：{token}"
    assert '"——"' in region and '"（"' in region and '"；"' in region
    # 已知后缀收敛：组网：明确不足 → 组网未完成
    assert 'return match[1] + "未完成"' in region
    # summary.reasons 优先（后端已做人话映射），没有才走降级收敛
    assert "if (summary.reasons.length)" in region
    assert "clip(sanitizeHuman(item), REASON_MAX)" in region
    assert "oneLineReason(item)" in region
    # 最多 3 条；其余（含块层原始 detail）折叠进开发者详情
    assert ".slice(0, 3)" in region
    assert "allReasons.length > 3" in js_text()
    assert "全部原因" in js_text()


def test_bench_banner_humanizes_internal_details():
    """② 台架横幅：默认区只出一句人话；WORKBENCH_BASE / http / 0x / 事实 id 只进开发者详情。"""
    js = js_text()
    html = html_text()
    # 开发者详情折叠（默认收起）与原始明细容器
    assert 'data-hook="bench-dev-details"' in html and " hidden" in html
    assert 'data-hook="bench-dev-toggle"' in html
    assert 'id="bench-raw"' in html
    # 内部词识别 + 一句人话映射
    assert "hasInternalToken" in js and "WORKBENCH_BASE" in js
    assert "台架正忙（上一轮运行未结束）" in js
    assert "function oneLineBenchReason(" in js
    assert "BENCH_REASON_MAX" in js
    assert "scrubInternal" in js and "injected_base_url" in js
    # 事实条只显示人话，id 落在 data-fact（不显示给用户）
    assert "factLabel(fact.id)" in js
    assert 'data-fact="' in js
    assert """'<span class="dot"></span>' + esc(fact.id)""" not in js
    # 原始 errors/detail 落进开发者详情
    assert "S.benchRaw" in js and "rawBox.textContent" in js
    assert 'raw.push("事实 " + fact.id' in js
    assert 'raw.push("端口 " + port.id' in js


def test_list_card_summary_replaced_by_declaration_description():
    """③ 卡面说明行 = 声明 description 一句话（144 台账口径），不再是动作链摘要。

    覆盖行为说明：用户裁决「用例过于啰嗦」——STEP_ACTION / FRAME_TOKEN / stepAction /
    blockChain / stepChain / stepSummary 整套动作链摘要机器移除，卡面说明行改为渲染
    声明的 description 字段；帧标识（11H-F1 等）与 do/expect 原文只进展开区；
    报告区仍依赖的 actionLabel 词典（块名 → 业务动作）不受影响。
    """
    js = js_text()
    for gone in ("STEP_ACTION", "FRAME_TOKEN", "stepAction", "stepChain", "blockChain", "stepSummary"):
        assert gone not in js, f"行内动作链摘要机器应整体移除：{gone}"
    # 卡面说明行吃声明 description
    assert "item.description" in js
    # 展开区仍保留 do/expect 原文（不裁剪排查信息）
    assert 'data-hook="case-steps"' in js and "step.expect" in js


def test_report_summary_is_one_sentence():
    """顶部汇总一句话：本轮 2 例全部通过 / 本轮 1 例通过、1 例未通过（组网超时）。"""
    js = js_text()
    assert "本轮 " in js
    assert '" 例全部通过"' in js
    assert '" 例通过"' in js and '" 例未通过"' in js
    assert '" 例台架不具备"' in js and '" 例说不清"' in js
    # 汇总与卡片共用一套原因口径（reasonList），不另起一套
    assert 'reasonList(result, "fail"' in js


# ---------- 运行时冒烟：node + 最小 DOM 桩跑页面逻辑（无浏览器） ----------


@pytest.mark.skipif(shutil.which("node") is None, reason="需要 node 才能跑用例库页面的逻辑冒烟")
def test_page_logic_smoke():
    """跑 testdata/cases_smoke.js 的 6 条路径：

    ① 后端全 404 → 降级不白屏；② 正常路径（分组/排序/方案恢复/运行/轮询/断点）；
    ③ 台架未就绪 → 运行置灰 + 逐项原因；④ 刷新接回上一轮 job；
    ⑤ 报告卡（后端给 summary 直接渲染 / 不给则降级，默认区无块 id）；
    ⑥ 报告卡（全通过 → 「本轮 N 例全部通过」）。
    断言失败时把 node 的 stdout/stderr 全带进 message，便于定位。
    """
    node = shutil.which("node")
    assert SMOKE_PATH.is_file(), f"缺少冒烟脚本 {SMOKE_PATH}"
    completed = subprocess.run(
        [node, str(SMOKE_PATH), str(JS_PATH)],
        capture_output=True, text=True, encoding="utf-8", timeout=180,
    )
    output = (completed.stdout or "") + (completed.stderr or "")
    assert completed.returncode == 0, "用例库页面逻辑冒烟失败：\n" + output
    assert "SMOKE PASS" in completed.stdout, "冒烟未打印 SMOKE PASS：\n" + output
    # 6 条路径都要有 OK 标记（少跑一条等同静默降级）
    for case in ("后端 404 降级", "正常路径（含断点渲染）", "台架未就绪置灰", "刷新接回上一轮 job",
                 "报告卡（summary 与降级）", "报告卡（全部通过）"):
        assert "OK  " + case in completed.stdout, f"冒烟未覆盖「{case}」：\n" + output
