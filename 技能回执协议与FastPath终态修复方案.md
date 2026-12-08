# 技能回执协议与 FastPath 终态修复方案

## 1. 问题概述

当前系统存在两个相互放大的问题：

1. FastPath 执行技能后，只要 `fp_res.succeeded=True`，[`skillweaver/attempt_task.py`](./skillweaver/attempt_task.py) 就直接返回，不再检查用户任务是否真的达到终态。
2. [`skillweaver/execution/fast_path.py`](./skillweaver/execution/fast_path.py) 中的 `_is_meaningful_receipt()` 把任意非空字典当成有意义的成功回执。

因此，只读技能 `inspect_matching_items` 可能返回商品信息，系统却把“查到了商品”误判为“购买任务已经完成”。

典型错误链路是：

```text
检索 Top-1 是只读技能
    ↓
LLM 返回 can_handle_in_one_call=True
    ↓
FastPath 执行只读技能
    ↓
返回非空字典
    ↓
fp_res.succeeded=True
    ↓
attempt_task.py 直接 return
    ↓
没有检查 /done、订单确认或其他任务终态
```

## 2. 根因分析

### 2.1 技能成功不等于任务完成

`fp_res.succeeded` 目前只表示技能函数执行没有异常并返回了结果，它不表示用户任务已经完成。

例如：

```python
inspect_matching_items(...)  # 技能调用成功
```

只能说明商品查询成功，不能说明：

```text
购买成功、订单提交成功或网页进入最终状态。
```

### 2.2 FastPath 直接返回绕过终态检查

当前 [`attempt_task.py:237`](./skillweaver/attempt_task.py) 的逻辑类似：

```python
if fp_res.succeeded or fp_res.blocked_by_safety:
    return (states, actions)
```

普通 SlowPath 循环中的终态 URL 检查位于 [`attempt_task.py:424`](./skillweaver/attempt_task.py)，但 FastPath 成功时不会进入这段逻辑。

### 2.3 `_is_meaningful_receipt()` 的判定过宽

当前 [`fast_path.py:388`](./skillweaver/execution/fast_path.py) 的逻辑会把以下结果都视为有意义：

```python
{"status": "no_match"}
{"status": "options_required"}
{"buy_now_clicked": False}
```

因为它们都是非空字典。非空只说明函数返回了数据，不说明任务成功。

### 2.4 `can_handle_in_one_call` 只是 LLM 判断

`can_handle_in_one_call` 在 [`fast_path.py:473`](./skillweaver/execution/fast_path.py) 中由 LLM 根据任务文本和技能文档生成。它是必要条件，但不是系统验证出的事实。

当前缺少一个确定性的检查来确认：

```text
技能的动作能力是否覆盖用户任务的最终目标。
```

## 3. 设计目标

系统需要明确区分两件事：

```text
skill_succeeded：技能函数执行成功
task_completed：用户任务已经达到最终目标
```

只有二者都成立，FastPath 才能结束任务。

## 4. 统一技能回执协议

所有新技能应返回统一结构：

```python
{
    "outcome": "success",       # success / incomplete / failure
    "completed": True,
    "capability": "read",       # read / search / stage / commit
    "data": {},
    "reason": "",
    "next_action": None,
}
```

### 4.1 成功回执

```python
{
    "outcome": "success",
    "completed": True,
    "capability": "commit",
    "data": {"buy_now_clicked": True},
}
```

### 4.2 未完成回执

```python
{
    "outcome": "incomplete",
    "completed": False,
    "capability": "read",
    "data": {"axes": ["Flavor Name", "Size"]},
    "reason": "Required options were not selected",
    "next_action": "select_options",
}
```

### 4.3 失败回执

```python
{
    "outcome": "failure",
    "completed": False,
    "capability": "search",
    "data": {},
    "reason": "No matching item found",
}
```

FastPath 只有在以下条件同时成立时才能把技能标记为成功：

```python
receipt["outcome"] == "success"
receipt["completed"] is True
```

## 5. 针对问题一：修复 FastPath 提前返回

### 5.1 增加任务级完成检查

FastPath 执行成功后，先观察页面并检查任务终态：

```python
if fp_res.succeeded:
    post_fp_state = await browser.observe()

    task_completed = await verify_task_completion(
        task=task,
        fast_path_result=fp_res,
        state=post_fp_state,
        terminal_url_patterns=terminal_url_patterns,
    )

    if task_completed:
        return (states, actions)

    # 技能执行成功，但任务尚未完成，继续 SlowPath
```

### 5.2 任务完成检查顺序

建议按以下顺序检查：

1. 回执是否为 `outcome=success` 且 `completed=True`；
2. 技能的 `capability` 是否满足任务目标；
3. 如果配置了 `terminal_url_patterns`，是否命中终态 URL；
4. 是否通过任务专用 `post_check`；
5. 对购买、提交、删除等动作，是否出现可验证的页面状态变化。

例如，购买任务不能只检查回执非空，还应检查：

```python
receipt["capability"] == "commit"
receipt["data"].get("buy_now_clicked") is True
state.relative_url == "/done"
```

### 5.3 没有完成检查器时的保守行为

如果当前任务没有终态 URL，也没有 `post_check`，则不应该让 FastPath 直接结束：

```text
无法验证任务是否完成
    ↓
继续进入 SlowPath
```

这会增加少量执行成本，但能避免把只读结果误判为不可逆任务已完成。

## 6. 针对问题二：收紧 `_is_meaningful_receipt()`

### 6.1 新技能使用显式成功协议

建议将 [`fast_path.py:388`](./skillweaver/execution/fast_path.py) 的成功判断改为：

```python
def _is_meaningful_receipt(value: object) -> bool:
    return (
        isinstance(value, dict)
        and value.get("outcome") == "success"
        and value.get("completed") is True
    )
```

这样以下回执都不会被 FastPath 当成成功：

```python
{"status": "no_match"}
{"status": "options_required"}
{"outcome": "incomplete", "completed": False}
{"outcome": "failure", "completed": False}
```

### 6.2 旧技能兼容

历史技能可能还没有 `outcome` 字段。建议将旧回执分为四类：

```python
def classify_receipt(value):
    if not isinstance(value, dict):
        return "invalid"

    if "outcome" in value:
        if value.get("outcome") == "success" and value.get("completed") is True:
            return "success"
        if value.get("outcome") == "incomplete":
            return "incomplete"
        if value.get("outcome") == "failure":
            return "failure"
        return "invalid"

    if value.get("success") is False or value.get("ok") is False:
        return "failure"

    return "legacy_unknown"
```

旧格式的 `legacy_unknown` 不应再直接成功，而应：

```text
记录兼容性警告，并降级到 SlowPath
```

## 7. ReplayGate 同步修改

ReplayGate 不能继续使用“非空回执即通过”的规则。应在 [`replay_gate.py`](./skillweaver/evolution/replay_gate.py) 中复用同一个回执分类器：

```text
没有异常
    + 回执符合统一协议
    + outcome=success
    + completed=True
    + post_check 通过（如果配置）
    = 回放通过
```

如果返回 `incomplete`、`failure`、`legacy_unknown` 或 `invalid`，则不能把该回放用例记录为成功。

FastPath、ReplayGate 和 MCP 执行入口应共享同一套回执验证逻辑，避免运行时和入库时使用不同标准。

## 8. 动作能力与任务目标匹配

技能需要声明动作能力：

| 能力 | 含义 |
|---|---|
| `read` | 查看、读取、提取信息 |
| `search` | 搜索或筛选候选对象 |
| `stage` | 打开对象、选择参数、准备下一步 |
| `commit` | 购买、提交、删除、发布等最终动作 |

例如：

```text
用户要求查看商品信息 → read 可以满足
用户要求购买商品     → 必须有 commit 能力
```

因此，即使 `inspect_matching_items` 返回成功：

```python
{
    "outcome": "success",
    "completed": True,
    "capability": "read",
}
```

它也不能作为购买任务的最终成功结果。

## 9. 实施顺序

建议按以下顺序改动：

1. 新增统一的 `classify_receipt()` / `validate_skill_receipt()`；
2. 修改 `_is_meaningful_receipt()`，取消“非空字典即成功”；
3. 修改 ReplayGate，要求成功回执符合统一协议；
4. 在 `attempt_task.py` 的 FastPath 成功分支加入任务级完成检查；
5. 将 `terminal_url_patterns` 检查覆盖 FastPath 成功路径；
6. 为购买等不可逆任务增加 `capability=commit` 和页面后置检查；
7. 修改技能生成模板，强制新技能返回统一回执；
8. 历史技能逐步迁移，迁移前的旧格式只能降级 SlowPath，不能直接结束任务。

## 10. 结论

需要同时修复两个判断层次：

```text
回执验证：技能有没有明确报告成功？
任务验证：用户要求的最终目标有没有真正完成？
```

只读技能查询成功时，应得到：

```text
skill_succeeded = True
task_completed = False   # 如果用户要求购买或提交
```

只有回执协议、动作能力、终态 URL 或任务后置检查都满足时，FastPath 才可以提前结束任务。
