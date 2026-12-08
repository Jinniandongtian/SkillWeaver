# 选项轴硬编码问题修复方案

## 1. 问题概述

当前商品选项处理逻辑把选项轴写死为 `Color:` 和 `Size:`。因此，当商品页面出现 `Flavor:`、`Style:`、`Pack:`、`Weight:` 或其他规格轴时，系统可能无法读取或点击正确的选项，进而把本来符合任务要求的商品误判为不匹配并跳过。

当前相关代码来自已验证的技能快照：

- `buy_item_matching_features` 只接收 `color` 和 `size` 参数；
- `prim_read_item_page` 只解析 `Color:` 和 `Size:`；
- `prim_select_item_options` 只接收并处理 `color` 和 `size`。

页面实际通过 `opt_key` 和 `opt_val` 表示选项轴和值，因此选项轴应该被当作运行时数据，而不是固定的代码分支。

## 2. 改造目标

将选项处理改造成通用接口，使系统可以处理任意选项轴，例如：

```python
{
    "flavor": "Vanilla",
    "style": "Classic",
    "pack": "Pack of 3",
}
```

同时保留旧的 `color` / `size` 调用方式，避免已有技能立即失效。

## 3. 第一阶段：改造 Layer 0 原语

### 3.1 通用读取原语

建议让页面读取原语返回统一结构：

```python
{
    "flavor": {
        "available": ["Vanilla", "Chocolate"],
        "selected": None,
    },
    "pack": {
        "available": ["Pack of 1", "Pack of 3"],
        "selected": None,
    },
}
```

选项轴名称应从页面真实结构中读取。WebShop 页面表单已经提供：

```html
<input name="opt_key" value="Flavor">
<input name="opt_val" value="Vanilla">
```

不要再通过 `startswith("Color:")` 或 `startswith("Size:")` 判断选项类型。

### 3.2 通用选择原语

将接口从：

```python
prim_select_item_options(page, color=None, size=None)
```

改为：

```python
prim_select_item_options(
    page,
    required_options: dict[str, str] | None = None,
)
```

调用示例：

```python
await prim_select_item_options(
    page,
    required_options={
        "flavor": "Vanilla",
        "style": "Classic",
        "pack": "Pack of 3",
    },
)
```

返回值也应使用通用字段：

```python
{
    "selected": {
        "flavor": "Vanilla",
        "style": "Classic",
    },
    "missing": [],
    "clicked": ["Vanilla", "Classic"],
}
```

点击时必须同时匹配选项轴和值，并使用精确匹配，避免同名值或子串造成误点击。

## 4. 第二阶段：改造 Composite 技能

`buy_item_matching_features` 应从固定参数：

```python
color=None, size=None
```

改为：

```python
required_options: dict[str, str] | None = None
```

然后统一转发给通用原语：

```python
selection = await prim_select_item_options(
    page,
    required_options=required_options or {},
)
```

验证逻辑也不应再写死 `selection["color"]` 和 `selection["size"]`，而应遍历任务要求的所有轴：

```python
for axis, expected in (required_options or {}).items():
    if selection["selected"].get(axis.lower()) != expected:
        # 当前商品不符合要求，继续检查下一个候选商品
        continue
```

为了兼容旧调用，可以在过渡期将旧参数转换为字典：

```python
required_options = {
    key: value
    for key, value in {
        "color": color,
        "size": size,
    }.items()
    if value is not None
}
```

## 5. 第三阶段：给两级检索增加原语索引

生产模式当前优先检索 Layer 1 Composite，未命中时才降级到 Layer 0 `prim_*` 原语。

可以在 Tier 1 的技能说明后附加一段极短的原语签名索引，例如：

```text
prim_search_products(page, query)
prim_read_results_page(page)
prim_read_item_page(page)
prim_check_item_feature_text(page, keywords)
prim_select_item_options(page, required_options)
prim_go_to_next_results_page(page)
prim_buy_now(page)
```

这段索引相当于给 LLM 一张基础工具菜单，使它在 Composite 不适用于某个选项轴时，可以直接组合原语完成 SlowPath。

需要注意：索引只负责让 LLM 看见工具，不能替代原语本身的通用化改造。`prim_select_item_options` 仍必须先支持任意选项轴。

## 6. 测试计划

至少增加以下回归测试：

1. `Color + Size`：验证旧任务仍然可用。
2. `Flavor`：验证单独的口味轴可以读取、点击和回读。
3. `Style + Pack`：验证多个非颜色/尺码轴可以同时处理。
4. 多词选项值：例如 `Vanilla Bean`、`Pack of 3`。
5. 商品没有目标选项轴：应返回 `missing` 并跳过该商品。
6. 目标值不存在：不应误点击其他相似值。
7. 同一个值出现在不同轴：必须依据轴名选择，而不能只按按钮文字选择。
8. 旧的 `color` / `size` 参数：验证兼容转换仍然有效。
9. Tier 1 Composite 不适用时：验证 SlowPath 能检索并组合 Layer 0 原语。

## 7. 实施注意事项

- 这些文件位于 `logs/` 下的技能快照目录。正式修复应修改技能生成源、模板或技能库初始化数据，再重新生成并通过静态检查和 Replay Gate；不要只手工修改日志快照。
- 选项轴 key 应统一使用小写进行比较，例如 `Flavor` 转成 `flavor`，但保留页面原始值用于点击和回读。
- 选项值必须使用完整字符串和精确匹配，不能用模糊子串匹配。
- 购买前必须读取页面回执，确认所有要求的选项轴都已选中，再调用 `prim_buy_now`。

## 8. 核心原则

选项轴是页面运行时的数据，不应该写死在函数参数和 `if/elif` 分支中。代码只应负责：

1. 读取页面实际提供的选项轴；
2. 读取每个轴的候选值；
3. 按轴和完整值精确点击；
4. 回读并验证选择结果；
5. 将通用结果交给上层 Composite 继续筛选或购买。
