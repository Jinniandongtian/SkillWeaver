<h1 align="center">SkillWeaver <br> Web Agents can Self-Improve by Discovering and Honing Skills</h1>

<p align="center">
<a href="https://www.python.org/downloads/release/python-3109/"><img src="https://img.shields.io/badge/python-3.10-blue.svg" alt="Python 3.10"></a>
<a href="https://playwright.dev/python/docs/intro"><img src="https://img.shields.io/badge/Playwright-1.44-green.svg" alt="Playwright"></a>
<a href="https://github.com/OSU-NLP-Group/SkillWeaver"><img src="https://img.shields.io/github/stars/OSU-NLP-Group/SkillWeaver?style=social" alt="GitHub Stars"></a>
<a href="https://github.com/OSU-NLP-Group/SkillWeaver/issues"><img src="https://img.shields.io/github/issues-raw/OSU-NLP-Group/SkillWeaver" alt="Open Issues"></a>
<a href="https://twitter.com/osunlp"><img src="https://img.shields.io/twitter/follow/OSU_NLP_Group" alt="Twitter Follow"></a>
</p>

SkillWeaver is a skill-centric framework enabling agents to self-improve by autonomously synthesizing reusable skills as APIs. Given a new website, the agent autonomously discovers skills, executes them for practice, and distills practice experiences into robust APIs. Iterative exploration continually expands a library of lightweight, plug-and-play APIs, significantly enhancing the agent's capabilities. 

![Demo Video GIF](https://raw.githubusercontent.com/OSU-NLP-Group/SkillWeaver/gh-pages/assets/final_drug_baseline_no_terminal.gif)


## Installation

It is recommended to first create a virtual environment:

```bash
conda create -n skillweaver python=3.10
conda activate skillweaver
pip install -r requirements.txt
playwright install
```

## Configuration

```bash
# OpenAI-compatible provider (selected from DEFAULT_LM_NAME)
export DEFAULT_LM_NAME=deepseek-chat

# DeepSeek; DEEPSEEK_API_KEY / DEEPSEEK_BASE_URL are accepted aliases
export DEEPSEEKER_API_KEY=<your_deepseek_api_key>
export DEEPSEEKER_BASE_URL=<your_deepseek_base_url>

# Zhipu / GLM models (for example, glm-4.5-air)
export ZHIPU_API_KEY=<your_zhipu_api_key>
export ZHIPU_BASE_URL=<your_zhipu_base_url>

# SiliconFlow Qwen3.5-9B (also appears in the Dashboard model selectors)
export SILICONFLOW_API_KEY=<your_siliconflow_api_key>
export SILICONFLOW_BASE_URL=https://api.siliconflow.cn/v1
# Model ID: Qwen/Qwen3.5-9B. Text-only input; thinking is disabled by default.

# Hugging Face hosted Qwen3.5-9B: no GPU or dedicated endpoint required
export HF_TOKEN=<token_with_inference_providers_permission>
export DEFAULT_LM_NAME=Qwen/Qwen3.5-9B:deepinfra
# Uses https://router.huggingface.co/v1; optional override: HF_INFERENCE_BASE_URL
# Provider suffix is required: the bare Qwen/Qwen3.5-9B ID still selects SiliconFlow.
# HF_INFERENCE_BASE_URL is separate from the local/dedicated endpoint below.

# Qwen2.5-Coder-7B-Instruct: dedicated HF or self-hosted OpenAI-compatible endpoint
export HF_TOKEN=<your_huggingface_token>
export HUGGINGFACE_BASE_URL=https://<your-endpoint>.endpoints.huggingface.cloud/v1
# Optional: TGI may use "tgi"; vLLM normally uses the Hugging Face repository ID
# export HUGGINGFACE_SERVED_MODEL=tgi

# Generic OpenAI credentials remain the fallback for other models and older setups
export OPENAI_API_KEY=<your_openai_api_key>
export OPENAI_BASE_URL=<optional_openai_compatible_base_url>

# If you'd love to use Azure-hosted OpenAI models instead
export AZURE_OPENAI=1
export AZURE_OPENAI_gpt-4o_ENDPOINT=<endpoint>
export AZURE_OPENAI_gpt-4o_API_KEY=<endpoint API key>
```

For `Qwen/Qwen2.5-Coder-7B-Instruct`, configure `HF_TOKEN` and
`HUGGINGFACE_BASE_URL` in `.env`; the model then appears in both Dashboard model
selectors. You can also pass `--lm-name Qwen/Qwen2.5-Coder-7B-Instruct` to
`eval_webshop.py`. This model currently has no public Inference Provider on its
[Hugging Face model page](https://huggingface.co/Qwen/Qwen2.5-Coder-7B-Instruct)
(checked 2026-12-07), so a token alone is insufficient: supply a dedicated HF
Inference Endpoint or your own server. Include `/v1` in the endpoint URL, as in
the [HF Messages API documentation](https://huggingface.co/docs/text-generation-inference/messages_api).
For an unauthenticated local server, set `HF_TOKEN=local`.
The adapter automatically removes screenshots for this text-only model and
requests JSON through schema prompts with parsing and required-field checks;
it does not assume the endpoint supports constrained JSON decoding.

The lab Windows deployment uses the official
`Qwen/Qwen2.5-Coder-7B-Instruct-GGUF` **Q4_K_M** weights with llama.cpp CUDA.
The managed runtime is pinned to **b6500** in `bin-tools-b6500`, using `--jinja`
and the official Qwen template in `scripts/qwen25_coder_tools.jinja`.
The previous b13041 runtime remains in `bin` for rollback. On this deployment,
b13041's automatic parser allowed an unrestricted content prefix even with
`tool_choice="required"`; the same synthetic checks pass with b6500's
`Hermes 2 Pro` handler. The model weights are unchanged.
Its files and logs live in `%USERPROFILE%\SkillWeaver-Qwen7B`; it binds only to
`127.0.0.1:18087`. This is a quantized deployment, so record Q4_K_M when reporting
evaluation results. From the project directory on this Mac:

```bash
# Authenticate in your own terminal when the shared SSH connection has expired.
ssh -M -S /tmp/skillweaver-lab-ssh -o ServerAliveInterval=15 -o ServerAliveCountMax=3 -o ControlPersist=2h -fN 28762@121.250.212.1
.venv/bin/python scripts/lab_qwen7b.py start
.venv/bin/python scripts/lab_qwen7b.py status
.venv/bin/python scripts/lab_qwen7b.py tunnel
.venv/bin/python scripts/check_lab_qwen_tools.py
# Stop only this deployment when it is no longer needed:
# .venv/bin/python scripts/lab_qwen7b.py stop
```

With the tunnel active, use `HUGGINGFACE_BASE_URL=http://127.0.0.1:18087/v1`,
`HF_TOKEN=local`, and `HUGGINGFACE_QUANTIZATION=Q4_K_M` in `.env`. The last setting
labels the quantized deployment in the model selector. The server needs to be started again after a
remote reboot; the SSH tunnel needs to be re-established after disconnecting.
The management commands use the installed PowerShell script without uploading
it again. Use `--sync-script` when updating the script or its bundled template; synchronization
uses short commands without stdin for compatibility with Windows OpenSSH.
Server restarts archive the previous logs. `deployment.json` records the runtime,
template checksum and generation limit. The b6500 CUDA 12.4 release archive was
verified against its GitHub SHA-256:
`332db710437eda65f4b98e487126be314e9ecbe7ec1ec8394feb6f5af34a16bb`.
The standalone check verifies native calls, tool-result history and nested batch
arguments without executing any browser actions; it requires a ready server.

The loopback Qwen endpoint limits each response to 1,024 output tokens by default
(`LAB_QWEN_MAX_OUTPUT_TOKENS` overrides this; explicit per-call token limits win).
Its default request timeout is 180 seconds (`LM_TIMEOUT_SECONDS` overrides it).
Transport failures and missing/truncated required native tool calls fail immediately
instead of replaying the same long generation through SDK and application retries.
A successful `/health` or ordinary chat request does not establish Function Calling
support: verify a synthetic `tools` request returns `message.tool_calls` before an
evaluation. XML or JSON embedded in `message.content` is not an executable tool call.
If tools are not parsed, correct the llama.cpp chat template/parser before rerunning;
raising the timeout alone does not fix this condition. Restart evaluation into a new
output directory to retain the failed run's audit trail, and pass `--kb-prefix` when
testing a skill library rather than the no-library baseline.

## Running A Demo

To attempt a task, you can use the following command:

```bash
python -m skillweaver.attempt_task <start-url> <task> [...options]
```

Arguments:

- `start-url`: The URL to start the task from. You can use `__REDDIT__`, `__MAP__`, `__SHOPPING__`, `__SHOPPING_ADMIN__`, and `__GITLAB__` as the prefix if you would like to load the address from environment variables and perform the login step (required for most WebArena tasks).
- `task`: The task to attempt. This should be a string that describes the task to be attempted.
- `--agent-lm-name [lm_name]`: The name of the LLM to use for the agent. Default: `gpt-4o`.
- `--max-steps`: The agent's time limit to complete the task, as measured in generated actions. Default: 10.
- `--knowledge-base-path-prefix`: The path to the synthesized APIs (without `_code.py`). For example, `logs/explore-reddit-gpt4o/iter_79/kb_post`.
- `--headless`: Whether to attempt the task in headless mode.

For example, to try a task on the `reddit` website, you could use the following command:

```bash
python -m skillweaver.attempt_task __REDDIT__ "Post to the gaming forum to ask about the best games of the year" --knowledge-base-path-prefix skill_library/reddit/reddit_kb_post
```

To compare the performance without the knowledge base, remove the `--knowledge-base-path-prefix` argument:

```bash
python -m skillweaver.attempt_task __REDDIT__ "Post to the gaming forum to ask about the best agmes of the year"
```

### Browser-Use Version

This is an experimental version that uses the agent from [Browser-Use](https://browser-use.com/). It converts our knowledge base into a Browser-Use `Controller` object that can be used to extend the action space of an existing agent.

To attempt a task, you can use the following command:

```bash
python -m skillweaver.attempt_task_browser_use <start-url> <task> [...options]
```

Arguments:

- `start-url`: The URL to start the task from. You can use `__REDDIT__`, `__MAP__`, `__SHOPPING__`, `__SHOPPING_ADMIN__`, and `__GITLAB__` as the prefix if you would like to load the address from environment variables and perform the login step (required for most WebArena tasks).
- `task`: The task to attempt. This should be a string that describes the task to be attempted.
- `--agent-lm-name [lm_name]`: The name of the LLM to use for the agent. Default: `gpt-4o`.
- `--knowledge-base-path-prefix`: The path to the synthesized APIs (without `_code.py`). For example, `logs/explore-reddit-gpt4o/iter_79/kb_post`.
- `--headless`: Whether to attempt the task in headless mode.

For example, to try a task on the `reddit` website, you could use the following command:

```bash
python -m skillweaver.attempt_task_browser_use __REDDIT__ "Post to the gaming forum to ask about the best games of the year" --knowledge-base-path-prefix skill_library/reddit/reddit_kb_post
```

To compare the performance without the knowledge base, remove the `--knowledge-base-path-prefix` argument:

```bash
python -m skillweaver.attempt_task_browser_use __REDDIT__ "Post to the gaming forum to ask about the best agmes of the year"
```

## Explore a Website

Once you have set up your virtual environment and created a `.env` file with the appropriate configuration, you can explore a website using the following command:

```bash
python -m skillweaver.explore [website] [out_dir] --iterations [niter] (... options ...)
```

Arguments:

- `website`: The URL or name of the website to explore. You can specify a WebArena website by passing in the name of the website (e.g., `shopping`). The available WebArena environments are `shopping`, `shopping_admin`, `map`, `reddit`, and `gitlab`.
- `out_dir`: The directory to save the exploration results. Note that if a directory already exists at the specified path, the exploration will not start.
- `--iterations [niter]`: The number of iterations to run the exploration for. Default: 10.
- `--agent-lm-name [lm_name]`: The name of the LLM to use for the agent. Default: `gpt-4o`.
- `--api-synthesis-lm-name [lm_name]`: The name of the LLM to use for API synthesis.
- `--success-check-lm-name [lm_name]`: The name of the LLM to use for success checking. Default: `gpt-4o`.
- `--explore-schedule`: How to perform exploration and testing iterations. Can be of the format `test_probability:X` to test a generated API (if possible) with probability `X`, or `explore:X,test:Y` to alternate between `X` iterations of exploration and `Y` iterations of testing.
- `--allow-recovery`: Whether to allow the agent to "patch" APIs that throw exceptions during testing. Default: `--allow-recovery`. This can be disabled with `--no-allow-recovery`.
  Here is an example command:

```bash
python -m skillweaver.explore reddit logs/explore-reddit-gpt4o --agent-lm-name gpt-4o --api-synthesis-lm-name gpt-4o --iterations 160
```

## Run Evaluations

WebArena recommends using Docker containers to host the websites that are being evaluated. We recommend taking a look at [their guide](https://github.com/web-arena-x/webarena/tree/main/environment_docker) to download the containers. We have an automated way to run evaluations using these containers once downloaded, but you can also run the containers manually, or even specify a custom URL to evaluate with instead of using the containers.

### Managed Containers (Parallel Evaluation)

We orchestrate multiple docker container to allow running experiments in parallel. The Orchestrator Server should run outside of Docker (e.g., with a virtualenv). It exposes REST endpoints on port 5125, used internally by the containers context manager.

Before running experiments, we need to run the orchestrator.

```bash
python -m skillweaver.containerization.serve
ORCHESTRATOR_PORT=5128 python -m skillweaver.containerization.serve
```

#### Networking Setup

The containers will be routed to port `8000`, `8001`, `8002`, etc. Ensure that these ports are accessible externally if you are using a cloud environment. Make sure the `IP` variable is set correctly in your `.env` file if using a cloud environment; otherwise, the containers may redirect you to `127.0.0.1`, which will be incorrect if you are using a server (e.g. AWS) to run the test.

### Existing Container (Single Evaluation)

To evaluate a single website using an existing container, set the following environment variables in your `.env` file:

```bash
SHOPPING=(hostname)
SHOPPING_ADMIN=(hostname)
REDDIT=(hostname)
GITLAB=(hostname)
MAP=(hostname)
CONTAINER_SETUP=manual
```

Use `CONTAINER_SETUP=manual` to use your existing container. If you would like to use the containerization framework, omit this line. The orchestrator server will automatically spin up containers as needed.

### Execution

To run the evaluation, use the following command:

```bash
python -m skillweaver.evaluate_benchmark [website] [out_dir] (... options ...)
```

Arguments:

- `website`: The name of the website to evaluate. This can be one of `shopping`, `shopping_admin`, `reddit`, `gitlab`, or `map`.
- `out_dir`: The directory to save the evaluation results. Note that if a directory already exists at the specified path, the evaluation will not start.
- `--time-limit [time_limit]`: The agent's time limit to complete each evaluation task. Default: 10 actions.
- `--knowledge-base-path-prefix [prefix]`: The prefix of the knowledge base to use for the evaluation. Default: `None` (no knowledge base). This should be of the format `/path/to/iteration/dir/kb_post`.
- `--lm-name [lm_name]`: The name of the LLM to use for the agent. Default: `gpt-4o-2024-08-06`.
- `--pool-size [pool_size]`: The number of subprocesses for evaluation. Each subprocess gets its own Docker container. Default: 8.
- `--use-debugger-eval`: Whether to use the modified WebArena debugger which adds additional information about why a test case failed. Default: `True`.
- `--allow-recovery`: Whether to allow the agent to "patch" APIs that throw exceptions during testing. Default: `True`.
- `--reduced-set`: Whether to use a reduced set of test cases (one test case per unique "intent template" provided in the WebArena benchmark). Default: `True`.
- `--allow-unverified-apis`: Whether to allow the agent to use APIs that have not been executed without a runtime error. Default: `False`.
- `--selected-tasks [task1,task2,...] OR reduced_set`: A list of task indices to evaluate. If specified as `reduced_set`, will select one of each `intent_template` from the WebArena benchmark (approximately 20-40 out of 100+ tasks). If specified as a list of integers, will select tasks by index from the WebArena benchmark. Default: `None`, which will evaluate all tasks in the benchmark for that website.

### Prompt Organization

The prompts have all been organized into separate .md files and put under `skillweaver/templates`.



## Disclaimer

This dataset was collected and released solely for research purposes, with the goal of making the web more accessible via language technologies. The authors are strongly against any potential harmful use of the data or technology to any party. 


## OpenAI Function Calling execution

`attempt_task()` and `eval_webshop.py` accept `execution_mode="function_calling"`.
The default remains `codegen` for controlled comparisons. FastPath uses native
OpenAI tools in Function Calling mode, including an explicit slow-path deferral.
Composite tools follow retrieval results. With `two_tier`, Function Calling also
registers every enabled, Verified Atomic skill so search, option selection and
commit actions remain callable. Unsupported actions use `execute_playwright_code`;
verified completion uses `terminate_task`.

`run_skill_sequence` executes 2–4 calls in order within one LLM round:

```json
{
  "steps": [
    {"skill_name": "prim_press_option", "arguments": {"option_label": "Large", "axis": "Size"}},
    {"skill_name": "prim_press_option", "arguments": {"option_label": "Blue", "axis": "Color"}},
    {"skill_name": "prim_click_buy_now", "arguments": {}}
  ]
}
```

All arguments must be grounded in the task or observed page. The dispatcher
validates every step before executing any step, then rechecks availability and
safety for each call. Exceptions, unsuccessful/unverified receipts and terminal
URLs stop the sequence. Completed steps and their receipts remain in the action
log; a failed prefix is never replayed automatically.

Production defaults to `two_tier`: Composite retrieval stays ranked, while the
Verified Atomic layer is added to SlowPath tools and the batch-tool enum. FastPath
continues to evaluate the original Top-1 candidate. `flat` keeps its retrieved-only
tool scope. For the eight-skill `atomic_v6` library:

```bash
LM_TEMPERATURE=0 .venv/bin/python eval_webshop.py \
  --kb-prefix logs/explore_webshop_atomic_v6/kb_frozen \
  --lm-name Qwen/Qwen3.5-9B --num-tasks 20 \
  --retrieval-mode hybrid_rerank --retrieval-layer-routing two_tier --retrieval-top-k 3 \
  --execution-mode function_calling --enable-fast-path \
  --out-dir logs/eval_webshop_function_calling
```

For an A/B comparison, keep the model, task split, temperature, retrieval and
FastPath settings identical and change only `--execution-mode` and `--out-dir`.
Summary files record the execution mode, retrieval settings and validation failure
rate (rejected action proposals / action proposals, including codegen correction
attempts). Test evaluation keeps the skill library read-only. No text response is
interpreted as a tool call; a backend must return real `tool_calls`.


## Working memory failure attribution

Each task builds a lightweight `SkillCatalog` from the complete KB, including
Atomic dependencies omitted by ranked Composite retrieval. Recommendations are
limited to skills currently exposed to the agent, Verified, enabled and outside
cooldown; explicit route preconditions and the task's commit requirement also
filter candidates. Catalogs, selected alternatives and rejection reasons are saved
in retrieval/working-memory diagnostics, without inserting the full catalog into
the inference prompt.

Failures are normalized as `filter_miss`, `needs_followup`, `arg_error`,
`locator_or_env` or `no_progress_void`. Composite failures warn after two attempts
and cool for two steps after three eligible failures. Parameter errors never cool
a skill. Atomic filter misses remain callable; three consecutive locator failures
cool only that Atomic skill for one step. Follow-up guidance favors available
stage/commit operations and never recommends restarting search.

Void returns require before/after URL and A11y evidence. Changed observations reset
the semantic streak; missing observations do not establish failure. Two unchanged
void observations can establish `no_progress_void`, except for read skills or
skills explicitly marked `allow_void_return` in metadata. The latter also bypass
the unchanged-page counter when they have no exception or validation error.
Snapshots include failure categories, alternatives, availability exclusions and
fixed numeric RL features. Tool schemas and historical prompt prefixes remain
unchanged by working-memory recommendations or cooldowns.
