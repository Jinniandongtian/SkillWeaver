# `OSU-NLP-Group/SkillWeaver` 核心源码拆解与代码级痛点诊断

> **仓库路径**：[SkillWeaver](file:///Users/zhaoyulong/Desktop/agent算法实习项目研究/SkillWeaver)  
> **精读目标**：吃透原版“探索 $\rightarrow$ 蒸馏 $\rightarrow$ 检索 $\rightarrow$ 执行 $\rightarrow$ 局部修复”的全链路源码，并从代码行级别精准定位 **6 个真实硬伤**，作为我们后续改进与消融实验的直接切入点。

---

## 一、 核心源码架构总览（5 大核心文件）

`SkillWeaver` 的整体代码非常精炼，核心逻辑完全集中在以下 5 个文件中：

```mermaid
flowchart LR
    Explore["explore.py\n外层自进化循环\n(Explore / Test 调度)"] --> Attempt["attempt_task.py\n单任务执行循环\n(最多 max_steps 步)"]
    Attempt --> Retrieve["create_skill_library_prompt.py\n& knowledge_base.py\n技能检索与注入"]
    Attempt --> Agent["agent.py\ncodegen_generate + codegen_do\n生成并动态执行 act(page)"]
    Agent --> Patches["environment/patches.py\nMonkey-Patch Playwright\n运行期 Locator 异常恢复"]
    Explore --> Check["check_success.py\nLLM 裁判成功与否"]
    Check -->|成功| KBUpdate["knowledge_base.py\nupdate() + code_verification.py\nAST 静态检查与覆盖合并"]
```

| 模块 | 核心文件与关键函数 | 它在做什么？ |
| :--- | :--- | :--- |
| **1. 外层探索循环** | [explore.py](file:///Users/zhaoyulong/Desktop/agent算法实习项目研究/SkillWeaver/skillweaver/explore.py#L173-L302) (`_run_explore_iteration`) | 按 `explore_schedule` 交替调度两类任务：`explore`（让 LLM 看当前页面提出一个新技能并尝试执行）和 `test`（按交互次数与版本号打分，挑未测函数生成参数去演练）。 |
| **2. 单任务执行环** | [attempt_task.py](file:///Users/zhaoyulong/Desktop/agent算法实习项目研究/SkillWeaver/skillweaver/attempt_task.py#L93-L243) (`attempt_task`) | 先调用 `browser.observe()` 抓截图+A11y树，再检索相关 Skill，随后进入 `max_steps` 循环：每步生成一段 `async def act(page)` 代码并执行，直到调用 `terminate_with_result` 或步数耗尽。 |
| **3. 代码生成与执行** | [agent.py](file:///Users/zhaoyulong/Desktop/agent算法实习项目研究/SkillWeaver/skillweaver/agent.py#L255-L451) (`codegen_generate`, `codegen_do`) | `codegen_generate` 让 LLM 输出 `step_by_step_reasoning + python_code`（自带最多 5 次静态 sanity check 重试）；`codegen_do` 把整个 `knowledge_base.code` 和 `act(page)` 拼进临时 `.py` 文件，用 `importlib.__import__` 动态执行。 |
| **4. 技能库与静态校验** | [knowledge_base.py](file:///Users/zhaoyulong/Desktop/agent算法实习项目研究/SkillWeaver/skillweaver/knowledge_base/knowledge_base.py#L149-L474) + [code_verification.py](file:///Users/zhaoyulong/Desktop/agent算法实习项目研究/SkillWeaver/skillweaver/knowledge_base/code_verification.py#L39-L125) | 把所有技能存在单个 Python 字符串 `self.code` 里；`update()` 让 LLM 把成功轨迹抽象为 `async def` 函数，经 AST 规则+类型检查后，直接用 AST 合并覆盖进 `self.code`。 |
| **5. 运行期定位修复** | [patches.py](file:///Users/zhaoyulong/Desktop/agent算法实习项目研究/SkillWeaver/skillweaver/environment/patches.py#L97-L555) (`apply_patches`, `create_locator_error_wrapper`) | **原版最巧妙的工程设计**：Monkey-Patch 了 Playwright `Locator` 的 `click/fill/type/...` 方法。遇到 `Timeout` 或 `strict mode violation` 时拦截异常，把当前 A11y Tree 编成多选题（MCQ）让 LLM 选出正确元素并现场重写 Locator 继续执行。 |

---

## 二、 代码级硬伤诊断：我们到底要改什么？（6 大真实不足）

精读源码后，你会发现很多论文里没写、但**面试官一听就懂你真读过代码**的真实缺陷：

### 不足 1：技能检索是“全量塞 Prompt 让 LLM 硬选”，根本不是可扩展的 RAG
* **源码证据**：[knowledge_base.py#L438-L473](file:///Users/zhaoyulong/Desktop/agent算法实习项目研究/SkillWeaver/skillweaver/knowledge_base/knowledge_base.py#L438-L473)（`KnowledgeBase.retrieve`）
  * 每次执行任务前，它直接把技能库里**所有函数**的列表全塞给 LLM，让模型输出 `relevant_function_names`。
  * 虽然源码 [L229-L256](file:///Users/zhaoyulong/Desktop/agent算法实习项目研究/SkillWeaver/skillweaver/knowledge_base/knowledge_base.py#L229-L256) 写过一个纯向量点积函数 `get_most_relevant_functions_via_embedding_similarity`，但主流程里根本没启用，且没有任何 BM25 词法匹配、RRF 融合和 Cross-Encoder 重排。
* **导致的后果**：技能库超过 30～50 个后，单次检索 Token 暴涨、延迟变高，且精确参数名/字段名容易漏召回或幻觉。
* **我们的改进（夯实 RAG 基本功）**：替换为 **BM25（匹配函数名/参数名/页面实体）+ Dense Embedding（匹配业务意图）+ 手写 RRF 融合 + Cross-Encoder Rerank** 的两阶段技能检索路由，并单独评测 `Recall@K` 和 `MRR`。

### 不足 2：成功判定极度脆弱，导致严重的“伪成功技能污染”
* **源码证据**：
  1. [check_success.py#L7-L24](file:///Users/zhaoyulong/Desktop/agent算法实习项目研究/SkillWeaver/skillweaver/knowledge_base/check_success.py#L7-L24)：探索任务只把轨迹日志和最后一张截图扔给 LLM 问一句“成功了吗？”，完全没有客观终态断言；
  2. [explore.py#L140-L156](file:///Users/zhaoyulong/Desktop/agent算法实习项目研究/SkillWeaver/skillweaver/explore.py#L140-L156)（`_successfully_executes_function_without_errors`）：测试任务更离谱——只要最后一步调用了目标函数且**没抛 Python 异常**，就直接 `increment_test_count` 标记为已验证！哪怕根本没填对参数或后端没保存成功，也会被盖章放行。
  3. [code_verification.py#L17-L36](file:///Users/zhaoyulong/Desktop/agent算法实习项目研究/SkillWeaver/skillweaver/knowledge_base/code_verification.py#L17-L36)：静态检查只检查了参数类型注解和不能以 `_id` 结尾，**根本没检查函数签名里声明的参数是否在函数体里被实际用到了**（直接导致论文里提到的“定义了 filter 参数却没写进表单逻辑”经典 Bug）。
* **我们的改进（基本功 + 前沿 RSI）**：
  * 补齐 **AST 参数使用率静态检查**（未使用的入参直接打回）；
  * 接入 **客观状态验证器（State Verifier）** 替代纯视觉猜成功。

### 不足 3：技能库“直接覆盖无回滚、无回归回放门控”，存在进化退化风险
* **源码证据**：[knowledge_base.py#L181-L219](file:///Users/zhaoyulong/Desktop/agent算法实习项目研究/SkillWeaver/skillweaver/knowledge_base/knowledge_base.py#L181-L219)（`KnowledgeBase._apply`）
  * 每次 `update()` 只要通过基础 AST 语法检查，就直接 `updated_functions[node.name] = node` 覆盖原函数，没有任何历史回归验证（Replay Gate），也没有 `Draft / Verified / Deprecated` 状态隔离和版本回滚能力。
* **我们的改进（前沿亮点：借鉴 OpenViking）**：建立 **版本化三态技能库 + 回放门控（Replay Gate）**——新合成或修改的 Skill 先入 `Draft`，必须在历史回归用例与边界参数上回放验证无退化，才允许晋升为 `Verified`。

### 不足 4：运行期 Recovery 机制“生产默认关闭、遇错即禁用、且未形成热修闭环”
* **源码证据**：
  1. [attempt_task.py#L100](file:///Users/zhaoyulong/Desktop/agent算法实习项目研究/SkillWeaver/skillweaver/attempt_task.py#L100) & [L324-L331](file:///Users/zhaoyulong/Desktop/agent算法实习项目研究/SkillWeaver/skillweaver/attempt_task.py#L324-L331)：生产调用入口 `cli()` 调 `attempt_task()` 时，`allow_recovery` 默认是 `False`！
  2. [patches.py#L277-L279](file:///Users/zhaoyulong/Desktop/agent算法实习项目研究/SkillWeaver/skillweaver/environment/patches.py#L277-L279)：一旦 Skill 里某行报错，立刻把该函数加进 `disabled_function_names` 禁用，并且注释明确写着 `because we do not apply recoveries mid-trajectory`；
  3. [patches.py#L371-L399](file:///Users/zhaoyulong/Desktop/agent算法实习项目研究/SkillWeaver/skillweaver/environment/patches.py#L371-L399)：每次单步修复都要把整棵 A11y Tree 塞给 LLM 最多重试 5 次，且没有区分“元素定位微变（可局部自愈）”与“页面流程拓扑已变（应熔断降级重探索）”。
* **我们的改进（前沿亮点：借鉴 Stagehand）**：将 Recovery 升级为 **生产级单步局部自愈 + 异步热修闭环（Hotfix $\rightarrow$ Replay Gate $\rightarrow$ v1 升 v2）**，并加入失败类型与重试熔断器。

### 不足 5：缺少真正的“快慢双路径”与 Prefix KV-Cache 意识
* **源码证据**：[agent.py#L200-L252](file:///Users/zhaoyulong/Desktop/agent算法实习项目研究/SkillWeaver/skillweaver/agent.py#L200-L252) & [lm.py#L217](file:///Users/zhaoyulong/Desktop/agent算法实习项目研究/SkillWeaver/skillweaver/lm.py#L217)
  * 哪怕已有 100% 匹配的 Verified Skill，每步依然要把整棵 A11y Tree + `detail: "high"` 高清截图 + 全部历史动作重新拼成一条超长单轮 `user` message 发给多模态大模型，既无法复用 Prefix KV-Cache，也白白浪费了大量 Vision Token 和耗时。
* **我们的改进**：
  * **快路径**：Hybrid RAG 高置信命中 `Verified Skill` 时，跳过高清截图与完整多步规划，直接用轻量模型/Structured Output 抽取参数执行确定性 Playwright 脚本；
  * **慢路径**：仅未命中或快路径熔断时才开启完整视觉+A11y探索，并采用追加式消息历史保护 Prefix KV-Cache。

### 不足 6：模型适配单一 + 代码执行缺乏安全护栏
* **源码证据**：
  * [lm.py#L165-L190](file:///Users/zhaoyulong/Desktop/agent算法实习项目研究/SkillWeaver/skillweaver/lm.py#L165-L190)：强绑定 OpenAI / Azure OpenAI，不支持直接传 `OPENAI_BASE_URL` 切换 DeepSeek / Qwen / 本地模型（不利于低成本复现及强→弱模型迁移实验）；
  * [agent.py#L407-L408](file:///Users/zhaoyulong/Desktop/agent算法实习项目研究/SkillWeaver/skillweaver/agent.py#L407-L408)：直接动态执行生成的 Python 代码，对删除/退款/改价等不可逆写操作没有任何拦截。
* **我们的改进**：扩展 `lm.py` 支持任意 OpenAI-Compatible 端点（DeepSeek/Qwen/本地小模型），并在 Skill 执行网关层加入 Pydantic 参数强校验与高危写操作 Guardrail。

---

## 三、 下一步实操清单（立刻跑通第一个 Demo）

注意到你本机已经装好了 `uv`（`/Users/zhaoyulong/.local/bin/uv`），但默认 PATH 里没有 `docker` 和 `conda`。为了让你**今天就能跑通原版 SkillWeaver 并亲眼看到它的运行轨迹和 Badcase**，建议按下面 3 步推进：

1. **用 `uv` 秒建 Python 3.10 虚拟环境并装依赖 + Playwright**（无需装 Conda）；
2. **给 `lm.py` 加 3 行代码支持自定义 `OPENAI_BASE_URL`**（这样你用 DeepSeek / Qwen / OpenRouter / OpenAI 都能直接跑）；
3. **选一个免 Docker 的本地轻量 Web 靶场（或直接连一个可本地 `npm/python` 启动的开源后台 / Mock ERP 业务系统）**，先跑通 `attempt_task` 和 `explore` 两个核心脚本，把原版轨迹跑出来！
