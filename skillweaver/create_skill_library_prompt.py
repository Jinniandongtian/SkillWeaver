"""
【文件导读 - 技能检索入口路由器】
在执行每个任务之前，attempt_task.py 会调用这里的 create_skill_library_prompt()，
决定把技能库里的哪些 Python 函数展示给 Agent。

【痛点提示】
可以看到当进入 prod（生产评测）或开启 retrieval 时，它调用的是 knowledge_base.retrieve()，
而 retrieve() 底层是把“全部技能列表”塞给 LLM 硬挑，而非高效的 Hybrid RAG（BM25+向量+Rerank）。
"""
import json
from skillweaver.knowledge_base.knowledge_base import Function, KnowledgeBase
from skillweaver.lm import LM


def get_task_string(task: dict):
    """把任务字典转成一句自然语言描述，供检索/提示词使用。

    - test：描述为"测试某函数 + 参数"，并提示若不在可调用该函数的页面需先导航过去；
    - explore / prod：直接使用任务自带的 task 文本。
    """
    match task["type"]:
        case "test":
            return f"Test {task['function_name']} with {json.dumps(task['function_args'])}. If you are not at a screen where you can call the function, get there first."
        case "explore":
            return task["task"]
        case "prod":
            return task["task"]

    raise ValueError(f"Unknown task type: {task['type']}")


async def create_skill_library_prompt(
    task: dict,
    knowledge_base: KnowledgeBase,
    lm: LM,
    as_reference_only: bool,
    enable_retrieval_module_for_exploration: bool,
    retrieval_mode: str = "llm",
    retrieval_top_k: int = 3,
    layer_routing: str | None = None,
) -> tuple[list[Function], str, str]:
    """决定本次任务要把技能库里的哪些函数展示给 Agent（技能检索路由器）。

    ============================ 大白话版 ============================
    一句话：Agent 开工前，先决定给它看技能库里的哪几份"操作说明书"。

    打个比方：Agent 是刚入职的客服，技能库是公司的操作手册柜。
    每次接到工单，主管（本函数）要先决定发哪几本手册：
      - 全发？太厚，看不完还容易看串；
      - 发错？照着错的手册操作，越干越乱。
    所以主管按"这次是什么活"来挑，分三种发法：

      情况一 · 查资料式（检索分支）
        "这次是测试/探索且开了检索，或者是正式生产任务。"
        主管不自己翻，而是把整柜手册的目录丢给助手（LLM）：
        "这次要干 XX 活，你看看哪几本用得上？" 助手挑几本，只发这几本。
        ⚠️ 助手是看目录硬挑，不是搜索引擎精确匹配。手册一多（几十上百本），
           就容易挑漏或挑错 —— 这就是代码注释里说的"原版痛点"。

      情况二 · 考试式（测试分支）
        "这次是要考某个函数能不能用。"
        只发已经考过、确认好用的手册，但有个例外：正在考的那本必须发。
        为什么？那本还没通过考试，按"只发考过的"规则会被过滤掉，
        Agent 手里没这本，压根没法考它 —— 很容易踩的坑。

      情况三 · 自由发挥式（探索分支）
        "这次是让 Agent 自由探索网站，没开检索。"
        干脆把柜子全打开，所有手册都摆出来，看看有什么现成能力能复用。

    什么时候调用：attempt_task 任务刚开始时调一次，挑出来的结果在整个任务的
    多步操作中一直复用，不会每步重新挑。

    一句话总结：它就是 Agent 的"资料管理员"—— 开工前按任务类型，从技能库里
    挑出最该看的几份说明书，既不让 Agent 被信息淹没，也不让它手里没工具。
    ==================================================================

    按任务类型走三条分支：

      1. 检索分支（retrieve）：test/explore 且开启检索模块，或 prod 任务。
         交给 knowledge_base.retrieve() 让 LLM 从全部技能中挑出相关函数。
      2. 测试分支（verified）：test 任务且未开启检索。
         只展示"已验证"的函数，并强制把待测函数本身加入可见列表，
         否则 Agent 无法调用它。
      3. 探索分支（all_for_explore）：explore 任务且未开启检索。
         展示全部函数，让 Agent 在自由探索时能看到所有可用能力。

    Args:
        task: 任务字典，需含 type（test/explore/prod）及对应字段。
        knowledge_base: 技能库。
        lm: 用于检索时挑选相关函数的模型。
        as_reference_only: True 时以源码（code）形式展示，False 时用更易读的 pretty 格式。
        enable_retrieval_module_for_exploration: 是否对 test/explore 启用 LLM 检索。

    Returns:
        (可见函数列表, 拼接后的函数文本, 选择理由/来源标签)
        第三个元素在检索分支是 LLM 的推理过程，其余分支是固定标签
        "verified" / "all_for_explore"。
    """
    task_string = get_task_string(task)

    if (
        task["type"] in ["test", "explore"] and enable_retrieval_module_for_exploration
    ) or task["type"] == "prod":
        if retrieval_mode != "llm":
            fns, fns_string, reason = knowledge_base.retrieve_hybrid(
                task_string,
                top_k=retrieval_top_k,
                mode=retrieval_mode,  # type: ignore[arg-type]
                apply_gate=(task["type"] != "test"),
                layer_routing=layer_routing
                or ("two_tier" if task["type"] == "prod" else "flat"),
            )
            # test 模式下必须确保待测目标函数本身可见，避免被门控或 Top-K 过滤导致无法测试
            if task["type"] == "test":
                target_name = task["function_name"]
                if not any(f["name"] == target_name for f in fns):
                    from skillweaver.knowledge_base.knowledge_base import (
                        format_function_as_pretty_string,
                    )

                    target_fn = next(
                        (
                            f
                            for f in knowledge_base.get_functions(force_return_all=True)
                            if f["name"] == target_name
                        ),
                        None,
                    )
                    if target_fn is not None:
                        fns = [target_fn, *fns]
                        fns_string = (
                            format_function_as_pretty_string(target_fn) + fns_string
                        )
            return fns, fns_string, reason
        return await knowledge_base.retrieve(task_string, lm)

    if task["type"] == "test":
        # 只给已验证函数，但必须包含待测函数本身，否则无法调用
        fns, fns_string = knowledge_base.get_functions_string(
            "code" if as_reference_only else "pretty",
            only_verified=True,
            extra_functions=[task["function_name"]],
        )
        return fns, fns_string, "verified"
    else:
        # 探索阶段展示全部函数，便于发现可复用的已有能力
        fns, fns_string = knowledge_base.get_functions_string(
            "code" if as_reference_only else "pretty"
        )
        return fns, fns_string, "all_for_explore"
