import ast

from skillweaver.knowledge_base.knowledge_base import KnowledgeBase
from skillweaver.knowledge_base.type_checking import find_type_errors


_PLAYWRIGHT_PAGE_ASYNC_METHODS = frozenset(
    {
        "title",
        "content",
        "goto",
        "reload",
        "go_back",
        "go_forward",
        "wait_for_load_state",
        "wait_for_url",
        "wait_for_timeout",
        "wait_for_selector",
        "screenshot",
        "evaluate",
        "inner_text",
        "text_content",
        "inner_html",
        "get_attribute",
        "input_value",
        "is_visible",
        "is_checked",
        "is_disabled",
        "is_enabled",
        "is_hidden",
        "click",
        "fill",
        "press",
        "check",
        "uncheck",
        "select_option",
        "hover",
        "focus",
        "dblclick",
        "type",
    }
)


def _extract_async_function_names(kb_code: str) -> set[str]:
    if not kb_code or not kb_code.strip():
        return set()
    try:
        tree = ast.parse(kb_code)
    except SyntaxError:
        return set()
    return {
        node.name
        for node in tree.body
        if isinstance(node, ast.AsyncFunctionDef)
    }


def _describe_known_async_call(call: ast.Call, kb_async_names: set[str]) -> str | None:
    if isinstance(call.func, ast.Name) and call.func.id in kb_async_names:
        return f"{call.func.id}(...)"
    if (
        isinstance(call.func, ast.Attribute)
        and isinstance(call.func.value, ast.Name)
        and call.func.value.id == "page"
        and call.func.attr in _PLAYWRIGHT_PAGE_ASYNC_METHODS
    ):
        return f"page.{call.func.attr}(...)"
    return None


def _collect_unawaited_return_calls(
    expr: ast.AST | None, kb_async_names: set[str], out: list[tuple[int, str]]
) -> None:
    """Inspect a `return` expression and literal containers for unawaited async calls.

    Deliberately does NOT descend into arbitrary Call arguments (such as `asyncio.gather(...)`),
    so valid coroutine-passing patterns never trigger false positives.
    """
    if expr is None or isinstance(expr, ast.Await):
        return
    if isinstance(expr, ast.Call):
        desc = _describe_known_async_call(expr, kb_async_names)
        if desc is not None:
            out.append((getattr(expr, "lineno", 0), desc))
        return
    if isinstance(expr, (ast.Tuple, ast.List, ast.Set)):
        for elt in expr.elts:
            _collect_unawaited_return_calls(elt, kb_async_names, out)
    elif isinstance(expr, ast.Dict):
        for k in expr.keys:
            _collect_unawaited_return_calls(k, kb_async_names, out)
        for v in expr.values:
            _collect_unawaited_return_calls(v, kb_async_names, out)


def find_unawaited_async_calls(tree: ast.AST, kb_async_names: set[str]) -> list[str]:
    """Detect zero-false-positive unawaited async calls in bare statements and return values."""
    hits: list[tuple[int, str]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Expr) and isinstance(node.value, ast.Call):
            desc = _describe_known_async_call(node.value, kb_async_names)
            if desc is not None:
                hits.append((getattr(node.value, "lineno", 0), desc))
        elif isinstance(node, ast.Return):
            _collect_unawaited_return_calls(node.value, kb_async_names, hits)

    messages: list[str] = []
    seen: set[tuple[int, str]] = set()
    for lineno, desc in hits:
        key = (lineno, desc)
        if key in seen:
            continue
        seen.add(key)
        loc = f" at line {lineno}" if lineno else ""
        messages.append(
            f"Unawaited async call `{desc}`{loc}: add `await` before calling it."
        )
    return messages


def sanity_check_codegen_code(
    code: str,
    disabled_function_names: list[str],
    knowledge_base: KnowledgeBase,
    as_reference_only: bool,
):
    errors: list[str] = []
    try:
        # Syntax check.
        tree = ast.parse(code)
        # ast.parse accepts top-level await/return; compile also checks scope.
        compile(tree, "<generated action>", "exec")
        act_functions = [
            node for node in tree.body
            if isinstance(node, ast.AsyncFunctionDef) and node.name == "act"
        ]
        if len(act_functions) != 1:
            raise SyntaxError("Provide exactly one top-level `async def act(page):` function.")
        for f in tree.body:
            if isinstance(f, ast.AsyncFunctionDef):
                if f.name != "act":
                    raise SyntaxError("Function name must be 'act'")
                elif (
                    len(f.args.posonlyargs + f.args.args) != 1
                    or (f.args.posonlyargs + f.args.args)[0].arg != "page"
                    or f.args.vararg is not None
                    or f.args.kwarg is not None
                    or f.args.kwonlyargs
                ):
                    raise SyntaxError(
                        "Function must take exactly one argument: `page`."
                    )

        for node in ast.walk(tree):
            if isinstance(node, ast.Call):
                if isinstance(node.func, ast.Name):
                    if node.func.id in disabled_function_names:
                        errors.append(
                            f"Function `{node.func.id}` is disabled. Please use another function."
                        )
                        break
    except SyntaxError as e:
        line_info = f" at line {e.lineno}" if e.lineno else ""
        errors.append(f"Syntax error{line_info}: {e.msg or e.args[0]}")
        return errors

    kb_async_names = (
        _extract_async_function_names(knowledge_base.code)
        if not as_reference_only
        else set()
    )
    errors.extend(find_unawaited_async_calls(tree, kb_async_names))

    for f in ["click", "fill", "type"]:
        if "page." + f in code:
            errors.append(
                f"Please use the `page.get_by_...().{f}()` functions instead of the `page.{f}(selector)` functions."
            )
            break

    type_errors = find_type_errors(
        code,
        context=f"import asyncio, re\n{knowledge_base.code if not as_reference_only else ''}",
    )
    for message, rule, start_line, end_line in type_errors:
        errors.append(f"Type error: {message} ({rule}) at line {start_line + 1}")

    if len(type_errors) > 0 and as_reference_only:
        errors.append(
            "Note that you cannot truly *use* any of the functions in the context! You must only *refer* to them."
        )

    if ".locator(" in code or ".query_selector" in code:
        errors.append(
            "Please use Accessibility Tree-centric selectors, like `page.get_by_role()`, `.nth()`, instead of the CSS-style selectors like `.locator()` or `.query_selector()`."
        )
        return errors

    return errors


if __name__ == "__main__":
    test_code = f"""
async def act(page):
    await update_bio('I am a robot.')
    """
    context = f"""
import asyncio, os

{open("./skillweaver/oracles/beyond_browsing/bb_reddit_code.py").read()} 
"""
    # result = typecheck_generated_api(test_code, context)

    errors = sanity_check_codegen_code(
        test_code,
        disabled_function_names=[],
        knowledge_base=KnowledgeBase(code=context),
        as_reference_only=False,
    )

    print(errors)
