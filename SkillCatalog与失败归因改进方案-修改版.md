# SkillCatalog 注入 + 失败原因归一化 + 动态替代技能选择方案

> 面向 TaskWorkingMemory / LoopGuard 的改进设计：全量 KB 元数据轻量目录、5 类失败归因、按「技能层级 × 失败原因」动态挑选替代技能与差异化冷却策略。

---

## 一、给 TaskWorkingMemory 注入轻量 SkillCatalog（全量 KB 元数据，零站点硬编码）

不再只传一个扁平的 `known_skill_names: set[str]`（之前还漏掉了 two_tier 模式下的全部 `prim_*`），改为在 `attempt_task()` 初始化时从完整 knowledge_base 抽取一个轻量目录：

```python
@dataclass(frozen=True)
class SkillProfile:
    name: str
    layer: Literal["atomic", "composite"]          # 来自 kb.metadata["functions"][name]["layer"]，无则按 AST/前缀兜底
    capability: Literal["read", "search", "stage", "commit"]  # 复用 receipt.infer_skill_capability()
    dependencies: tuple[str, ...]                  # 复合技能内部调用的底层技能（来自 metadata 或 AST 提取）
```

这样 WorkingMemory 天然知道两件事：

- 谁是复合技能、谁是原子技能、各自负责哪类能力（search / read / stage / commit）；
- 每个复合技能底下拆开对应哪几个原子依赖（例如 `inspect_matching_items` 的 `dependencies` 就是它实际调用的搜索/打开/读取原语，完全不需要硬编码任何 WebShop 函数名，换到管理后台、论坛或 GitLab 也 100% 通用）。

---

## 二、将失败原因归一化为 5 类 FailureCategory

把 `status_label`、`receipt_class`、`exception`、`validation_error` 确定性归类为 5 种语义原因：

| FailureCategory | 触发信号 | 本质含义 |
| --- | --- | --- |
| **filter_miss** | `no_match`, `not_found`, `no_results`, `out_of_budget`, `keyword_mismatch`, `empty` | 过滤条件过严或搜索词偏窄，没找到合适对象 |
| **needs_followup** | `options_required`, `needs_selection`, `staged`, `incomplete`, `partial` | 目标对象其实找到了，但当前技能能力不足以完成选规格/提交 |
| **arg_error** | `validation_error`, `TypeError`, `ValueError`, `KeyError` | 调用参数或解析写错了，不是技能本身不行 |
| **locator_or_env** | `TimeoutError`, `strict mode violation`, `Playwright Error` | 页面元素/选择器不匹配，或页面状态不满足前置条件 |
| **no_progress_void** | `output=None` 且页面 URL/A11y 无变化 | 空转无推进（**注**：若 `output=None` 但 URL 实际发生了跳转，属于正常推进，不计入失败，顺手彻底修掉昨天 `ws_p1k_0319` 的误杀 Bug！） |

---

## 三、按「技能层级 × 失败原因」动态挑选替代技能 + 差异化冷却策略

| 失败技能层级 | 失败类别（FailureCategory） | 动态挑选的最佳替代技能（从 SkillCatalog 实时筛出，排除冷却/禁用项） | 是否触发冷却（Cooldown）？ |
| --- | --- | --- | --- |
| **composite** | **filter_miss**（如 no_match / out_of_budget） | 优先拆解为该复合技能自身的 `dependencies` 中 `capability in {"search", "read"}` 的原子技能；若无依赖记录，则选 KB 中其他 atomic 的 search/read 技能 | **是**（2 次强警告，3 次冷却 2 步，逼迫拆解） |
| **composite** | **needs_followup**（如 options_required） | **绝对不建议重搜！** 动态挑选 KB 中 `capability in {"stage", "commit"}` 的原子技能（若已在详情页，直接选规格/提交；或选具备 commit 能力的其他复合技能） | **是**（连续 2 次卡在同一步即警告，3 次冷却，防止像 0315 连调 10 次） |
| **composite** | **locator_or_env** | 优先选同 capability 的其他 Verified 技能，或降级到 `dependencies` 原子技能 / `execute_playwright_code` | **是**（3 次冷却） |
| **composite** | **arg_error** | 不换技能，提示对照该技能的参数 Schema 修正参数类型/必填项 | **否**（参数写错不该封禁技能） |
| **atomic** | filter_miss / not_found | 提示放宽查询/检查分页，动态推荐 KB 中同为 search 或 read 的其他原子技能（如翻页/读取当前页信息） | **否**（原子是底座，锁死会失去操作能力；仅记录已试查询与实体防重复） |
| **atomic** | arg_error（如把 `"Size=Small"` 误传成 `option_label`） | 提示核对当前页面 A11y 树上的真实按钮/控件文本及参数 Schema，必要时先调 read 类原子读取页面选项 | **否** |
| **atomic** | locator_or_env | 提示当前原子选择器可能与当前页面不匹配：推荐先调 read 类原子确认页面状态，或切到 `execute_playwright_code` 直接按当前 A11y 树操作 | 仅单技能软提醒，不全局封锁其他原子（连续 3 次同类超时可短期冷却该特定原子 1 步并强制引导走 `execute_playwright_code`） |
| **raw_playwright / execute_playwright_code** | 任意失败（如 Back to Search 严格模式错） | 根据当前页面 URL 动态推荐 KB 中可用的 Verified 技能（首页/搜索页 → search 技能；详情页 → read/stage/commit 技能） | **否**（引导回归已验证技能） |

---

## 四、这套改进顺手带来的 3 个额外收益

1. **彻底消除站点硬编码**：`working_memory.py` 和 `loop_guard.py` 中不再出现任何一个写死的 WebShop 函数名，推荐的每个替代技能都来自当前任务真实可用的 SkillCatalog（绝不会推荐一个当前 KB 里根本不存在或已被禁用的技能）。

2. **顺手修掉昨天 v0-top 的 2 个真实 Bug**：
   - **SkillCatalog 覆盖完整 knowledge_base**（two_tier 模式下全部 `prim_*` 不再漏识别）；
   - **`output=None` 且 URL 正常推进时不再算语义失败**，彻底杜绝误杀 `ws_p1k_0319` 这类正在走向成功的轨迹。

3. **直接丰富第 3 层 RL 特征**：`to_rl_features()` 同步新增 `last_skill_is_composite`、`last_failure_is_filter_miss`、`last_failure_is_needs_followup`、`last_failure_is_arg_error`、`last_failure_is_locator_error`，后续接 Contextual Bandit / 步级 RL 时，状态区分度直接拉满。

---

## 五、两条必须补充的实现约束

### 1. 推荐技能必须限制在“当前可用技能”内

动态替代技能不能只从全量 SkillCatalog 中挑选，还必须经过当前任务可用性过滤。推荐结果至少需要同时满足：

- 当前任务实际暴露给 LLM 的技能；
- 已通过验证、未被禁用的技能；
- 不在当前 cooldown 中的技能；
- 与当前页面状态和任务能力要求匹配的技能。

否则可能出现“系统推荐了一个技能，但该技能没有出现在当前工具列表中”的问题，LLM 即使接受了建议也无法执行。

因此动态替代技能选择应当遵循：

```text
全量 SkillCatalog
→ 过滤 verified / visible / enabled / not-cooldown
→ 根据当前页面和任务能力过滤
→ 按失败原因与技能层级排序
→ 推荐 1～3 个当前确实可以调用的技能
```

推荐结果还应保留未命中的原因，例如“候选技能已被禁用”或“当前页面不满足前置条件”，便于调试和离线分析。

### 2. `output=None` 不能单独作为失败

`output=None` 只表示技能没有返回结构化回执，不等于技能一定执行失败。浏览器点击、跳转或写入动作可能正常完成，但 Python 函数没有显式 `return`，最终同样会得到 `None`。

因此不能仅依据：

```text
output is None
```

就把本步标记为失败或触发技能冷却。只有在同时观察到足够证据时，才应归类为 `no_progress_void`，例如：

- `output=None`；
- URL 没有变化；
- Accessibility Tree 或页面状态没有变化；
- 动作本身不是允许无回执的只读/幂等动作；
- 最好连续出现至少 2 次，或同时被 LoopGuard 判定为无进展。

如果 `output=None` 但 URL 或页面状态发生了有效变化，应视为“执行结果未回执，但页面有推进”，不能算作语义失败，也不应立即冷却技能。

在实现上，失败归因需要同时接收技能回执和执行后的页面状态；不能只在 `classify_receipt()` 中根据返回值单独决定。`classify_receipt()` 负责识别回执格式，页面是否推进则由执行层 / LoopGuard 提供证据。
