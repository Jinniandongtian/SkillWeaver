# Function Calling 混合改造方案

## 1. 改造目标

当前项目的核心执行路径主要是：

```text
任务
  ↓
技能检索
  ↓
LLM 接收任务、技能、网页状态和历史轨迹
  ↓
生成 async def act(page)
  ↓
静态代码检查
  ↓
codegen_do() 执行
  ↓
观察网页并进入下一步
```

这种方式灵活，但 LLM 需要生成 Python 调用代码，容易出现：

- 漏写 `await`；
- 函数名或参数名写错；
- 括号和缩进错误；
- 参数类型错误；
- 返回 coroutine 导致 JSON 序列化失败；
- 生成的技能调用与任务目标不匹配。

改造目标是：对已经验证、参数明确的技能使用 Function Calling；对于没有合适技能或需要动态操作页面的任务，继续保留 CodeGen 作为兜底。

## 2. Function Calling 是什么

Function Calling 让 LLM 不直接生成 Python 调用代码，而是返回：

```json
{
  "name": "buy_first_item_with_options",
  "arguments": {
    "query": "shoes",
    "max_price": 50.0,
    "required_options": ["Color=Red"]
  }
}
```

外部执行器根据 `name` 查找真实函数，验证 `arguments`，并执行：

```python
await buy_first_item_with_options(
    page,
    query="shoes",
    max_price=50.0,
    required_options=["Color=Red"],
)
```

基本关系是：

```text
LLM 选择函数并填写参数
        ↓
外部执行器校验和执行函数
        ↓
执行结果返回给 LLM
```

## 3. 当前项目已有的相关基础

项目已经具备部分 Function Calling 基础设施：

- [`skillweaver/knowledge_base/knowledge_base.py`](./skillweaver/knowledge_base/knowledge_base.py) 可以把技能转换为 OpenAI 工具描述；
- `get_openai_chat_tool_param()` 位于 `knowledge_base.py`；
- `get_openai_responses_tool_param()` 位于 `knowledge_base.py`；
- `KnowledgeBase.get_tools_for_openai()` 可以生成工具列表；
- [`skillweaver/lm.py`](./skillweaver/lm.py) 的 `completion_openai()` 支持 `tools`、`tool_choice` 和 `parallel_tool_calls`；
- [`skillweaver/attempt_task_browser_use.py`](./skillweaver/attempt_task_browser_use.py) 已存在 `tool_calling_method="function_calling"` 的 Browser-Use 路径。

但是，当前 `attempt_task()` 主路径仍然主要使用：

```text
LLM 生成 Python → sanity_check → codegen_do 执行
```

因此，本方案不是从零开始实现，而是把已有工具描述能力接入核心执行流程。

## 4. 改造后的总体流程

建议采用“Function Calling 优先，CodeGen 兜底”的混合架构：

```text
任务
  ↓
技能检索
  ↓
任务能力与技能能力匹配
  ├─ 找到合适的 Verified Skill
  │      ↓
  │   转换为 OpenAI tools
  │      ↓
  │   LLM 返回 tool_call
  │      ↓
  │   Tool Dispatcher 校验参数并执行技能
  │      ↓
  │   返回统一技能回执
  │
  └─ 没有合适技能
         ↓
      CodeGen
         ↓
      生成 async def act(page)
         ↓
      静态检查并由 codegen_do 执行
  ↓
观察新的网页状态
  ↓
任务终态检查
  ├─ 未完成 → 把结果放回上下文，进入下一轮
  └─ 已完成 → 返回轨迹
```

## 5. Function Calling 路径的详细流程

### 5.1 检索相关技能

任务开始时仍然进行技能检索，但不需要把整个技能库都注册成工具。只将 Top-K 相关且已验证的技能转换成工具，减少工具数量和 Prompt 长度。

```text
技能库
  ↓
检索 Top-K
  ↓
过滤未验证、禁用或能力不匹配的技能
  ↓
生成 tools 列表
```

### 5.2 把技能转换成 OpenAI 工具格式

工具描述示例：

```json
{
  "type": "function",
  "function": {
    "name": "inspect_matching_items",
    "description": "搜索并查看符合条件的商品",
    "parameters": {
      "type": "object",
      "properties": {
        "query": {"type": "string"},
        "max_price": {"type": "number"},
        "required_options": {
          "type": "array",
          "items": {"type": "string"}
        }
      },
      "required": ["query", "max_price", "required_options"],
      "additionalProperties": false
    }
  }
}
```

### 5.3 LLM 返回工具调用

LLM 不再生成：

```python
async def act(page):
    return await inspect_matching_items(page, ...)
```

而是返回：

```json
{
  "tool_calls": [
    {
      "function": {
        "name": "inspect_matching_items",
        "arguments": {
          "query": "shoes",
          "max_price": 50.0,
          "required_options": ["Color=Red"]
        }
      }
    }
  ]
}
```

### 5.4 Tool Dispatcher 执行工具

建议新增统一调度函数：

```python
async def dispatch_tool_call(page, tool_call, knowledge_base):
    # 1. 校验函数名是否已注册且允许调用
    # 2. 读取技能源码和参数 Schema
    # 3. 使用 Pydantic 校验 arguments
    # 4. 执行 await skill(page, **validated_args)
    # 5. 验证统一回执
    # 6. 捕获异常并返回结构化结果
    ...
```

调度器负责：

- 拒绝未知或禁用函数；
- 拒绝额外参数；
- 校验参数类型和必填字段；
- 执行已验证技能；
- 捕获异常、超时和恢复记录；
- 确保返回值不包含未等待 coroutine；
- 返回标准化 receipt。

## 6. 统一工具回执

每个技能都应返回统一结构：

```json
{
  "outcome": "success",
  "completed": true,
  "capability": "read",
  "data": {},
  "reason": "",
  "next_action": null
}
```

建议使用三种结果：

```text
success     技能完成了自己的目标
incomplete  技能执行正常，但还需要后续步骤
failure     执行失败或没有完成技能目标
```

例如，读取商品但还没有选择选项：

```json
{
  "outcome": "incomplete",
  "completed": false,
  "capability": "read",
  "data": {
    "axes": ["Flavor Name", "Size"]
  },
  "reason": "Required options were not selected",
  "next_action": "select_options"
}
```

注意：

```text
技能执行成功 ≠ 用户任务完成
```

例如，`inspect_matching_items` 返回成功只能说明读取成功。如果用户要求购买，还必须检查动作能力、购买结果和任务终态。

## 7. Tool Result 返回给 LLM

工具执行后，本轮 LLM 调用结束。外部程序将工具结果作为下一条消息发送给 LLM：

```text
LLM 返回 tool_call
  ↓
外部程序执行工具
  ↓
工具执行完成
  ↓
tool result 加入消息历史
  ↓
重新调用 LLM
```

例如：

```text
第一次：inspect_matching_items
结果：options_required

第二次：select_product_option
结果：success

第三次：buy_first_item
结果：success + /done
```

工具内部的多个浏览器操作由技能代码自己完成；不同技能之间的下一步选择由 LLM 决定。

当前项目中建议保持：

```python
"parallel_tool_calls": False
```

因为浏览器操作通常有顺序依赖，后一个工具需要等待前一个工具改变页面状态。

## 8. FastPath 的改造

当前 FastPath 大致是：

```text
选 Top-1 技能
  ↓
LLM 用 JSON Schema 抽参数
  ↓
Pydantic 校验
  ↓
拼接 async def act(page)
  ↓
codegen_do 执行
```

建议改为：

```text
选 Top-1 Verified Skill
  ↓
把技能注册为 tool
  ↓
LLM 返回 tool_call
  ↓
Tool Dispatcher 校验参数
  ↓
Safety Gate / Epistemic Gate
  ↓
直接执行技能
  ↓
统一回执验证
  ↓
任务终态检查
```

这样可以减少 FastPath 中的 Python 代码拼接和 `await` 错误。

但是 `can_handle_in_one_call` 仍然需要保留，因为 Function Calling 只保证调用格式正确，不保证被调用技能真的能完成用户任务。

## 9. SlowPath 的改造

SlowPath 不应完全移除 CodeGen：

```text
LLM 优先选择已注册工具
  ↓
如果工具能完成当前步骤，则 Function Calling
  ↓
如果没有合适工具，则生成 act(page)
  ↓
sanity_check_codegen_code()
  ↓
codegen_do()
```

适合保留 CodeGen 的情况包括：

- 页面出现了未预先注册的新控件；
- 没有合适的 Verified Skill；
- 需要动态读取页面后生成操作逻辑；
- 需要使用通用 Playwright 操作；
- `as_reference_only=True`，技能只能作为参考。

## 10. Function Calling 的优点

### 10.1 减少代码生成错误

LLM 不再直接写：

```python
await page.title()
```

可以减少漏写 `await`、括号错误、函数名错误和 coroutine 泄漏。

### 10.2 参数校验更直接

工具参数由 JSON Schema 描述，执行前可以直接通过 Pydantic 校验。

### 10.3 安全边界更清晰

LLM 只能调用被注册和允许的工具，而不能随意生成任意技能调用。

### 10.4 日志更容易分析

每次动作都有明确的：

```text
tool name
arguments
result
exception
```

## 11. Function Calling 的限制

### 11.1 不能替代动态 CodeGen

Function Calling 只能调用提前注册的工具。遇到未知页面控件时，仍需要 CodeGen 或通用浏览器工具。

### 11.2 不能解决任务目标误判

即使 LLM 正确调用了 `inspect_matching_items`，也不代表购买任务已经完成。仍然需要：

- 动作能力匹配；
- 统一回执；
- 终态 URL 检查；
- 页面后置验证。

### 11.3 不能替代技能源码验证

Function Calling 只校验调用格式和参数。技能源码仍必须经过：

- 静态检查；
- ReplayGate；
- NoveltyGate；
- 运行期验证。

## 12. 是否需要全面迁移

不建议一次性把所有 CodeGen 改成 Function Calling。

建议优先改造：

- FastPath；
- 参数明确的 Atomic 技能；
- 已验证的 Composite 技能；
- 购买、提交、删除等高风险操作；
- MCP 对外暴露的技能接口。

建议保留 CodeGen 用于：

- 探索任务；
- 页面结构未知的任务；
- 没有现成技能的任务；
- 需要临时组合或直接操作页面的任务。

## 13. 推荐实施顺序

1. 复用已有 `get_openai_chat_tool_param()` 和参数 Schema；
2. 新增 `dispatch_tool_call()`；
3. 让 Dispatcher 只允许已验证技能；
4. 统一技能回执格式；
5. 先在 FastPath 中试用 Function Calling；
6. 增加任务终态和 `post_check` 验证；
7. 在 SlowPath 中加入工具优先、CodeGen 兜底；
8. 对比改造前后的成功率、Token、步骤数、代码错误和序列化错误。

## 14. 结论

Function Calling 最适合被作为稳定技能的安全调用通道：

```text
已验证技能 → Function Calling
未知或动态页面操作 → CodeGen
```

它可以减少 LLM 生成 Python 调用代码造成的 `await`、语法和参数错误，但不能替代技能检索、能力匹配、回执验证和任务终态检查。

最终推荐架构是：

```text
Function Calling 负责稳定工具调用
CodeGen 负责灵活浏览器操作
统一 Dispatcher 负责参数和执行安全
统一 Receipt 负责结果语义
任务终态检查负责确认用户目标是否真正完成
```
