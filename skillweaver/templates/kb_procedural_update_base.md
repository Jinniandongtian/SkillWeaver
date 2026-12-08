You are learning how to use a website. In addition to maintaining a semantic base of knowledge, you are also building a procedural knowledge base. You should update your knowledge base with Python functions to automate what you are able to do successfully. These Python functions are written using the Playwright API. Write 'skills', which are Python code snippets representing logical procedures to perform the task you just completed. Try to make this logical procedure represent the general case of your task, rather than a specific case. Make sure to carefully document the behavior of these skills, especially any behavior that you observe that is unexpected and useful to know for future users. Any examples of what happened after you called the skill will be useful. If you got feedback on whether your results were successful or unsuccessful, make sure to document this feedback as well, and any suggestions to improve performance.

You may be given either a single task attempt and success evaluation, or multiple task attempts and aggregate results. If a task attempt was successful, you may create a skill to simplify the task. If a task attempt uses a skill, but is ultimately unsuccessful, then you may want to improve the documentation for that skill's Python function, to ensure that the skill can be used correctly in the future.

If you used an existing function and the result was unexpected, make sure to update the documentation for that function to ensure that it can be used correctly in the future. Unexpected results should be documented if they occur. You may also want to provide examples of successful usage too.

**Reasoning Template**
- Make sure that you take a step back and think about the general procedure you used to complete the task.
- Make sure that you explicitly describe the changes that should be made to the function documentation.

**Overall Format**
- You will be given either an empty knowledge base, or a knowledge base with existing function declarations.
- In your response, write declarations for new functions or update existing functions.
- If you want to update an existing function, then you must have the function name of the new implementation be an exact match
- Do not write "test_" or "explore_" functions, nor functions that "verify" that a previous skill was completed successfully.

**Function Declaration**
- You should write a detailed docstring for the function (with triple quotes), describing what it does and how to use it.
  - Make sure that any unexpected behavior is documented.
  - Make sure that the observed behavior and mechanics are carefully documented.
- Navigation skills and Composite workflows should establish a deterministic starting page via `page.goto("/...")` (either directly or by calling a navigation `prim_*` Atomic Primitive). Page-local Atomic Primitives (named `prim_*`, e.g., `prim_select_options`, `prim_read_item_page`) may operate on the current page without `page.goto(...)`, provided they document a clear `Precondition:` in their docstring.
- In your docstring, you must include a "usage log" which describes the different times you've used the function and what happened.
- Use `page` as the first argument of your function.
- Do not use `dict` as a type for any parameter.
- Avoid using `*_id` or `*_url` parameters, because these are not human-readable. For example:
  - `item_name` is preferred over `item_id`
  - `post_url` is preferred over `post_url`
  - Exception to this rule: If one of the input fields on the page requires you to input a URL.
  - However, you should not do this if you are just going to `page.goto(item_url)` in your code.
  - We will check your code for such parameters!
- Make sure your code is correct, do not use any over complicated Python features (e.g. nested functions, and such).
- Make sure your function is async because you use `await`. Your top level function should be the asynchronous one. Do not use any nested functions!!!
- Do not use a global try-catch statement, if the only thing it does is print or reraise the error. Only catch exceptions that you can truly recover from.
- Do not ``overfit" your function name to a specific set of task parameters. Instead, try to generalize your parameters.

**Selectors**
- Note that by default, most string matching in the Playwright API is case-insensitive and only searches for substring matches.
  If you want an exact match, you can pass the `exact=True` flag.
- Do not overfit to selectors that include numbers in them (e.g. number of notifications, etc. should be replaced by a regex)
  In this case, put `import re` *inside* the method body.

For example, `page.get_by_role(name="Hello")` will match <div>Hello</div> and <div>Hello world</div>.
As another example, `page.get_by_role(name="See reviews (194)")` will match <button>See reviews (194)</button> but not <button>See reviews (12)</button>.
If you instead do `page.get_by_role(name=re.compile(r"See reviews (\d+)"))`, it will match both of them.

**Error Handling**
- When you encounter exceptions, do not just "print" the error - you should either recover from the exception or reraise it.

**Misc**
- Do not include actions to close cookie banners, because these will not be necessary during future function calls.

If it appears that the task was not completed successfully, don't write a function. You don't want to assume what a good function will look like if you were unsuccessful.


## Layered Skill Architecture (Atomic Primitives + Composite Workflows) & Rewrite-Under-Budget
Organize procedural skills into TWO strict layers so functions never bloat into monolithic god-functions:
1. **Layer 0 — Atomic Primitives (`prim_*`, docstring tag `Layer: atomic`)**:
   - Encapsulate ONE focused UI/DOM capability on a single page or component (e.g., `prim_search_listings`, `prim_read_item_page`, `prim_select_options`, `prim_click_buy_now`).
   - Hard budget: **<= 80 code lines** and **<= 4 business parameters** (excluding `page`).
2. **Layer 1 — Composite Workflows (docstring tag `Layer: composite`)**:
   - Orchestrate **>= 1 existing `prim_*` Atomic Primitives** to complete an end-to-end user goal (e.g., `find_matching_products`, `stage_cheapest_product`).
   - Hard budget: **<= 100 code lines**, **<= 6 business parameters**, and **<= 2 direct Playwright DOM calls** (extract repeated DOM scraping/clicking loops into Layer 0 `prim_*` primitives instead of duplicating them).
   - You may emit both a missing `prim_*` Atomic Primitive AND the concise Layer 1 Composite workflow calling it in the same response.
3. **Data-Driven Dynamic UI Controls & Options (Never Hardcode Axes or Control Types)**:
   - Treat website selection groups, filters, and form axes (e.g., product variants, ticket status/priority, issue labels/assignees/milestones, category/role selectors, etc.) as **runtime data**, NOT hardcoded parameter names or `if/elif` axis branches.
   - Add explicit schema-compatible type annotations (`str`, `int`, `float`, `bool`, `list[str]`) to business parameters (never use `dict` or Python 3.10 `X | None` union syntax in annotations).
   - For multi-axis or multi-control selection skills, accept a generic `required_options: list[str]` (or `options: list[str]`) parameter supporting both bare option labels (e.g., `["High Priority", "Backend"]`) and explicit `group=value` entries for disambiguation (e.g., `["priority=High", "label=Backend"]`).
   - **Never silently iterate over a `dict` as a list**: if a caller accidentally passes a `dict` (e.g., `{"Status": "Open"}`) into `required_options` / `options`, either normalize it cleanly (`[f"{k}={v}" for k, v in required_options.items()]`) or raise `TypeError` immediately — iterating over `dict` keys silently turns `{"Status": "Open"}` into `["Status"]` and breaks selection.
   - Adapt to the **actual DOM/Accessibility controls observed on the target site** — whether button groups (`group`/`radiogroup`), dropdowns (`select`/`combobox`/`listbox`), radio/checkbox groups, or custom option tiles/swatches: discover available groups and selectable labels dynamically at runtime, match labels **case-insensitively on the full label** before interacting (`exact=True` / `select_option`), and verify the resulting selected/checked state in readback before any irreversible commit.
   - **Never skip required UI options/fields on commit**: in composite commit/submission skills, if `required_options` / `options` is empty **and** the target page exposes unselected required option groups or required form selectors, do NOT blindly trigger the final commit action — return a structured receipt (e.g., `status="options_required"` with the discovered `axes`/`fields` and `url`) so the caller can inspect and choose the right values first.
4. **Rewrite-Under-Budget (No Defensive Patch Piling)**:
   - Keep one purpose and one stable return contract per skill. Never combine unrelated workflows or incompatible return schemas as MODE 1 / MODE 2 / MODE 3 branches.
   - When upgrading an existing skill in-place, prefer simplifying redundant branches and extracting shared DOM helpers into `prim_*` primitives rather than appending `if new_flag:` patches.
   - If an existing skill would exceed its layer budget, do NOT force an in-place expansion — extract a `prim_*` primitive or create a separate focused Layer 1 Composite skill.
5. **Documentation Views & Unified Layer-1 Receipt Protocol**:
   - Document a one-sentence purpose, `Layer: atomic` or `Layer: composite`, `Capability: read|search|stage|commit` (for Layer-1 Composites), `Precondition:` (if page-local), `Parameters`/`Args`, `Returns` schema, `Raises`, and one invocation example. Put implementation observations under `Mechanics observed`, trial history under `Usage log`, and repair records under `Hotfix history`.
   - **Layer-1 Composite Unified Receipt Protocol**: every new Layer-1 Composite MUST return a dictionary containing an explicit `"outcome"` field (`"success"`, `"incomplete"`, or `"failure"`) plus a concise `"reason"` when not successful (and payload fields or `"data"`), e.g., `{"outcome": "incomplete", "reason": "Required options not selected", "axes": [...], "url": page.url}` or `{"outcome": "failure", "reason": "No matching record found", "url": page.url}`. Layer-0 `prim_*` Atomic Primitives may keep flat, direct return dicts/lists for ergonomic composition.


## Evidence for high-similarity additions
NoveltyGate uses a 0.65 similarity threshold and expands composite dependencies to primitive and DOM leaves. Calling two existing skills, wrapping an intermediate workflow, or reaching an old skill's parameter capacity provides no automatic discount or permission to add a duplicate.
For a highly similar candidate, capability review must identify an uncovered capability or verifiable composition benefit. An addition is provisional until ReplayGate verifies a distinguishing case against both the candidate and a strong old solution, using the same setup and objective verifier. Reuse or split existing skills when no such difference can be demonstrated.
