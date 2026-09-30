# 思考深度（推理强度）支持情况说明

> 核对日期：2026-09-28 ｜ 对应代码：`app/services/thinking_params.py` + `model_catalog.THINKING_PROFILES`

## 一、结论摘要

**26 个可选 LLM 模型全部核对完毕**，按「思考深度能不能调」分三类：

| 类别 | 模型数 | 说明 |
|---|---|---|
| ✅ **四档都能调** | 15 | 关闭 / 快速 / 标准 / 深度 各对应不同参数 |
| ⚠️ **只能开关，没有强度档** | 6 | 快速 / 标准 / 深度 发出去是同一个值 |
| ❌ **完全没有思考深度可设置** | 5 | 任何档位都不发参数（模型不支持或强制思考） |

**三个需要你决策的问题**见第五节。

---

## 二、逐模型清单

图例：`关` = 关闭档，`快/标/深` = 快速 / 标准 / 深度档。`—` 表示该档不发参数。

### ✅ 四档都能调（15 个）

| 厂商 | 模型 | 关闭 | 快速 | 标准 | 深度 |
|---|---|---|---|---|---|
| 阿里云 | `qwen3.8-max` / `qwen3.8-flash` / `qwen3.7-plus` | `enable_thinking=false` | `thinking_budget=4096` | `16384` | `65536` |
| 智谱 | `glm-5.2` | `thinking.type=disabled` | `reasoning_effort=low` | `high` | `max` |
| 智谱 | `glm-5.3` | ⚠️ 降级为 `enabled`+`low` | `low` | `high` | `max` |
| DeepSeek | `deepseek-flash` / `deepseek-v4-pro` | `thinking.type=disabled` | `reasoning_effort=low` | `high` | `max` |
| Kimi | `kimi-k3` | ⚠️ 降级为 `reasoning_effort=low` | `low` | `high` | `max` |
| 百度千帆 | `ernie-5.1` / `ernie-5.0` | `thinking.type=disabled` | `thinking_budget=4096` | `16384` | `60000` |
| 百度千帆 | `ernie-4.5-turbo-128k` | 同上 | `4096` | `8192` | `12000` |
| 硅基流动 | `DeepSeek-V4-Flash` / `-Pro` | `enable_thinking=false` | `thinking_budget=4096` | `16384` | `32768` |

> 标 ⚠️ 的两行是「**关不掉**」—— 模型强制思考，所以「关闭」档降级成最低强度。
> 这是厂商限制，不是实现问题。

### ⚠️ 只能开关，没有强度档（6 个）

| 厂商 | 模型 | 关闭 | 快速 / 标准 / 深度 |
|---|---|---|---|
| 智谱 | `glm-5` | `thinking.type=disabled` | 三个档都是 `thinking.type=enabled` |
| 智谱 | `glm-4.7` | 三个档都是 `enabled`（强制思考） | 同上 |
| 火山 | `doubao-seed-evolving` / `-2-1-turbo` / `-2-1-pro` | `thinking.type=disabled` | 快速=`disabled`、标准=`auto`、深度=`enabled` |
| Kimi | `kimi-k2.6` | `thinking.type=disabled` | 三个档都是 `enabled` |
| 腾讯混元 | `hy4-preview` | `thinking.type=disabled` | 三个档都是 `enabled` |
| 腾讯混元 | `hy3` | `thinking.type=disabled` | `low` / `high` / `high`（无 max） |

> 火山是**唯一**在「只能开关」这一类里还能区分三档的（它有 `auto` 档）。
> 其余几个模型厂商只提供开关，所以快速/标准/深度发出去的值相同。

### ❌ 完全没有思考深度可设置（5 个）

| 厂商 | 模型 | 原因 |
|---|---|---|
| Kimi | `kimi-k2.7-code` | 思考**始终开启且无法关闭**，也不支持 `reasoning_effort` —— 发任何参数都是多余的（传 `disabled` 还会报错） |
| Kimi | `kimi-k2.7-code-highspeed` | 同上（同一模型的高速版） |
| MiniMax | `MiniMax-M3` | 厂商只有 `MiniMax-M3.1-Flash-Preview` 支持调 `effort`，M3 没有这个能力 |
| MiniMax | `MiniMax-M2.7` | 同上 |
| MiniMax | `MiniMax-M2.7-highspeed` | 同上 |

---

## 三、参数形式：各家不统一（共 5 种）

**这是设计上必须的，不是实现不统一。** 各家 API 的参数名和语义都不一样：

| 机制 | 参数 | 用在哪些厂商 |
|---|---|---|
| A | `enable_thinking` + `thinking_budget` | 阿里云、百度千帆、硅基流动 |
| B | `thinking.type` + `reasoning_effort` | 智谱、DeepSeek、腾讯混元 |
| C | 只有 `thinking.type` | 火山、智谱 `glm-5`/`glm-4.7`、Kimi `k2.6`、混元 `hy4-preview` |
| D | 只有 `reasoning_effort` | Kimi `k3`、MiniMax `M3.1-Flash-Preview` |
| E | 不发任何参数 | Kimi `k2.7-code`、MiniMax `M3`/`M2.7` |

**同一种机制内部也有差异**，例如：

- 机制 A 里 `thinking_budget` 的**上限各不相同**：阿里云 65536、百度 60000 / 12000、硅基流动 **32768**
- 机制 B 里 `reasoning_effort` 的**可选值各不相同**：DeepSeek 认 `low/high/max`、智谱 GLM-5.3 只认 `low/high/max`、腾讯 `hy3` 只认 `low/high`（无 max）

这些差异**全部收在 `model_catalog.THINKING_PROFILES` 一张表里**（`gears` 管通用、`by_model` 管模型差异、`models` 管闸门），加厂商只改数据。

---

## 四、思考深度目前作用在哪

| 功能 | 是否受思考深度控制 | 说明 |
|---|---|---|
| 知识总结 / 知识图解 / 思维导图 | ✅ **是** | 用户在弹窗里选档位，端点在 `knowledge.py:1233` 翻译成厂商参数 |
| 知识概览（导入时自动生成） | ❌ **否** | 走 `summary_service.chat_text`，**没有传思考参数** |
| 图谱摘要 / 实体抽取 | ❌ 否 | 走各自的链路，没有档位概念 |
| 视频画面理解（VLM） | ❌ 否 | 只是描述画面，不需要推理 |

---

## 五、三个问题的处理状态

### ✅ 问题 1：5 个模型「没得调」但界面显示四个档位 —— **已修复**

后端在模型列表里下发「思考深度能力」，前端据此处理：

```jsonc
// GET /models?model_type=llm 每条记录新增
"thinking": {
  "adjustable": false,                 // 不可调 → 前端禁用整个档位选择器
  "levels": [],
  "note": "该模型思考始终开启且无法调整，将按模型默认行为运行"
}
```

前端（`knowledge-dialog.tsx` 的 `GenerationOptions`）：选中模型后按能力置灰 ——
`adjustable === false` 时四个档位全部禁用（`cursor-not-allowed opacity-40`），
并把 `note` 显示在下面一行。

### ✅ 问题 2：6 个模型「只有开关」，三档效果相同 —— **已修复**

同一套机制：这些模型的 `levels` 只有两个值（如 `["off", "fast"]`），
`adjustable` 仍是 `true`（**档位保留可点** —— 它们确实是有效选择，
只是互相等价），但会显示说明：

> 该模型只支持开关思考，中间档位的效果相同

### ⏸️ 问题 3：知识概览不受思考深度控制 —— **本次不改**

按决定保持现状。它仍走模型默认设置（`qwen3.8-max` 默认 `reasoning_effort=xhigh`）。
**如果以后发现导入这一步偏慢，这里是最可能的瓶颈。**

---

## 六、`describe()` 的判定逻辑

后端 `thinking_params.describe(vendor, model)` 给前端算「能不能调」：

| 判定 | 条件 | 前端行为 |
|---|---|---|
| `adjustable: false` | 闸门不放行 / 四个档位一个参数都不发 / 去重后只有 1 种 | **禁用整个选择器** + 显示 note |
| `adjustable: true`, `levels` 有 2 个 | 只有开关，没有强度档 | 保留可点 + 显示 note |
| `adjustable: true`, `levels` 有 3-4 个 | 有真正的强度分级 | 正常，无提示 |

实际判定结果（14 个代表模型）：

| 模型 | adjustable | levels |
|---|---|---|
| `qwen3.8-max` | ✅ | off / fast / normal / deep |
| `glm-5.3` | ✅ | off / normal / deep（关闭档与快速档等价） |
| `glm-5` | ✅ | off / fast |
| `glm-4.7` | ❌ | —（只有一种行为） |
| `doubao-seed-evolving` | ✅ | off / normal / deep |
| `kimi-k3` | ✅ | off / normal / deep |
| `kimi-k2.6` | ✅ | off / fast |
| `kimi-k2.7-code` | ❌ | — |
| `MiniMax-M3` | ❌ | — |
| `MiniMax-M3.1-Flash-Preview` | ✅ | off / normal / deep |
| `ernie-5.1` | ✅ | off / fast / normal / deep |
| `hy3` | ✅ | off / fast / normal |
| `hy4-preview` | ✅ | off / fast |
| `siliconflow` 的 DeepSeek-V4 | ✅ | off / fast / normal / deep |

---

## 七、代码位置速查

| 想知道什么 | 看哪 |
|---|---|
| 某家/某模型支持哪些档位 | `app/services/model_catalog.py` → `THINKING_PROFILES` |
| 翻译逻辑 | `app/services/thinking_params.py`（51 行，无厂商分支） |
| 谁在调用 | `app/api/v1/endpoints/knowledge.py:1233` |
| 完整断言（93 条） | `_checks/check_thinking_params.py`；pytest 版在 `tests/test_summary_service.py` |

**加一家新厂商**：只往 `THINKING_PROFILES` 加一条数据，`thinking_params.py` 不用动。
**某模型限制不同**：往那条的 `by_model` 里加一份。
**只有部分模型支持**：用 `models` 做闸门。
