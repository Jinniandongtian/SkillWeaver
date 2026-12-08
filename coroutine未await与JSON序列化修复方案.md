# Coroutine 未 `await` 与 JSON 序列化修复方案

## 1. 问题概述

某次任务中，代码生成器产生了类似下面的代码：

```python
async def act(page):
    return page.title(), await prim_read_item_tab_text(page, "Features")
```

`page.title()` 是 Playwright 的异步方法，但没有使用 `await`。因此函数返回值不是标题字符串，而是一个尚未执行的 coroutine：

```python
(
    <coroutine object Page.title>,
    {"text": "..."},
)
```

随后，`attempt_task.py` 使用 `json.dump()` 保存动作日志时，发现 coroutine 不是 JSON 可序列化对象，于是抛出：

```text
TypeError: Object of type coroutine is not JSON serializable
```

错误链路为：

```text
漏写 await
    ↓
返回值中混入 coroutine
    ↓
codegen_do 返回异常结果
    ↓
action 中包含 coroutine
    ↓
json.dump 无法序列化
    ↓
整条轨迹保存失败
```

## 2. 截图中修复方案的含义

截图提出两层修复：

1. 在 `codegen_do()` 中递归检查动作返回值，如果发现未等待的 coroutine，就调用 `obj.close()`，避免继续产生 `RuntimeWarning`，并把错误反馈给 LLM；
2. 在 `attempt_task.py` 的 `json.dump()` 中加入 `default=repr`，防止日志因为遇到不可 JSON 序列化对象而再次崩溃。

## 3. 第一层：执行阶段检查 coroutine

### 3.1 为什么需要递归检查

coroutine 不一定直接作为返回值出现，也可能嵌套在：

```python
(coroutine, text)
{"title": coroutine}
[text, coroutine]
```

因此需要递归遍历 `dict`、`list`、`tuple`、`set` 等容器。

### 3.2 发现 coroutine 后不能只关闭它

关闭 coroutine 可以避免：

```text
RuntimeWarning: coroutine was never awaited
```

但如果关闭后仍把其他残缺数据当成成功结果，就会产生新的误判。因此，发现未等待 coroutine 后，本次技能执行应被标记为失败：

```python
{
    "output": None,
    "exception": {
        "type": "UnawaitedCoroutine",
        "args": ["A coroutine was returned without await."],
    },
    "warnings": [
        "Found unawaited coroutine: forgot 'await'"
    ],
}
```

这样下一轮 LLM 才会知道需要修复：

```python
return await page.title(), await prim_read_item_tab_text(...)
```

### 3.3 对当前代码的对应关系

当前 [`skillweaver/agent.py`](./skillweaver/agent.py) 已经在 `codegen_do()` 中调用 `deep_await()`，可以递归处理返回值中的 coroutine。这个机制属于运行时补救，但仍应同时记录警告，并确保残留 coroutine 不会被当成成功回执。

## 4. 第二层：JSON 序列化兜底

当前 [`skillweaver/attempt_task.py`](./skillweaver/attempt_task.py) 中类似：

```python
json.dump(action, f, indent=2)
```

可以增加：

```python
json.dump(action, f, indent=2, default=repr)
```

含义是：遇到 coroutine、异常对象或其他 JSON 不认识的对象时，使用 `repr()` 把它转成字符串保存。

例如：

```python
<coroutine object Page.title at 0x...>
```

会被保存为普通文本，日志文件不会因为序列化失败而丢失。

## 5. 为什么 `default=repr` 不能单独解决问题

`default=repr` 只能解决：

```text
日志保存阶段崩溃
```

它不能解决：

```text
技能返回值中仍然有未等待 coroutine
```

如果只增加 `default=repr`，错误可能被隐藏：

```text
未 await 的 coroutine
    ↓
被 repr 转成字符串
    ↓
JSON 保存成功
    ↓
系统可能误以为技能执行成功
```

因此 `default=repr` 必须是日志层的最后兜底，不能代替执行阶段的错误检查。

建议在使用 fallback 时同步记录：

```python
{
    "serialization_warning": "Non-JSON object was converted with repr",
    "object_type": "coroutine",
}
```

并确保该动作不会被标记为成功。

## 6. 静态检查为什么可能漏掉

在 [`skillweaver/sanity_check_code.py`](./skillweaver/sanity_check_code.py) 中，静态检查主要覆盖：

- Python 语法；
- `async def act(page)` 结构；
- 禁用函数；
- Pyright 类型错误；
- 选择器规范。

漏写 `await` 在 Python 中通常仍然是合法语法：

```python
return page.title()
```

所以 AST 语法检查不会报错。如果类型推断不完整，或相关对象被推断为 `Any`，类型检查也可能放过它。

这说明：

```text
语法合法 ≠ 异步语义正确
```

## 7. 推荐的三层防护

### 第一层：代码生成阶段

在生成代码检查中增加 AST 或类型规则，识别：

```python
return page.title()
return {"title": page.title()}
return page.title(), prim_read_item_tab_text(...)
```

这类可能返回 Awaitable 但没有 `await` 的表达式。

### 第二层：代码执行阶段

在 `codegen_do()` 中：

1. 递归发现 coroutine；
2. 可以安全补等待时进行 `await`；
3. 发现错误时关闭 coroutine，避免警告；
4. 返回明确的 `UnawaitedCoroutine` 异常；
5. 不把该结果当成成功回执；
6. 将错误反馈给下一轮 LLM。

### 第三层：日志保存阶段

在 `attempt_task.py` 中使用 `default=repr` 作为最后兜底，确保即使执行层漏过异常，轨迹仍能落盘。同时记录序列化警告，避免把错误伪装成正常结果。

## 8. 对截图方案的评价

截图中的方案方向是正确的：

- `codegen_do()` 检测 coroutine：属于根因处理和错误反馈；
- `obj.close()`：可以避免未等待 coroutine 的运行时警告；
- `json.dump(default=repr)`：可以避免日志序列化阶段再次崩溃。

但需要补充一个关键约束：

> 发现未等待 coroutine 后，必须将本次动作标记为失败或待修复，不能只关闭 coroutine 后继续把结果当成成功。

因此，最终方案应当是：

```text
执行层识别并报告错误
    + 日志层保证错误可落盘
    + 成功判定拒绝包含 coroutine 的结果
```

这样既能防止 `json.dump` 让整条轨迹崩溃，也不会把真正的异步调用错误隐藏起来。
