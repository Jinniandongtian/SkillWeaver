import re
from re import Pattern
try:
    from playwright._impl import _str_utils
except ImportError:
    _str_utils = None

def escape_regex_for_selector(text: Pattern) -> str:
    # Even number of backslashes followed by the quote -> insert a backslash.
    return (
        "/"
        + re.sub(r'(^|[^\\])(\\\\)*(["\'`])', r"\1\2\\\3", text.pattern)
        .replace(">>", "\\>\\>")
        .replace("/", "\\u002F")
        + "/"
        + _str_utils.escape_regex_flags(text)
    )


def apply():
    if _str_utils is None:
        return
    _str_utils.escape_regex_for_selector = escape_regex_for_selector
