import asyncio
import json
import os
import time
from typing import Any, TypeVar

import aioconsole
import anthropic
import dotenv
import openai
import PIL.Image
from openai.types.chat import (
    ChatCompletion,
    ChatCompletionContentPartImageParam,
    ChatCompletionMessageParam,
    ChatCompletionToolParam,
)

from skillweaver.util.image_to_base64 import image_to_base64, image_to_data_url
from skillweaver.util.perfmon import monitor

dotenv.load_dotenv(override=True)

Function = dict
NoArgs = object()

ResponseFormatT = TypeVar("ResponseFormatT")
HF_QWEN_MODEL = "Qwen/Qwen2.5-Coder-7B-Instruct"


def is_huggingface_qwen(model_name: str) -> bool:
    return model_name.lower() == HF_QWEN_MODEL.lower()


def _parse_json_lenient(raw_text: str) -> Any:
    """兼容智谱/DeepSeek 等模型在 json_object 模式下偶发附带 Markdown 围栏或尾随文本的场景。"""
    text = (raw_text or "").strip()
    if text.startswith("```"):
        lines = text.splitlines()
        if lines and lines[0].lstrip().startswith("```"):
            lines = lines[1:]
        if lines and lines[-1].strip() == "```":
            lines = lines[:-1]
        text = "\n".join(lines).strip()
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        # 若首段是合法 JSON 对象但后面多了 Extra data，用 raw_decode 安全提取首个完整 JSON 对象
        start = text.find("{")
        if start == -1:
            start = text.find("[")
        if start != -1:
            obj, _ = json.JSONDecoder().raw_decode(text[start:])
            return obj
        raise


def _prepare_messages(
    messages: list[ChatCompletionMessageParam],
    json_schema: dict | None = None,
    strip_images: bool = False,
    use_json_object_fallback: bool = False,
) -> list[ChatCompletionMessageParam]:
    """Optionally strip image_url parts (only if TEXT_ONLY_MODE=1) and inject JSON schema hint when using json_object fallback."""
    prepared: list[ChatCompletionMessageParam] = []
    for msg in messages:
        content = msg.get("content")
        new_msg = dict(msg)
        if strip_images and isinstance(content, list):
            text_parts = [
                part.get("text", "")
                for part in content
                if isinstance(part, dict) and part.get("type") == "text"
            ]
            new_msg["content"] = "\n".join(text_parts)
        elif isinstance(content, list):
            new_msg["content"] = [dict(part) if isinstance(part, dict) else part for part in content]
        prepared.append(new_msg)  # type: ignore

    if use_json_object_fallback and json_schema is not None:
        schema_str = json.dumps(json_schema, ensure_ascii=False)
        schema_hint = (
            "\n\n[IMPORTANT] You MUST respond with a valid JSON object matching this JSON Schema:\n"
            + schema_str
        )
        # 优先注入 system 消息（index 0），保持多轮历史前缀逐字节不变以最大化 Prefix KV-Cache 命中
        if prepared and prepared[0].get("role") == "system" and isinstance(prepared[0].get("content"), str):
            prepared[0]["content"] = prepared[0]["content"] + schema_hint  # type: ignore
        elif prepared:
            last_content = prepared[-1].get("content")
            if isinstance(last_content, str):
                prepared[-1]["content"] = last_content + schema_hint  # type: ignore
            elif isinstance(last_content, list):
                last_content.append({"type": "text", "text": schema_hint})
        else:
            prepared.append({"role": "user", "content": schema_hint})  # type: ignore

    return prepared


def _should_send_hf_response_format(base_url: str | None, served_model: str | None) -> bool:
    """为本地 llama.cpp / vLLM 等 OpenAI 兼容后端自动开启 response_format（GBNF/结构化解码），
    同时对托管 TGI 端点保持兼容（默认跳过或由 HUGGINGFACE_RESPONSE_FORMAT 显式控制）。
    """
    override = (os.getenv("HUGGINGFACE_RESPONSE_FORMAT") or "").strip().lower()
    if override in ("0", "false", "off", "none", "disabled"):
        return False
    if override in ("1", "true", "on", "json_schema", "json_object", "enabled"):
        return True
    served_l = (served_model or "").strip().lower()
    url_l = (base_url or "").strip().lower()
    if served_l == "tgi" or "endpoints.huggingface.cloud" in url_l:
        return False
    is_local_or_lan = any(
        host in url_l
        for host in ("127.0.0.1", "localhost", "0.0.0.0", "://10.", "://172.", "://192.168.")
    )
    has_gguf_quant = bool((os.getenv("HUGGINGFACE_QUANTIZATION") or "").strip())
    return is_local_or_lan or has_gguf_quant


def get_openai_connection_config(model_name: str) -> tuple[str | None, str | None]:
    if model_name.lower() == "qwen/qwen3.5-9b":
        return (
            os.getenv("SILICONFLOW_BASE_URL") or "https://api.siliconflow.cn/v1",
            os.getenv("SILICONFLOW_API_KEY") or None,
        )
    if is_huggingface_qwen(model_name):
        # Keep this endpoint independent from other providers' credentials.
        return (
            os.getenv("HUGGINGFACE_BASE_URL") or os.getenv("HF_BASE_URL") or None,
            os.getenv("HF_TOKEN") or os.getenv("HUGGINGFACE_API_KEY") or None,
        )
    model_l = model_name.lower()
    if "deepseek" in model_l:
        prefixes = ("DEEPSEEKER", "DEEPSEEK")
    elif "zhipu" in model_l or model_l.startswith("glm-"):
        prefixes = ("ZHIPU",)
    else:
        prefixes = ()

    def get_setting(suffix: str) -> str | None:
        for prefix in prefixes:
            value = os.getenv(f"{prefix}_{suffix}")
            if value:
                return value
        return os.getenv(f"OPENAI_{suffix}") or None

    return get_setting("BASE_URL"), get_setting("API_KEY")


async def completion_openai(
    client: openai.AsyncAzureOpenAI | openai.AsyncOpenAI,
    model: str,
    messages: list[ChatCompletionMessageParam],
    json_mode=False,
    json_schema=None,
    tools: list[Function] = [],
    args: dict = NoArgs,  # type: ignore
    key="general",
) -> Any:
    if args is NoArgs:
        args = {}
    else:
        args = {**args}

    base_url, _ = get_openai_connection_config(model)
    base_url_l = (base_url or "").lower()
    model_l = model.lower()
    is_hf_qwen = is_huggingface_qwen(model)
    is_siliconflow_qwen = model_l == "qwen/qwen3.5-9b"
    is_zhipu = "bigmodel.cn" in base_url_l or "zhipu" in base_url_l or model_l.startswith("glm-")
    is_deepseek = "deepseek" in base_url_l or model_l.startswith("deepseek")
    # 智谱纯文本模型（如 glm-4.5-air / glm-4.5-flash / glm-4-plus）不接收 image_url，自动剥离截图避免 400 报错；
    # 视觉模型（如 glm-4.5v / glm-4v-flash / glm-4.6v）保留完整截图多模态输入
    zhipu_is_text_only = is_zhipu and ("v" not in model_l)
    strip_images = os.getenv("TEXT_ONLY_MODE", "0") == "1" or zhipu_is_text_only or is_hf_qwen or is_siliconflow_qwen
    use_json_object_fallback = is_zhipu
    if is_siliconflow_qwen:
        extra_body = dict(args.get("extra_body") or {})
        extra_body.setdefault("enable_thinking", False)
        args["extra_body"] = extra_body
    # glm-5.3 / glm-5.4 为始终思考模型，传 thinking.type=disabled 会报 400，因此排除
    zhipu_always_thinking = is_zhipu and any(tag in model_l for tag in ("glm-5.3", "glm-5.4"))
    if (
        is_zhipu
        and not zhipu_always_thinking
        and any(tag in model_l for tag in ("glm-4.5", "glm-4.6", "glm-4.7", "glm-5", "glm-z1"))
    ):
        if os.getenv("ZHIPU_THINKING_MODE", "disabled").lower() != "enabled":
            extra_body = dict(args.get("extra_body") or {})
            extra_body.setdefault("thinking", {"type": "disabled"})
            args["extra_body"] = extra_body

    if strip_images or use_json_object_fallback:
        messages = _prepare_messages(
            messages,
            json_schema=json_schema if json_schema is not None else ({} if json_mode and is_hf_qwen else None),
            strip_images=strip_images,
            use_json_object_fallback=use_json_object_fallback or is_hf_qwen,
        )

    hf_served_model = os.getenv("HUGGINGFACE_SERVED_MODEL") or ""
    send_hf_response_format = _should_send_hf_response_format(base_url, hf_served_model) if is_hf_qwen else True
    hf_response_format_disabled_by_error = False
    siliconflow_json_object_fallback_by_error = False

    tries = 5
    backoff = 4
    for i in range(tries):
        try:
            start_time = time.time()

            if json_schema and is_deepseek:
                response_format = {
                    "type": "json_schema",
                    "json_schema": json_schema,
                }
            elif json_mode or (
                json_schema
                and (use_json_object_fallback or siliconflow_json_object_fallback_by_error)
            ):
                response_format = {"type": "json_object"}
            elif json_schema:
                response_format = {
                    "type": "json_schema",
                    "json_schema": json_schema,
                }
            else:
                response_format = {"type": "text"}

            include_response_format = (not is_hf_qwen) or (
                send_hf_response_format
                and not hf_response_format_disabled_by_error
                and response_format.get("type") != "text"
            )

            # 生成请求体
            response: ChatCompletion = await client.chat.completions.create(
                model=(hf_served_model or model) if is_hf_qwen else model,
                messages=messages,  # type: ignore
                **({"response_format": response_format} if include_response_format else {}),
                **(
                    {
                        "tools": tools,
                        "tool_choice": "required",
                        "parallel_tool_calls": False,
                    }
                    if len(tools) > 0
                    else {}
                ),
                **args,
            )

            end_time = time.time()
            monitor.log_timing_event("lm/" + key, start_time, end_time)
            assert response.usage
            msg = response.choices[0].message
            cmpl_tokens = response.usage.completion_tokens  # type: ignore
            prompt_tokens = response.usage.prompt_tokens  # type: ignore
            # 兼容 OpenAI prompt_tokens_details.cached_tokens 与 DeepSeek prompt_cache_hit_tokens
            cached_tokens = 0
            details = getattr(response.usage, "prompt_tokens_details", None)
            if details is not None and getattr(details, "cached_tokens", None) is not None:
                cached_tokens = int(details.cached_tokens)
            elif getattr(response.usage, "prompt_cache_hit_tokens", None) is not None:
                cached_tokens = int(getattr(response.usage, "prompt_cache_hit_tokens"))

            monitor.log_token_usage(
                key,
                "openai:" + model,
                prompt_tokens,
                cmpl_tokens,
                cached_tokens=cached_tokens,
            )

            if len(tools) > 0:
                # Allow retries in case of errors.
                fn_names = [t["name"] for t in tools]
                # Assert that a tool call was made.
                assert (
                    msg.tool_calls is not None and len(msg.tool_calls) > 0
                ), "Tool list provided, but no tool call was made."

                assert (
                    msg.tool_calls[0].function.name in fn_names
                ), f"Unexpected tool name: {msg.tool_calls[0].function.name}"

                try:
                    arguments = json.loads(msg.tool_calls[0].function.arguments)
                except json.JSONDecodeError:
                    print("JSONDecodeError. Function call arguments:")
                    print(msg.tool_calls[0].function.arguments)

                    raise

                return {
                    "name": msg.tool_calls[0].function.name,
                    "arguments": arguments,
                }

            if msg.content is None:
                await aioconsole.aprint("msg.content was None. msg:", msg)

            assert msg.content is not None

            if json_mode or json_schema is not None:
                parsed = _parse_json_lenient(msg.content)
                # 校验 json_schema 中声明的 required 字段，若模型偶发漏键则触发内置重试，杜绝下游 KeyError
                if isinstance(json_schema, dict):
                    req_keys = (json_schema.get("schema") or {}).get("required") or []
                    if req_keys and (not isinstance(parsed, dict) or any(k not in parsed for k in req_keys)):
                        missing = [k for k in req_keys if not isinstance(parsed, dict) or k not in parsed]
                        raise ValueError(f"Model JSON response missing required schema keys: {missing}")
                return parsed
            else:
                return msg.content
        except Exception as e:
            if (
                is_siliconflow_qwen
                and json_schema is not None
                and not siliconflow_json_object_fallback_by_error
                and isinstance(e, openai.APIStatusError)
                and e.status_code == 400
                and any(tok in str(e).lower() for tok in ("response_format", "json_schema"))
            ):
                siliconflow_json_object_fallback_by_error = True
                messages = _prepare_messages(
                    messages,
                    json_schema=json_schema,
                    strip_images=False,
                    use_json_object_fallback=True,
                )
                continue
            if (
                is_hf_qwen
                and send_hf_response_format
                and not hf_response_format_disabled_by_error
                and isinstance(e, openai.APIStatusError)
                and e.status_code == 400
                and any(tok in str(e).lower() for tok in ("response_format", "json_schema", "grammar"))
            ):
                hf_response_format_disabled_by_error = True
                continue
            if is_siliconflow_qwen and isinstance(e, openai.APIStatusError) and e.status_code in (401, 402, 403, 404):
                # Authentication, balance and model-access errors need user action.
                raise
            if "JSON" in str(type(e)).upper():
                await aioconsole.aprint("JSON error:")
                await aioconsole.aprint("Content:", msg.content)
                await aioconsole.aprint(e)

            if i < tries - 1:
                await aioconsole.aprint(f"Error: {e}. Retrying...")
                await asyncio.sleep(backoff)
                backoff = min(30, backoff * 2)
            else:
                await aioconsole.aprint("Reached maximum number of tries. Raising.")
                raise


def create_tool_description(tool: ChatCompletionToolParam):
    name = tool["function"]["name"]
    args_str = ", ".join(
        tool["function"]["parameters"].keys()
        if "parameters" in tool["function"]
        else []
    )

    string = f"Function: {name}({args_str})\n\n"

    if "description" in tool["function"]:
        string += "Description:\n" + tool["function"]["description"] + "\n\n"

    if "parameters" in tool["function"]:
        params: dict = tool["function"]["parameters"]["properties"]  # type: ignore

        string += "Parameters:\n"
        for parameter_name, parameter in params.items():
            string += f"- {parameter_name}"

            if "description" in parameter:
                string += ": " + parameter["description"]

            string += "\n"

        string += "\n\n"

    return string


def _get_openai_client(model_name: str):
    """
    Get from environment variables.
    """
    timeout_s = float(os.getenv("LM_TIMEOUT_SECONDS", "90.0"))

    if is_huggingface_qwen(model_name):
        base_url, api_key = get_openai_connection_config(model_name)
        if not base_url or not api_key:
            raise ValueError(
                "Qwen2.5-Coder-7B-Instruct requires HUGGINGFACE_BASE_URL "
                "(an OpenAI-compatible endpoint ending in /v1) and HF_TOKEN. "
                "This model needs a dedicated or self-hosted endpoint; "
                "a Hugging Face token alone does not deploy it."
            )
        return openai.AsyncOpenAI(
            api_key=api_key,
            base_url=base_url,
            timeout=timeout_s,
            max_retries=1,
        )

    if model_name.lower() == "qwen/qwen3.5-9b":
        base_url, api_key = get_openai_connection_config(model_name)
        if not api_key:
            raise ValueError("Qwen/Qwen3.5-9B requires SILICONFLOW_API_KEY.")
        return openai.AsyncOpenAI(api_key=api_key, base_url=base_url, timeout=timeout_s, max_retries=1)

    if os.getenv("AZURE_OPENAI", "0") == "1":
        endpoint = os.getenv(f"AZURE_OPENAI_{model_name.replace('-', '_')}_ENDPOINT")
        api_key = os.getenv(f"AZURE_OPENAI_{model_name.replace('-', '_')}_API_KEY")

        assert (
            endpoint is not None and api_key is not None
        ), f"AZURE_OPENAI_*_ENDPOINT and AZURE_OPENAI_*_API_KEY are not set for the model '{model_name}'"

        # Get the API version from the endpoint.
        # Assumes that the endpoint is given in "...?api-version=..." format.
        api_version = endpoint.split("=")[-1]

        return openai.AsyncAzureOpenAI(
            azure_endpoint=endpoint,
            api_key=api_key,
            api_version=api_version,
            timeout=timeout_s,
            max_retries=1,
        )
    else:
        # Provider-specific variables take precedence; OPENAI_* remains the generic fallback.
        # 显式限制单次请求超时与 SDK 内置重试，避免上游 API 卡顿时白等默认 600s 导致进程假死
        base_url, api_key = get_openai_connection_config(model_name)
        return openai.AsyncOpenAI(
            api_key=api_key,
            base_url=base_url,
            timeout=timeout_s,
            max_retries=1,
        )


class LM:
    def __init__(
        self,
        model: str,
        max_concurrency=10,
        default_kwargs=None,
    ):
        self.model = model
        self.max_concurrency = max_concurrency
        self.semaphore = asyncio.Semaphore(max_concurrency)
        self.client = _get_openai_client(model)
        self.default_kwargs = default_kwargs or {}

    def is_openai(self) -> bool:
        return isinstance(self.client, (openai.AsyncAzureOpenAI, openai.AsyncOpenAI))

    def is_anthropic(self) -> bool:
        return isinstance(self.client, anthropic.AsyncAnthropic)

    def image_url_content_piece(
        self, image: PIL.Image.Image
    ) -> ChatCompletionContentPartImageParam:
        if self.is_openai():
            return {
                "type": "image_url",
                "image_url": {"url": image_to_data_url(image), "detail": "high"},
            }
        elif self.is_anthropic():
            return {
                "type": "image",  # type: ignore
                "source": {
                    "type": "base64",
                    "media_type": "image/png",
                    "data": image_to_base64(image),
                },
            }
        else:
            raise ValueError("Unknown client type.")

    async def __call__(
        self,
        messages: list[ChatCompletionMessageParam],
        json_mode=False,
        json_schema=None,
        tools: list[Function] = [],
        key="general",
        **kwargs,
    ) -> Any:
        async with self.semaphore:
            if self.is_openai():
                client_oai: openai.AsyncOpenAI | openai.AsyncAzureOpenAI = self.client  # type: ignore
                return await completion_openai(
                    client_oai,
                    self.model,
                    messages,
                    json_mode,
                    json_schema,
                    tools,
                    args={**self.default_kwargs, **kwargs},
                    key=key,
                )

    async def json(
        self,
        messages: list[ChatCompletionMessageParam],
        response_model: type[ResponseFormatT],
        **kwargs,
    ) -> ResponseFormatT:
        result = await self.client.beta.chat.completions.parse(
            messages=messages,
            model=self.model,
            response_format=response_model,
        )
        parsed = result.choices[0].message.parsed
        assert parsed is not None
        return parsed
