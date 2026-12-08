"""
【文件导读 - 极简 LLM 裁判】
只有 24 行代码。原版 SkillWeaver 用来判断一次网页探索有没有成功的唯一裁判：
直接把“文字轨迹 + 最后一张网页截图”塞给多模态 LLM，让它返回布尔值 success。

【痛点提示】这就是为什么原版会出现“伪成功技能污染”：
没有后端数据库/页面 DOM 终态断言，LLM 经常被表面 UI 骗过去（比如点了保存但实际校验失败）。
"""
import PIL.Image

from skillweaver.util import J
from skillweaver.lm import LM


async def check_success_simple(
    lm: LM, task: str, trajectory_stringified: str, final_screenshot: PIL.Image.Image
):
    """用多模态 LLM 判断一次网页操作是否成功（SkillWeaver 原版的唯一裁判）。

    输入三样东西，让模型自行推理后给出结论：
      1. task：自然语言描述的任务目标（探索任务描述，或 "Test the function X with args ..."）；
      2. trajectory_stringified：完整的动作轨迹（每步的思考、代码、执行结果）；
      3. final_screenshot：尝试结束时的最后一帧页面截图。

    返回结构由 json_schema 约束为：
      {"step_by_step_reasoning": str, "success": bool}

    局限：纯主观判断，没有 DOM/数据库终态断言，UI 上的"假成功"
    （如点了保存但表单校验失败）容易被误判为成功。

    Args:
        lm: 多模态裁判模型。
        task: 任务描述文本。
        trajectory_stringified: 序列化后的动作轨迹。
        final_screenshot: 结束时的页面截图。

    Returns:
        含 step_by_step_reasoning 与 success 两个字段的字典。
    """
    return await lm(
        [
            {
                "role": "user",
                "content": [
                    {
                        "type": "text",
                        "text": f"Please observe the following action log of someone using a computer. They were trying to do the following task: {task}. Given this log and the screenshot of their screen at the end of their attempt, please conclude whether they were successful.\n\nTrajectory:\n{trajectory_stringified}",
                    },
                    lm.image_url_content_piece(final_screenshot),
                ],
            }
        ],
        json_schema=J.struct(step_by_step_reasoning=J.string(), success=J.boolean()),
    )
