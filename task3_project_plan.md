# 任务三：无 API 内部 Web 系统的“技能自进化”Agent 框架项目规划

> **核心策略**：**先复现开源（SkillWeaver） $\rightarrow$ 抓真实失败轨迹（Badcase Taxonomy） $\rightarrow$ 补齐扎实基本功（Hybrid RAG / Schema / 评测） $\rightarrow$ 攻克前沿痛点（回放门控 RSI + 运行时局部自愈 + 强弱模型迁移）**。  
> **目标周期**：5 周（单人可落地，最终产出可撑起 40 分钟大厂应用算法岗深度面试的完整代码仓 + 实验报告 + Demo）。

---

## 一、 项目全景与架构定位

```mermaid
flowchart TD
    Task["真实业务任务流: 无API内部Web系统 (如电商管理后台 / GitLab / ERP)"] --> Router

    subgraph Base["基础底座层 (夯实大厂面经核心基本功)"]
        SkillRAG["1. Skill Hybrid RAG + Rerank\n(BM25参数签名 + Dense意图 + RRF + Cross-Encoder)"]
        Schema["2. Tool Schema 强校验 & 安全护栏\n(Pydantic参数校验 + 高危写操作拦截)"]
        Browser["3. 浏览器底座 & Context工程\n(Playwright + A11y树裁剪 + 保KV-Cache历史流)"]
        Verifier["4. 客观终态验证器 (State Verifier)\n(后端DB/页面DOM断言 + JSONL全链路指标)"]
    end

    subgraph Frontier["前沿改进层 (直击 SkillWeaver 开源痛点)"]
        Router["快慢双路径路由器\n(命中Verified Skill走快路径 / 未命中走慢探索)"]
        Distill["轨迹技能蒸馏器\n(成功轨迹 -> 参数化 Python API Skill)"]
        ReplayGate["回放门控验证器 (类OpenViking)\n(历史回归用例 + 边界单测通过才准晋升)"]
        Heal["运行时局部自愈与热修 (类Stagehand)\n(DOM微变/Strict Mode报错 -> 单步重定位 + 触发Skill热修)"]
        Store["版本化技能库\n(Draft / Verified / Deprecated 三态管理)"]
    end

    Router --> SkillRAG
    SkillRAG --> Store
    Router -->|命中 Verified Skill: 快路径| Schema
    Router -->|未命中: 强模型慢探索| Browser
    Schema --> Browser
    Browser -->|单步DOM异常| Heal
    Heal -->|补救执行并提交热修Patch| ReplayGate
    Browser --> Verifier
    Verifier -->|慢探索成功| Distill
    Distill --> ReplayGate
    ReplayGate -->|回放无退化: 晋升入库| Store
    ReplayGate -->|回放失败: 拦截污染| Store
```

### 为什么这套设计能同时打通“前沿视野”与“扎实基本功”？
| 维度 | 你真正学到并落地的内容 | 对应大厂算法岗高频考点 |
| :--- | :--- | :--- |
| **基本功 1：RAG 与检索重排** | 技能库膨胀到 30～100 个 API 后，用 **BM25 + Dense + RRF + Cross-Encoder Rerank** 做精准技能路由，并量化测 `Recall@K` / `MRR` | Hybrid RAG、RRF 公式、Bi-Encoder vs Cross-Encoder、Tool Scaling |
| **基本功 2：Tool Use 与安全** | Pydantic 强类型校验拦截漏参/错参；高危不可逆操作（删除/改价/退款）规则门控 | Function Calling 稳定性、Structured Output、Agent Safety |
| **基本功 3：Context 与工程** | Accessibility Tree 节点裁剪降噪、长轨迹前缀冻结（KV-Cache 意识）、Python `asyncio` 异步执行与超时熔断 | Context Engineering、KV-Cache 命中、长程循环防卡死 |
| **基本功 4：客观评测闭环** | 摒弃纯主观打分，用 Web 后台终态/DB 状态做 Hard Verifier，建自动化消融实验流水线 | Agent 评测体系、Badcase 归因、防 Reward Hacking |
| **前沿亮点：RSI 与自愈** | **回放门控防技能污染**（OpenViking 思想） + **单步局部自愈与热修**（Stagehand 思想） + **强模型蒸馏 $\rightarrow$ 弱模型执行迁移** | 递归自进化（RSI）、快慢双路径、推理降本增效 |

---

## 二、 靶场环境选型（轻量化避坑指南）

> [!TIP]
> 完整部署 WebArena 全部 5 个站点对本地机器内存和磁盘压力很大。**单人项目强烈建议“单站点深挖”**，把精力花在算法和框架上，而不是和运维环境死磕。

推荐二选一作为你的“无 API 内部 Web 业务系统”靶场：
1. **首选：WebArena 单站点 — `Shopping Admin`（Magento 电商管理后台）或 `GitLab`**
   * **优势**：`SkillWeaver` 原生直接支持，有现成的任务集和评测断言（Evaluator），且最贴近大厂真实的“内部运营后台 / 研发平台”场景；单个 Docker 容器在本地即可跑起。
2. **备选（若本机跑不动 WebArena 镜像）：轻量开源本地 Web 应用（如 `Plane` / `Ghost` / `Saleor` / 自建轻量 Mock ERP 后台）**
   * **优势**：启动极快，且你可以**人为注入“前端 DOM 改版（例如改按钮 ID/加一个同名搜索框）”**，专门用来做 **“DOM 变动局部自愈”** 的可控对照实验！
   * *(注：即使选 WebArena，也可以通过 Playwright 的 `page.add_init_script` 动态微调 DOM 属性来稳定复现“前端改版”实验。)*

---

## 三、 5 周分阶段执行路线图

### Phase 1（第 1 周）：复现 `SkillWeaver` Baseline + 抓真实 Badcase 分布
**核心目标**：先跑通原版开源项目，亲手拿到第一手失败证据，绝不拍脑袋做改进。

1. **环境搭建与源码精读（Day 1–3）**
   * Clone `OSU-NLP-Group/SkillWeaver`，配置 Conda + Playwright + 单站点靶场。
   * **精读 4 个核心模块**（边读边画调用时序图）：
     1. 网页观测压缩：如何把原始 DOM 转成精简的 Accessibility Tree；
     2. 探索与任务提出（Propose / Explore）：Agent 如何在网站上自主探索功能；
     3. 技能蒸馏（Synthesis）：成功轨迹如何被抽象成带 docstring 的 Python Playwright 函数；
     4. 技能库注入与调用（Execution）：推理时如何把已有技能库塞给 LLM 调用。
2. **跑通原生 Baseline 并建立失败归因表（Day 4–7）**
   * 固定一个高性价比基座模型（如 `DeepSeek-V3` / `Qwen3` / `GPT-4o`），在 **30～40 个连续的业务任务流**（包含同流程变体任务，如不同条件的订单查询、商品改价、报表导出）上跑一遍原生 `SkillWeaver`。
   * **关键动作**：把所有失败轨迹（Trajectory）逐条人工翻看，统计出你的 **Badcase Taxonomy（失败死因占比表）**。
   * 重点验证开源原版的 **4 类已知高频硬伤**：
     * **硬伤 A（技能检索与路由失效）**：技能数量增多后，全量塞入 System Prompt 导致注意力稀释，模型要么没认出已有 Skill，要么调错 API；
     * **硬伤 B（技能污染与伪成功入库）**：原版依赖 LLM 自评验证，经常把“漏用参数、硬编码值、实际未生效”的残次 Python Skill 写进库，导致后续任务连锁失败；
     * **硬伤 C（DOM 脆弱性与 Strict Mode 崩溃）**：页面微调或出现多个同名元素触发 Playwright `strict mode violation` 时，整条脚本直接报错退出，没有局部补救能力；
     * **硬伤 D（参数幻觉与越权风险）**：传入错误类型/缺失必填参数，或直接执行不可逆写操作无拦截。

> **第 1 周里程碑交付物**：可复现的 Baseline 跑分脚本 + 一份带真实案例截图/日志的 `badcase_analysis.md`。

---

### Phase 2（第 2 周）：重构“基础底座层”（把大厂面经必考点写进代码）
**核心目标**：针对硬伤 A、D 和评测可信度，不依赖黑盒重框架，亲手把核心基础组件写扎实。

1. **手写 Skill Hybrid RAG + Rerank 路由模块**
   * **为什么不用纯向量？** 业务意图（如“把某类商品批量打折”）靠 Dense Embedding 召回，而精确的参数名/页面实体名（如 `sku_id`, `order_status`）靠 **BM25** 召回效果远好于纯向量。
   * **实现细节**：
     * 用 `rank_bm25` + 轻量 Embedding 模型（如 `bge-m3` / `text-embedding-3-small`）做双路召回；
     * **自己手写 RRF（Reciprocal Rank Fusion）融合排序**；
     * 接入 Cross-Encoder Reranker（如 `bge-reranker-v2-m3`）精选 Top-3/Top-5 Skill 注入 Context；
     * 单独构造 50 条“任务描述 $\rightarrow$ 正确 Skill”的评测对，量化对比 `纯向量` vs `BM25` vs `Hybrid+Rerank` 的 `Recall@3` 和 `MRR`。
2. **Tool Schema 强校验与安全护栏（Guardrail）**
   * 每个蒸馏出的 Python Skill 强制绑定标准 **Pydantic Schema + 类型契约**，调用前做静态参数检查与必填项拦截，报错信息直接结构化返回给 Agent 重试。
   * 为写操作打标签（`read_only` vs `mutating`），高危动作触发二次确认或沙盒 Dry-Run 拦截。
3. **客观终态验证器（State Verifier）与全链路埋点**
   * 搭建统一的 JSONL 轨迹记录器，精确记录每条任务的：`Success (Hard Verifier)`、`Total Steps`、`Prompt/Completion Tokens`、`Latency (s)`、`Fast-Path Hit Rate`、`Failure Category`。

> **第 2 周里程碑交付物**：独立的 `skill_retriever` 模块（含检索消融数据）+ 结构化评测埋点流水线。

---

### Phase 3（第 3～4 周）：实现“前沿能力层”（受控 RSI 自进化 + 运行时局部自愈）
**核心目标**：针对硬伤 B、C，落地最具差异化的前沿系统机制。

1. **版本化技能库 + 回放门控（Replay Gate，借鉴 `OpenViking` 思想）**
   * 将技能库改造为三态生命周期文件系统：
     * `skills/draft/`：刚从成功轨迹蒸馏出的候选 Python API；
     * `skills/verified/`：通过门控验证、允许快路径直接调度的正式技能；
     * `skills/deprecated/`：失效或被新版本替代的历史技能（保留版本号与回滚能力）。
   * **回放门控机制**：
     * 候选 Skill 进入 `draft` 后，系统自动构造 **2 项验证**：① **参数覆盖静态检查**（AST 检查函数签名里的所有参数是否在函数体中被实际使用，直接根治 SkillWeaver 论文中经典的“定义参数却未传入表单”Bug！）；② **历史回归回放**（用新参数变体在沙盒重放验证终态断言）。
     * **晋升规则**：只有“回放通过且无旧用例退化”的 Skill 才晋升到 `verified/`，否则打回重写或丢弃。
2. **快慢双路径 + 运行时局部自愈降级（借鉴 `Stagehand` 思想）**
   * **快路径（Fast Path）**：Hybrid RAG 命中 `Verified Skill` 且置信度达标 $\rightarrow$ LLM 只负责填参数，Playwright 直接确定性执行（耗时从几十秒降到 2～5 秒，Token 降幅 70%+）。
   * **单步局部自愈（Step-level Self-Healing）**：
     * 在封装的 Playwright 执行器里捕获 `TimeoutError` / `StrictModeViolation` / `ElementNotFound`；
     * **关键创新**：不中断整条任务重头慢探索！而是把当前页面精简后的 Accessibility Tree + 失败的该行代码/意图发给模型，**仅对该单步做局部重定位（Local Re-grounding）**完成点击/输入，接着继续执行脚本后续步骤；
     * 若局部自愈成功，异步把新的 Selector Diff 提炼成 **Hotfix Patch**，送入回放门控升级该 Skill 版本（v1 $\rightarrow$ v2）。
3. **高光实验：强模型探索 $\rightarrow$ 弱模型执行的跨模型迁移**
   * 用强模型跑前 20 个探索任务，沉淀出一批高质量的 `Verified Skills`；
   * 冻结技能库，切换到便宜/轻量级小模型（如 `Qwen2.5/3-7B/14B` 或 `GPT-4o-mini` / `DeepSeek-Chat`），在后续 30 个测试任务上跑对照：
     * **对照组**：弱模型原生零样本跑 Web 任务；
     * **实验组**：弱模型挂载强模型蒸馏的 `Verified Skill Library` + 局部自愈框架。

> **第 3～4 周里程碑交付物**：完整的自进化与局部自愈运行时代码 + 跨模型迁移实验脚本。

---

### Phase 4（第 5 周）：严谨消融实验、系统边界总结与面试收口
**核心目标**：用无可挑剔的定量数据和深度反思，把代码变成简历上的“SSP 级王牌项目”。

#### 1. 必做的 4 组消融实验（Ablation Study）
在相同的 40～50 个连续业务任务流（并在中途人为注入 1 次前端 DOM 结构微调模拟真实业务发版）上对比：

| 实验组 | 配置说明 | 核心观测指标 |
| :--- | :--- | :--- |
| **Exp 0 (Vanilla)** | 纯基础 Web Agent（无技能库，每次从零看页面操作） | 成功率、平均步数、平均耗时、平均 Token |
| **Exp 1 (Baseline)** | 复现原版 `SkillWeaver`（无 RAG 路由 / 无回放门控 / 无自愈） | 观察后期是否出现技能污染 & DOM 改版后崩盘 |
| **Exp 2 (+Base)** | `SkillWeaver` + **Hybrid RAG 路由 + Schema 校验** | 验证技能路由准确率提升与参数类报错下降 |
| **Exp 3 (Full Ours)** | 完整版（+ **回放门控 + 单步局部自愈与热修**） | 观察污染归零、DOM 改版恢复率、快路径命中率 |
| **Exp 4 (Transfer)** | **弱模型直跑 vs 弱模型挂载强模型 Verified 技能库** | 验证跨模型提点幅度与单任务 API 成本降幅 |

#### 2. 必须提前想透的系统边界（面试官高压追问标准答案）
* **边界 1：什么时候不该合成 Skill？** —— 一次性非重复任务、或依赖高度动态非线性推理的任务（合成成本 > 复用收益），需要在路由器里基于“任务频次/结构相似度”决定是否触发蒸馏。
* **边界 2：局部自愈的失效边界在哪里？** —— 仅能修复“元素定位变动/文案微调/单步布局变化”；如果整个业务流程从 2 步变成了 5 步（状态机拓扑改变），必须主动熔断局部自愈，降级回完整的慢路径重新探索并标记旧 Skill `Deprecated`。
* **边界 3：安全与合规边界** —— 涉及验证码/反爬风控或真实资金不可逆操作时，框架必须显式交还控制权给人类（Human-in-the-Loop），而非强行绕过。

---

## 四、 同步基本功学习清单（边做项目边吃透面试八股）

不要孤立地背八股，按周把原理和项目代码绑定起来学：
* **第 1 周同步学**：ReAct vs Plan-and-Execute、Playwright 异步机制（`asyncio`）、Accessibility Tree vs 视觉截图（VLM）的 Token/精度 Trade-off。
* **第 2 周同步学**：BM25 原理、Dense Retrieval、**手写 RRF 融合代码**、Bi-Encoder vs Cross-Encoder Rerank、Structured Output（Constrained Decoding / CFG 原理）。
* **第 3 周同步学**：Prefix KV-Cache 为什么会被动态修改的前缀破坏、Agent 记忆分类（Episodic / Semantic / Procedural Memory）、防 Reward Hacking 思想。
* **第 4～5 周同步学**：Agent 评测指标（`pass@k` vs `pass^k`、轨迹归因）、以及如果未来要把“局部自愈/技能路由能力”内化回小模型，如何用你收集的轨迹构造 SFT / DPO / GRPO 数据（讲出“Harness 补偿 $\rightarrow$ 数据飞轮 $\rightarrow$ Post-training 内化”的闭环视野）。
