# `SkillWeaver` 核心源码逐行精读通关指南（零基础友好版）

> **阅读铁律**：读开源 Agent 框架**千万不要按文件夹从上到下硬啃**，也不要被几百行的格式清洗/日志代码劝退。  
> 正确的读法是**顺着“一条任务的数据流”从主干读到分支**。下面 5 关走完（预计 40～60 分钟），你就能彻底把整个框架装进脑子里！  
> *(注：我已经把中文【文件导读】和【核心步骤/痛点注释】直接写进了对应源码文件里，点下方链接即可直接跳到对应行对照着看。)*

---

## 推荐阅读路线（5 关打通全链路）

```mermaid
flowchart LR
    S1["第 1 关\nexplore.py\n看清大循环骨架"] --> S2["第 2 关\nattempt_task.py\n看清单任务怎么跑"]
    S2 --> S3["第 3 关\nagent.py\n看懂动态执行黑科技"]
    S3 --> S4["第 4 关\nknowledge_base.py\n看懂技能怎么存/搜/变"]
    S4 --> S5["第 5 关\npatches.py\n看懂报错怎么单步救场"]
```

---

### 第 1 关：先看全局大循环 — `explore.py`（预计 10 分钟）
**脑子里带着的问题**：*“这个系统是怎么自己给自己出题、自己练、然后自己进化的？”*

* **直接跳这里读**：
  1. 先读文件最顶部的中文导读：[explore.py#L1-L14](file:///Users/zhaoyulong/Desktop/agent算法实习项目研究/SkillWeaver/skillweaver/explore.py#L1-L14)
  2. **核心必读**：直接跳到 `_run_explore_iteration()`（[explore.py#L197-L315](file:///Users/zhaoyulong/Desktop/agent算法实习项目研究/SkillWeaver/skillweaver/explore.py#L197-L315)），顺着我标好的 **步骤 1 $\rightarrow$ 2 $\rightarrow$ 3 $\rightarrow$ 4** 往下看一遍，你就完全懂它的外层自进化循环了。
  3. 顺手看一眼 24 行的“裁判”文件：[check_success.py#L1-L32](file:///Users/zhaoyulong/Desktop/agent算法实习项目研究/SkillWeaver/skillweaver/knowledge_base/check_success.py#L1-L32)，以及测试判定函数 [explore.py#L158-L178](file:///Users/zhaoyulong/Desktop/agent算法实习项目研究/SkillWeaver/skillweaver/explore.py#L158-L178)——**这就是我们后面要重点改进的“伪成功污染”漏洞！**
* **可以跳过的部分**：第 337 行以后的 `explore()` 和 `cli()`（主要是多 worker 并发起容器和命令行参数解析，第一遍不用细看）。

---

### 第 2 关：钻进单任务执行循环 — `attempt_task.py`（预计 10 分钟）
**脑子里带着的问题**：*“领到一个具体任务后，Agent 是怎么一步一步操作浏览器的？”*

* **直接跳这里读**：
  1. 跳过前 100 行工具函数，**直接从 `attempt_task()` 开始读**：[attempt_task.py#L107-L265](file:///Users/zhaoyulong/Desktop/agent算法实习项目研究/SkillWeaver/skillweaver/attempt_task.py#L107-L265)。
  2. 顺着注释看清 3 个核心动作：
     * 拍初始网页快照 `browser.observe()`（L134）
     * 调 `create_skill_library_prompt()` 去技能库捞相关函数（L138，顺手点开 40 行的 [create_skill_library_prompt.py](file:///Users/zhaoyulong/Desktop/agent算法实习项目研究/SkillWeaver/skillweaver/create_skill_library_prompt.py#L1-L52) 扫一眼）
     * 进入 `for step in range(max_steps)` 循环：每步调 `codegen_generate()` 写代码 $\rightarrow$ 调 `codegen_do()` 执行代码 $\rightarrow$ 等网页加载完再拍新快照。
* **顿悟点**：你会发现，SkillWeaver **不是**那种“输出 `click(x, y)` 坐标”的传统 GUI Agent，而是**每一步让 LLM 写一小段 Python Playwright 函数 `async def act(page)` 并直接运行**（Code-as-Action 范式）。

---

### 第 3 关：看懂“代码生成与动态执行” — `agent.py`（预计 10 分钟）
**脑子里带着的问题**：*“LLM 生成的 `act(page)` 字符串，是怎么调用技能库里的函数并在真实浏览器里跑起来的？”*

* **直接跳这里读**：
  1. **直接跳过第 1～207 行**（全是把历史动作拼成 XML 字符串的格式函数，不用看）。
  2. 看 `_create_codegen_prompt()`（[agent.py#L208-L264](file:///Users/zhaoyulong/Desktop/agent算法实习项目研究/SkillWeaver/skillweaver/agent.py#L208-L264)）：看它每一步把什么喂给了 LLM（**注意看这里怎么破坏了 KV-Cache 和浪费 Token**）。
  3. 看 `codegen_generate()`（[agent.py#L266-L327](file:///Users/zhaoyulong/Desktop/agent算法实习项目研究/SkillWeaver/skillweaver/agent.py#L266-L327)）：理解它为什么外面套了一个 `for _ in range(5)`（生成后先静态查语法，错了把报错塞回去重写）。
  4. **本文件最大顿悟点** — 读 `codegen_do()`（[agent.py#L348-L445](file:///Users/zhaoyulong/Desktop/agent算法实习项目研究/SkillWeaver/skillweaver/agent.py#L348-L445)）：
     * 它把 `knowledge_base.code`（所有历史技能函数）和当前 `act(page)` **拼成一个临时 `.py` 文件写到硬盘**；
     * 再用 `importlib.__import__` 动态加载进来，执行 `await module.act(page)`！

---

### 第 4 关：看懂“技能库大脑” — `knowledge_base.py`（预计 15 分钟）
**脑子里带着的问题**：*“技能库长什么样？新技能怎么写进去？用的时候怎么搜出来？”*

* **直接跳这里读**（跳过前半段辅助函数和末尾的 `get_browser_use_controller`，只盯住 `KnowledgeBase` 类的 **3 个核心方法**）：
  1. **怎么蒸馏新技能** — `update()`（[knowledge_base.py#L278-L390](file:///Users/zhaoyulong/Desktop/agent算法实习项目研究/SkillWeaver/skillweaver/knowledge_base/knowledge_base.py#L278-L390)）：看它如何把成功轨迹丢给 LLM 写函数，并用 `check_code()` 循环纠错最多 10 次。
  2. **怎么合并进库** — `_apply()`（[knowledge_base.py#L195-L234](file:///Users/zhaoyulong/Desktop/agent算法实习项目研究/SkillWeaver/skillweaver/knowledge_base/knowledge_base.py#L195-L234)）：看它如何用 Python `ast` 解析把新函数**直接覆盖**进 `self.code`（**这里就是我们要加 OpenViking 风格“版本化 + 回放门控”的地方！**）。
  3. **怎么检索技能** — `retrieve()`（[knowledge_base.py#L462-L498](file:///Users/zhaoyulong/Desktop/agent算法实习项目研究/SkillWeaver/skillweaver/knowledge_base/knowledge_base.py#L462-L498)）：看它如何把**全量技能塞给 LLM 硬挑**（**这里就是我们要重构成 Hybrid RAG + Rerank 路由引擎的地方！**）。

---

### 第 5 关（进阶亮点）：看懂运行期单步救场 — `patches.py`（预计 15 分钟）
**脑子里带着的问题**：*“网页按钮一改版，Playwright 找不到元素报错了，它怎么做到不崩盘而是现场修好？”*

* **直接跳这里读**：
  1. 先看 `_make_wrapper()` 和 `_apply_exception_handlers()`（[patches.py#L74-L130](file:///Users/zhaoyulong/Desktop/agent算法实习项目研究/SkillWeaver/skillweaver/environment/patches.py#L74-L130)）：理解 Python 的 **Monkey-Patch**——它在启动时把 Playwright 的 `Locator.click / fill / type` 全包了一层 `try/except` 外壳。
  2. 再顺着我标的 `1 -> 2 -> 3` 读 `handle_locator_error()`（[patches.py#L213-L570](file:///Users/zhaoyulong/Desktop/agent算法实习项目研究/SkillWeaver/skillweaver/environment/patches.py#L213-L570)）：
     * **步骤 1（L216–L305）**：只拦截超时/strict mode 错误，并反查出是哪个 Skill 函数的哪一行崩了（顺便看 L300 它怎么把出错函数直接禁用的）；
     * **步骤 2（L344–L420）**：把当前页面 A11y Tree 编成多选题 `[A][B][C]...` 问 LLM 应该点哪个、新 Locator 怎么写；
     * **步骤 3（L529–L570）**：现场 `eval()` 验证新 Locator 确实唯一匹配那个 DOM 节点，然后直接替原代码执行点击！

---

## 读完之后怎么检验自己真的懂了？

合上代码，如果能用自己的话回答下面 3 个问题，你就已经完全通关源码，可以立刻动手跑 Baseline 并开始魔改了：
1. `explore.py`、`attempt_task.py`、`agent.py` 这三层循环各自负责什么？
2. `SkillWeaver` 是怎么在运行 `act(page)` 时“顺手”调用到技能库里的函数的？（提示：`agent.py` 的临时 `.py` 拼接）
3. 为什么说原版的 `retrieve()`、`check_success_simple()` 和 `_apply()` 在真实企业内部 Web 系统中一定会翻车？
