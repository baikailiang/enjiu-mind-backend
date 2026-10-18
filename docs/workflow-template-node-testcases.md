# 模板转换节点（template）说明与测试用例

> 代码位置：`app/core/workflow_engine/executors/aggregator_template.py::TemplateExecutor`
> 前端配置面板：`components/workflow/panels.tsx::TemplatePanel`
> 本文所有「实测」结果均为 2026-10-18 在本地环境通过 `POST /api/v1/workflows/nodes/test` 实跑得到，可直接作为断言值。

## 一、这个节点是做什么的

一句话：**把上游变量按一段文本模板「填进去」，输出一段成品文本。**

它不是「模板引擎生成页面」那种重活，也不是「变量聚合」那种挑一个值，而是**文本拼装**：
你在画布上写一段带占位符的文字，节点运行时把上游节点的输出替换进占位符，产出一段可以直接给用户看、或者直接塞进 LLM 提示词的字符串。

典型场景：

| 场景 | 例子 |
|---|---|
| 拼 LLM 提示词 | 把「知识库检索的 context」+「用户问题」拼成一段完整提示词，交给 LLM 节点 |
| 统一回复文案 | 出口固定话术：「您好，关于{{ topic }}的问题，我们的处理时效是 3 个工作日。」 |
| 兜底默认回复 | 条件分支全都没命中时，用模板节点产出一句默认回复（前端 `dsl.ts` 的告警里就建议这么修） |
| 结构化 → 人话 | 把上游的 JSON/数组渲染成「1. xxx 2. xxx」这种列表文案 |
| 多分支归一 | 几个分支各自产出格式不一的结果，用模板统一成同一种格式再汇聚 |

## 二、执行语义（配置怎么变成输出）

配置项只有两个：

```jsonc
{
  "template": "你好，{{ name }}，你的问题是：{{ q }}",   // Jinja2 模板正文
  "variables": [                                        // 变量映射表
    { "name": "name", "value": "小明" },                 // 字面量
    { "name": "q",    "value": "{{#start_1.query#}}" }   // 引用上游节点输出
  ]
}
```

运行时按这个顺序走：

1. **解析变量值**：对每个 `variables[i].value` 调 `pool.resolve_value()`。
   - 整个值就是一个引用 `{{#node.field#}}` → **保留原始类型**（列表还是列表、对象还是对象、数字还是数字）；
   - 引用混在文本里 `前缀{{#node.field#}}后缀` → 转成字符串拼进去（容器走 JSON）；
   - 纯字面量 → 原样透传。
2. **注入上下文**：以 `name` 为键建一个 dict，作为 Jinja2 的渲染变量。
3. **渲染**：`SandboxedEnvironment(autoescape=False, undefined=StrictUndefined)` 渲染 `template`。
4. **输出**：`outputs = {"output": "<渲染后的字符串>"}`，下游用 `{{#<节点id>.output#}}` 取。

两个关键设定直接决定了它的行为边界：

- **`autoescape=False`**：`<b>x</b>` 原样输出，不会被转义成 `&lt;b&gt;`。这是刻意的——输出要喂给 LLM 和聊天窗口，转义反而坏事。
- **`StrictUndefined`**：模板里写了 `{{ foo }}` 但 `variables` 里没声明 `foo`，**直接报错**，不会静默渲染成空串。宁可失败也不产出「您好，」这种半截文案。

## 三、必须知道的 5 个限制（都是实测踩出来的）

1. **`{{#...#}}` 不能直接写在模板正文里。**
   模板正文是纯 Jinja2，写 `{{#start_1.query#}}` 会得到 `TEMPLATE_SYNTAX_ERROR: unexpected char '#'`。
   正确做法：先在 `variables` 里建一个 `q = {{#start_1.query#}}`，正文里写 `{{ q }}`。
   （UI 上「模板」框的提示是 `Jinja2 语法，如 你好 {{ name }}`，「模板变量」框的提示才是 `字面量或 {{#...#}}`——这个分工是有意的，但很容易看漏。）

2. **`None` 会渲染成字符串 `None`，`True/False` 渲染成 Python 风格。**
   上游某个字段是 `null` 时，`{{ v }}` 得到的是 `None` 四个字母，不是空串。要给用户看的文案必须自己兜底：
   `{{ v if v is not none else '无' }}`。注意 `| default('无')` 对 `None` **不生效**（default 只兜 `Undefined`，`None` 是「有值」）。

3. **变量名必须是合法 Python 标识符，且不要撞 Jinja 内置名。**
   `1abc`、`user-name`、`用户问题` 都会报错；更隐蔽的是 `range`、`dict`、`lipsum` 这类内置名——声明了同名变量会把内置函数覆盖掉，之后模板里调 `range(3)` 直接 `TypeError`。

4. **沙箱拦下划线属性。**
   `{{ ''.__class__ }}` 会报 `access to attribute '__class__' of 'str' object is unsafe`。这是安全设计（模板内容完全由用户 DSL 提供，且跑在引擎主进程里），不是 bug。正常写模板碰不到。

5. **「缺 `template` 字段」只有运行 / 发布才拦，创建不拦。**
   真机实测：`POST /workflows` 带一个没有 `template` 字段的模板节点，**返回 200 创建成功**；同一张图 `POST /workflows/{id}/run` 与 `/publish` 才返回
   `400 图 DSL 校验失败：模板转换节点 xx 缺少 template 配置`。单节点试跑则完全不校验，静默返回空串。
   **三个入口三种表现，测试时别混着断言。**

## 四、怎么测

### 方式 A：编辑器里单节点试跑（最快）

1. 打开工作流编排页，双击「模板转换」节点，右侧弹出配置抽屉；
2. 填好模板和变量，点抽屉头部右侧的 **「试跑」** 按钮；
3. 底部出现结果面板：成功显示 `output`，失败显示错误文案 + `error_code` + 建议。

⚠️ 前提：如果模板变量引用了上游节点（`{{#start_1.query#}}`），**必须先整图运行过一次**。
试跑的变量池取自「上游节点的最近一次运行输出」，没跑过就是空池，引用一律报 `VARIABLE_NOT_FOUND`。

### 方式 B：直接打接口（适合做自动化回归）

```bash
TOKEN=$(curl -s -X POST http://127.0.0.1:8000/api/v1/auth/login \
  -H "Content-Type: application/x-www-form-urlencoded" \
  -d "username=admin&password=admin@123456" | python -c "import sys,json;print(json.load(sys.stdin)['access_token'])")

curl -s -X POST http://127.0.0.1:8000/api/v1/workflows/nodes/test \
  -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
  -d '{
    "node_type": "template",
    "data": {"template": "用户问：{{ q }}", "variables": [{"name":"q","value":"{{#start_1.query#}}"}]},
    "inputs": {"pool": {"start_1": {"query": "怎么退款"}}}
  }'
```

返回：`{"status":"succeeded","outputs":{"output":"用户问：怎么退款"},...}`

- `inputs.pool` = `{节点id: {输出变量: 值}}`，模拟上游节点的输出；
- `inputs.vars` = 扁平变量，会被挂到 `start` 节点（等价于 `{{#start.query#}}`）。

### 方式 C：整图运行

调试面板点运行，跑完看该节点的 `outputs.output`。这条路径会同时验证 DSL 校验、上下游连线、变量引用是否存在——**发布前必须走这条**。

## 五、测试用例

> 记号：`pool` 若无特别说明，统一为
> `{"start_1": {"query": "怎么退款", "items": ["甲","乙","丙"], "meta": {"city":"杭州","level":3}, "n": 42}}`

### A 组 · 基础渲染

| # | 场景 | template | variables | 预期 output |
|---|---|---|---|---|
| A1 | 纯文本，无变量 | `系统繁忙，请稍后再试。` | `[]` | `系统繁忙，请稍后再试。` |
| A2 | 单个字面量变量 | `你好，{{ name }}` | `[{name:"name", value:"小明"}]` | `你好，小明` |
| A3 | 空模板 | `""` | `[]` | `""`（空串，不报错） |
| A4 | 模板注释 | `{# 说明 #}结果` | `[]` | `结果` |
| A5 | raw 块输出字面量花括号 | `{% raw %}{{ name }}{% endraw %}` | `[]` | `{{ name }}` |

### B 组 · 变量注入与类型

| # | 场景 | template | variables | 预期 output |
|---|---|---|---|---|
| B1 | 精确引用上游字段 | `用户问：{{ q }}` | `q = {{#start_1.query#}}` | `用户问：怎么退款` |
| B2 | 内联混排引用 | `[{{ v }}]` | `v = 前-{{#start_1.query#}}-后` | `[前-怎么退款-后]` |
| B3 | 列表下标引用 | `{{ v }}` | `v = {{#start_1.items.1#}}` | `乙` |
| B4 | 内联引用列表（转 JSON 文本） | `{{ v }}` | `v = x={{#start_1.items#}}` | `x=["甲", "乙", "丙"]` |
| B5 | **精确引用保留类型 + 循环** | `{% for i in items %}{{ i }}{% if not loop.last %}、{% endif %}{% endfor %}` | `items = {{#start_1.items#}}` | `甲、乙、丙` |
| B6 | 精确引用字典 + 取字段 | `{{ meta.city }}-{{ meta.level }}` | `meta = {{#start_1.meta#}}` | `杭州-3` |
| B7 | 过滤器 | `{{ name \| upper }}` | `name = enjiu` | `ENJIU` |
| B8 | 条件块 | `{% if n > 10 %}大{% else %}小{% endif %}` | `n = {{#start_1.n#}}` | `大` |

> B5 是本节点最有价值的能力：**精确引用不转字符串**，所以可以直接对上游的数组做 `for`、对对象取字段、做数值比较。内联混排（B4）则一定会退化成字符串。

### C 组 · 类型与格式

| # | 场景 | template | variables | 预期 output |
|---|---|---|---|---|
| C1 | 数字 / 布尔 | `{{ n }}\|{{ b }}` | `n = {{#start_1.n#}}`, `b = true` | `42\|True` |
| C2 | 不转义 HTML | `{{ html }}` | `html = <b>粗体</b>` | `<b>粗体</b>`（原样） |
| C3 | **`None` 的坑** | `{{ v }}` | `v = null`（JSON 字面量 null） | `None`（四个字母） |
| C4 | `None` 正确兜底 | `{{ v if v is not none else '无' }}` | `v = null` | `无` |
| C5 | `default` 兜不住 None | `{{ v \| default('无') }}` | `v = null` | `None`（**不是**「无」） |

### D 组 · 错误处理（重点）

| # | 场景 | 输入 | 预期 status | 预期 error_code | 预期 error 文案（含） |
|---|---|---|---|---|---|
| D1 | 引用不存在的节点 | `q = {{#nope.x#}}` | failed | `VARIABLE_NOT_FOUND` | `变量引用不存在：{#nope.x#}` |
| D2 | 模板用了未声明变量 | `{{ missing }}`，variables 为空 | failed | `TEMPLATE_RENDER_ERROR` | `'missing' is undefined` |
| D3 | 模板未闭合 | `{{ name ` | failed | `TEMPLATE_SYNTAX_ERROR` | `unexpected end of template` |
| D4 | **模板正文直接写引用语法** | `{{#start_1.query#}}` | failed | `TEMPLATE_SYNTAX_ERROR` | `unexpected char '#'` |
| D5 | 非法变量名 | name = `1abc` | failed | `TEMPLATE_RENDER_ERROR` | `不是合法的标识符` |
| D6 | 沙箱拦截下划线属性 | `{{ ''.__class__ }}` | failed | `TEMPLATE_RENDER_ERROR` | `access to attribute '__class__' ... is unsafe` |
| D7 | 变量名撞内置名 | template 里用 `range(3)`，variables 声明 `range = x` | failed | `INTERNAL_ERROR` | `'str' object is not callable` |

> D7 目前归到 `INTERNAL_ERROR` 而不是一个专门的「变量名冲突」错误码，诊断体验不好。可以作为一条改进项记录。

### E 组 · 脏数据与容错

| # | 场景 | 输入 | 预期 |
|---|---|---|---|
| E1 | variables 里某项缺 `name` | `[{value:"脏数据"}, {name:"a", value:"ok"}]`，模板 `x{{ a }}` | 成功，`xok`（缺 name 的项被静默跳过） |
| E2 | 变量值为空串 | `v = ""`，模板 `[{{ v }}]` | 成功，`[]` |
| E3 | 缺 `template` 字段 | `data = {variables: []}` | **创建放行**（HTTP 200）；**运行 / 发布**报 400 `模板转换节点 xx 缺少 template 配置`；**单节点试跑**成功且 output 为 `""` |

### 回归必测（发布前 5 条）

1. **B5**（数组循环）——验证精确引用保类型没被改坏；
2. **D2**（未声明变量）——验证 `StrictUndefined` 还在，别被谁改成 `Undefined` 静默出空串；
3. **D4**（正文写引用）——验证错误提示还能把人引到「写进变量映射」；
4. **D6**（沙箱）——安全底线，任何改动后必须重跑；
5. **E3**（两种入口的差异）——确认校验只在整图/发布侧，试跑侧不误报。

## 六、顺手记下的改进点（非阻塞）

1. **模板正文里能不能直接写 `{{#...#}}`？** 现在不能，但用户第一反应就是往里写。可以在 `TemplatePanel` 的「模板」输入框下加一行提示：「引用上游变量请加到下方『模板变量』，正文里用 `{{ 变量名 }}`」，或者在渲染前先对正文跑一次 `resolve_template`（Dify 的做法是后者，代价是失去部分 Jinja2 转义能力）。
2. **`None` / `True` 的渲染**对中文文案不友好，可考虑在注入上下文前把 `None` 转空串——但这会改变语义（模板里就没法判断 `is none` 了），建议保持现状、在文档和 UI 提示里说清。
3. **D7 的 `INTERNAL_ERROR`** 建议单独归一个 `TEMPLATE_VARIABLE_NAME_CONFLICT`，并把 Jinja 内置名列表在 `TemplatePanel` 里做前置校验。
4. **`autoescape=False` 是刻意的**，但如果将来有人把 `output` 直接塞进 `innerHTML`，XSS 风险在前端。目前是纯文本展示，没问题，改渲染方式时要记得。

## 七、真机测试记录（2026-10-18）

**方式**：不用单节点沙箱接口，直接建**真实工作流**、走 `POST /workflows/{id}/run` 真跑，读 `node_executions` 与节点排错日志断言。全部数据来自真实请求，无任何 mock。

| 工作流 | ID | 节点数 | 覆盖用例 | 运行记录 | 结果 |
|---|---|---|---|---|---|
| 【用例】模板转换-成功组（17 例） | 23 | start + 17 模板 + end | A1–A5 / B1–B8 / C1–C2 / E1–E2 | run 25 | 17/17 PASS |
| 【用例】模板转换-空值组（3 例） | 24 | start + code + 3 模板 + end | C3–C5 | run 26 | 3/3 PASS |
| 【用例】模板转换-错误组（7 例） | 25 | start + 7 模板（`continue_on_error`）+ end | D1–D7 | run 27 | 7/7 PASS |
| 【用例】模板转换-缺 template | 27 | start + 1 模板（无 template） | E3 | — | 创建 200 / 运行 400 / 发布 400，符合预期 |

**合计 28/28 通过**，工作流与运行记录均保留在工作流列表里可直接打开。

### 真机暴露的 3 个观察（文档已按实测修正）

1. **创建工作流不校验图**，只有运行和发布才走 `parse_graph`。原文档按「创建即校验」理解，实测被推翻。
2. **节点执行记录的状态值是 `succeeded` / `failed`**（不是 `completed`）。写自动化断言时别照抄引擎内部事件里的 `node.started` 措辞。
3. **`continue_on_error` 下整图 `run.status` 仍是 `succeeded`**，即使内部 7 个节点全部 `failed`。对「跑完了但内容全错」的监控是个盲区——如果要告警，得看节点日志里有没有 `failed`，不能只看 run 状态。

