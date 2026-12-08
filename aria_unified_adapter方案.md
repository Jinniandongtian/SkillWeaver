# 统一 ARIA 规范下的跨 Benchmark 适配方案

## 1. 背景

当前 WebShop 的商品选项可以通过后端数据表示：

```python
product["options"] = {
    "flavor name": ["Pecan", "Original"],
    "size": ["Pack of 1", "Pack of 12"],
}
```

页面操作代码则通过可访问性结构读取选项轴和选项值，例如使用 `role="group"`、`aria-label` 和按钮状态。

问题在于，后端商品数据、浏览器页面结构、技能函数参数和用户自然语言并不是同一种格式。当前系统对 WebShop 的页面结构和技能参数存在隐含假设，因此换评测基准后，原有读取逻辑可能无法直接复用。

本文假设：所有评测 benchmark 都严格遵守统一的 ARIA 规范，并且能够正确提供选项组名称、选项名称、选中状态和可定位的交互元素。

## 2. 当前面临的问题

### 2.1 多种数据格式没有统一转换层

系统中同时存在以下格式：

```text
用户任务文本
    ↓
LLM 抽取的技能参数
    ↓
WebShop 后端 product["options"]
    ↓
浏览器 ARIA 页面结构
    ↓
技能函数的 options / required_options
```

这些格式之间没有明确、统一的中间表示。

例如用户说“选择 12 件装”，页面可能实际显示为“Pack of 12”，技能参数又可能要求：

```json
{
  "options": {
    "size": "Pack of 12"
  }
}
```

如果 FastPath 在打开商品页前就填写这个参数，就可能依赖 LLM 猜测页面标签。

### 2.2 `fast_path.py` 是纯文本抽取，无法看到页面选项

`extract_args_text_only` 主要根据任务文本、技能文档和 JSON Schema 抽取参数。它不能直接读取商品详情页中的真实选项。

因此它适合抽取：

- 商品搜索关键词；
- 数量；
- 用户明确写出的过滤条件；
- 是否执行某个动作。

它不应该提前确定：

- 页面真实的选项轴名；
- 页面按钮的精确文本；
- 商品详情页才会出现的 ID；
- 用户没有明确说明的页面状态。

### 2.3 当前选项读取逻辑与 WebShop 页面结构耦合

当前页面原语能够读取 WebShop 中类似 `role="group"` 的结构，但读取结果还没有被定义为跨 benchmark 的标准数据对象。

如果其他 benchmark 使用 `fieldset` 或 `radiogroup`，即使它们表达的是相同语义，也需要在读取层完成统一转换。

### 2.4 `options` 和 `required_options` 容易要求调用方提前知道页面字段

当前参数格式通常类似：

```json
{
  "options": {
    "flavor name": "Pecan",
    "size": "Pack of 12"
  }
}
```

这种格式要求调用方提前知道页面中的轴名和准确选项文本，容易产生：

- 轴名猜错；
- 选项文本猜错；
- 参数键名不匹配；
- 选项存在但没有被正确点击。

### 2.5 页面读取成功不等于动作执行成功

ARIA 可以告诉系统某个按钮存在、是否选中、是否禁用，但不能单独证明：

- 点击后商品是否真的切换；
- 价格是否发生变化；
- 商品是否进入购物车；
- 提交按钮是否执行了不可逆动作。

因此仍需要执行后的状态验证和不可逆动作门控。

## 3. 统一 ARIA 前提下可以简化什么

如果所有 benchmark 都提供完整且正确的 ARIA 信息，那么以下复杂情况可以去掉：

- 为每个 benchmark 单独编写页面选项解析器；
- 依赖 `Color`、`Size` 等固定轴名；
- 为普通选项优先使用 Screenshot/OCR；
- 针对不同 HTML 结构反复改写上层技能逻辑。

`fieldset`、`radiogroup`、`group` 等底层结构可以由同一个读取适配器转换成统一结果。

在这个假设下，原先“页面没有可读结构”或“只能使用视觉/坐标操作”的情况不再是常规路径。

但这只解决页面结构读取问题，不能自动解决任务意图解析、动作安全和结果判断问题。

## 4. 最小改动方案

### 4.1 保持 FastPath 的主体逻辑不变

当前 `fast_path.py` 主要负责：

- 候选技能选择；
- 文本参数抽取；
- 参数可观测性分类；
- FastPath / SlowPath 路由；
- 不可逆动作门控。

它本身不需要负责遍历页面中的每个选项轴。

因此，最小改动方案是不重写 FastPath，而是在页面操作层增加一个通用 ARIA 读取适配器。

### 4.2 增加统一的 `read_option_axes`

适配器负责兼容 `group`、`radiogroup` 和 `fieldset` 等等价结构，并统一输出：

```json
{
  "Flavor Name": [
    {
      "label": "Pecan",
      "selected": false
    },
    {
      "label": "Original",
      "selected": false
    }
  ],
  "Size": [
    {
      "label": "Pack of 1",
      "selected": false
    },
    {
      "label": "Pack of 12",
      "selected": false
    }
  ]
}
```

页面使用什么具体 HTML 标签由适配器内部处理，上层逻辑只接收这个统一格式。

### 4.3 保持旧的 `options` 参数格式

如果现有技能已经接受：

```python
options = {
    "Flavor Name": "Pecan",
    "Size": "Pack of 12",
}
```

那么第一阶段不需要修改技能函数签名，也不需要修改 FastPath 的 JSON Schema。

读取适配器只要继续返回上层已经使用的格式，现有的选项选择逻辑就可以继续工作。

### 4.4 只增加来源检查

对于购买、结算、删除等不可逆动作，建议增加一个轻量检查：

```text
页面选项必须来自 ARIA 实际观察，不能只来自 LLM 猜测。
```

例如保存：

```json
{
  "label": "Pack of 12",
  "source": "aria",
  "confidence": 0.98
}
```

如果参数没有页面观察证据，就让 FastPath 降级到需要页面检查的流程。

## 5. 推荐的统一内部结构

虽然第一阶段可以保持旧格式，但建议逐步引入以下结构。

### 5.1 页面观察对象

```python
Observation(
    option_groups=[
        OptionGroup(
            name="Flavor Name",
            options=["Pecan", "Original"],
            selected=[]
        )
    ],
    source="aria"
)
```

### 5.2 用户选择意图

```json
{
  "selection_intents": [
    {
      "concept": "flavor",
      "value": "pecan"
    },
    {
      "concept": "pack_count",
      "value": 12
    }
  ]
}
```

### 5.3 解析后的真实页面选择

```json
{
  "selections": [
    {
      "axis": "Flavor Name",
      "label": "Pecan",
      "source": "aria",
      "confidence": 0.99
    },
    {
      "axis": "Size",
      "label": "Pack of 12",
      "source": "aria",
      "confidence": 0.98
    }
  ]
}
```

`selection_intents` 表达用户想要什么，`selections` 表达页面上最终选中了什么。两者分开可以避免把自然语言直接当成页面参数。

## 6. 为什么这样改

### 6.1 避免依赖固定轴名

系统不再写死 `Color`、`Size`、`Flavor`，而是读取 ARIA 的真实可访问名称。

因此 `Flavor Name`、`Scent`、`Style` 和 `Pack` 都能按照同一套逻辑处理。

### 6.2 降低跨 benchmark 的改动量

换 benchmark 时，只要它遵守统一 ARIA 协议，通常只需要确认读取适配器能拿到页面快照，上层技能和 FastPath 不需要重写。

### 6.3 避免 LLM 提前猜测页面值

LLM 可以先提取“用户想要什么”，但真实页面标签必须由 ARIA 观察结果确定。

### 6.4 保持现有代码兼容

通过保持旧的 `options` 输出格式，第一阶段可以只修改读取适配器，不需要同时修改技能库、FastPath、SlowPath 和评测器。

### 6.5 保留安全门控

统一 ARIA 解决的是“怎么读页面”，不是“什么时候可以提交”。不可逆动作仍需要根据页面观察证据和执行后的状态变化进行判断。

## 7. 是否需要修改 `fast_path.py`

### 第一阶段：可以不改

满足以下条件时，`fast_path.py` 可以保持不变：

- 技能参数仍然使用现有的 `options` 格式；
- 页面读取适配器输出与现有逻辑兼容的字典；
- FastPath 不直接承担页面遍历；
- 不可逆技能已有页面观察或安全降级机制。

### 第二阶段：建议小幅修改

当需要进一步减少参数猜测时，再让 `extract_args_text_only` 输出：

```json
{
  "selection_intents": [
    {
      "concept": "pack_count",
      "value": 12
    }
  ],
  "requires_page_observation": true
}
```

之后由 ARIA 读取器完成真实标签解析。

这个改动不是跨 benchmark 适配所必需的，而是为了提高 FastPath 的参数可靠性。

## 8. 推荐实施顺序

1. 新增通用 `read_option_axes()`。
2. 支持 `group`、`radiogroup` 和 `fieldset` 的统一转换。
3. 保持旧的 `options` 返回格式。
4. 使用 WebShop 现有评测重新验证商品选项选择。
5. 给不可逆动作增加 `source="aria"` 的证据检查。
6. 后续再把 `required_options` 逐步迁移为 `selection_intents` 和 `selections`。

## 9. 最终结论

在“所有 benchmark 都严格遵守统一 ARIA 规范”的前提下，不需要为每个 benchmark 重写完整 adapter。

最小改动是：

```text
只改页面选项读取适配器
    ↓
fieldset / radiogroup / group
    ↓
统一的选项轴和选项值格式
    ↓
继续复用现有 options、技能和 FastPath 逻辑
```

因此，情况二和情况三作为“页面结构不统一、无法读取选项”的问题可以消失；但任务意图映射、参数来源确认、不可逆动作门控和结果验证仍然需要保留。

