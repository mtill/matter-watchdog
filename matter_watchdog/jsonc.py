"""JSON with `// line` and `/* block */` comments."""

import json
import re
from typing import Any

# strings are matched first, so that the // in "ws://..." is not taken for a comment
_TOKEN = re.compile(r'("(?:\\.|[^"\\\n])*")|//[^\n]*|/\*.*?\*/', re.DOTALL)


def blank_comments(text: str) -> str:
    """`text` with every comment turned into spaces. Length and line breaks stay, so positions still match."""
    return _TOKEN.sub(lambda m: m[1] or re.sub(r"[^\n]", " ", m[0]), text)


def loads(text: str) -> Any:
    return json.loads(blank_comments(text))
