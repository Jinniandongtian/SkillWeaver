"""Shared normalization for generated action code, before validation and execution."""

import ast
import re
import textwrap
from collections.abc import Iterable


def _strip_markdown_fences(code: str) -> str:
    stripped = code.strip()
    m = re.match(r"^```(?:python|py)?\s*\n(.*?)\n```\s*$", stripped, re.DOTALL | re.IGNORECASE)
    if m:
        return m.group(1)
    return code


def _strip_redundant_skill_imports(code: str, known_skill_names: set[str]) -> str:
    """AST-safely strip redundant `import <skill_name>` / `from ... import <skill_name>`.

    Skills in the active KnowledgeBase are pre-injected into the execution module's global
    scope. Small models frequently write `import inspect_matching_items` or
    `from skills import prim_click_buy_now`, which causes Pyright `reportMissingImports`
    failures. Only removes unaliased (or same-name aliased) imports of known skills so
    unrelated imports and aliased imports are never broken.
    """
    if not known_skill_names:
        return code
    try:
        tree = ast.parse(code)
    except SyntaxError:
        return code

    changed = False

    class _SkillImportStripper(ast.NodeTransformer):
        def _is_redundant_alias(self, alias: ast.alias) -> bool:
            # Strip only when the bound local name matches the pre-injected skill name.
            if alias.name in known_skill_names and (
                alias.asname is None or alias.asname == alias.name
            ):
                return True
            return False

        def visit_Import(self, node: ast.Import) -> ast.AST | None:
            nonlocal changed
            kept = [a for a in node.names if not self._is_redundant_alias(a)]
            if len(kept) == len(node.names):
                return node
            changed = True
            if not kept:
                return None
            node.names = kept
            return node

        def visit_ImportFrom(self, node: ast.ImportFrom) -> ast.AST | None:
            nonlocal changed
            kept = [a for a in node.names if not self._is_redundant_alias(a)]
            if len(kept) == len(node.names):
                return node
            changed = True
            if not kept:
                return None
            node.names = kept
            return node

        def _ensure_non_empty_body(self, node: ast.AST) -> ast.AST:
            self.generic_visit(node)
            body = getattr(node, "body", None)
            if isinstance(body, list) and len(body) == 0:
                body.append(ast.Pass())
            return node

        visit_FunctionDef = _ensure_non_empty_body
        visit_AsyncFunctionDef = _ensure_non_empty_body
        visit_If = _ensure_non_empty_body
        visit_For = _ensure_non_empty_body
        visit_AsyncFor = _ensure_non_empty_body
        visit_While = _ensure_non_empty_body
        visit_With = _ensure_non_empty_body
        visit_AsyncWith = _ensure_non_empty_body
        visit_Try = _ensure_non_empty_body

    new_tree = _SkillImportStripper().visit(tree)
    if not changed:
        return code
    ast.fix_missing_locations(new_tree)
    try:
        unparsed = ast.unparse(new_tree)
        ast.parse(unparsed)
        return unparsed
    except Exception:
        return code


def fix_code_formatting(
    generated_code: str,
    known_skill_names: Iterable[str] | None = None,
) -> str:
    """AST 安全的 act(page) 代码规范化器。

    修复原版两处致命破坏漏洞：
      1. 原版无条件 `replace("\\\\n", "\\n")` 会撕裂合法字符串字面量如 `txt.split("\\n")`，
         造成 `SyntaxError: unterminated string literal`；现仅在“无真实换行符且含转义换行符”
         的双重转义单行代码上按需还原。
      2. 原版用正则抓取最后一行 `= await` 的缩进并在函数末尾追加 `return`，若该赋值位于
         `for`/`if`/`try` 嵌套块内，会在函数末尾拼出 `        return x` 导致 `IndentationError`；
         现严格基于 AST 仅检查 `act` 函数体**顶层**语句，并用顶层缩进补 `return`，且经 `ast.parse` 兜底验证。
    """
    code = _strip_markdown_fences(generated_code or "")

    # 仅在代码不含真实换行符（典型的双重转义 JSON 字符串）时才将字面量 `\n` 还原为换行，
    # 绝不破坏多行合法代码里的 `txt.split("\n")` 等字符串字面量！
    if "\n" not in code and "\\n" in code:
        candidate = code.replace("\\n", "\n")
        try:
            ast.parse(candidate)
            code = candidate
        except SyntaxError:
            # 即使仍缺 `async def act(page):` 外壳，单行双重转义也需要还原换行
            code = candidate

    code = textwrap.dedent(code).strip("\r\n")

    # 安全清理行尾分号（若原代码或清理后可解析，仅保留不破坏 AST 的清理结果）
    lines = code.splitlines()
    cleaned_lines = []
    for line in lines:
        line_r = line.rstrip()
        if line_r.endswith(";"):
            line_r = line_r[:-1]
        cleaned_lines.append(line_r)
    cleaned_code = "\n".join(cleaned_lines)
    try:
        ast.parse(cleaned_code)
        code = cleaned_code
    except SyntaxError:
        try:
            ast.parse(code)
        except SyntaxError:
            code = cleaned_code

    # 若模型误写了同步 `def act(page):`（漏写 async 却在体内使用 await），直接补回 `async`
    if re.search(r"^\s*async\s+def\s+act\s*\(", code, re.MULTILINE) is None and re.search(
        r"^\s*def\s+act\s*\(", code, re.MULTILINE
    ):
        code = re.sub(r"^(\s*)def(\s+act\s*\()", r"\1async def\2", code, count=1, flags=re.MULTILINE)

    # 检查是否已包含顶层 `async def act(...)`（支持类型注解如 `async def act(page: Page):`）
    has_act_def = re.search(r"^\s*async\s+def\s+act\s*\(", code, re.MULTILINE) is not None
    if not has_act_def:
        non_empty = [line for line in code.splitlines() if line.strip() != ""]
        if non_empty:
            indented_code = "\n".join("    " + line for line in non_empty)
        else:
            indented_code = "    pass"
        code = f"async def act(page):\n{indented_code}"

    if known_skill_names:
        skill_name_set = {str(n).strip() for n in known_skill_names if str(n).strip()}
        if skill_name_set:
            code = _strip_redundant_skill_imports(code, skill_name_set)

    # 基于 AST 安全地检查并仅对顶层 `var = await ...` 自动补 `return var`
    try:
        tree = ast.parse(code)
    except SyntaxError:
        return code

    act_fn = next(
        (n for n in tree.body if isinstance(n, ast.AsyncFunctionDef) and n.name == "act"),
        None,
    )
    if act_fn is None or not act_fn.body:
        return code

    # 若函数体内任意位置已有 return 语句，则不做任何修改
    if any(isinstance(n, ast.Return) for n in ast.walk(act_fn)):
        return code

    # 仅考察 act 函数体直接顶层语句（绝不把 for/if/try 内部的局部变量和深层缩进拎到末尾）
    last_top_level_var: str | None = None
    for stmt in act_fn.body:
        if (
            isinstance(stmt, ast.Assign)
            and len(stmt.targets) == 1
            and isinstance(stmt.targets[0], ast.Name)
            and isinstance(stmt.value, ast.Await)
        ):
            last_top_level_var = stmt.targets[0].id

    if last_top_level_var:
        code_lines = code.splitlines()
        first_stmt_lineno = act_fn.body[0].lineno
        body_indent = "    "
        if 1 <= first_stmt_lineno <= len(code_lines):
            m_indent = re.match(r"^(\s+)", code_lines[first_stmt_lineno - 1])
            if m_indent:
                body_indent = m_indent.group(1)

        insert_at = getattr(act_fn, "end_lineno", len(code_lines)) or len(code_lines)
        new_lines = (
            code_lines[:insert_at]
            + [f"{body_indent}return {last_top_level_var}"]
            + code_lines[insert_at:]
        )
        candidate_code = "\n".join(new_lines)
        try:
            ast.parse(candidate_code)
            return candidate_code
        except SyntaxError:
            return code

    return code
