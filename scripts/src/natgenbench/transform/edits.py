"""Byte-offset edit construction for the NatGen adapter."""

import difflib
import re

from .languages import STRUCTURAL_TOKENS
from .parser import natgen, nodes


def apply_edits(data, edits):
    """All offsets refer to the original UTF-8 bytes, including comments and trivia."""
    parts = []
    pos = 0
    for start, end, value in sorted(edits):
        if not pos <= start <= end <= len(data):
            return None
        parts.extend((data[pos:start], value))
        pos = end
    return b"".join([*parts, data[pos:]]).decode()


def comparison_sites(language, data, root, macros):
    operators = {b"<": b">", b">": b"<", b"<=": b">=", b">=": b"<=",
                 b"==": b"==", b"!=": b"!=", b"===": b"===", b"!==": b"!=="}
    simple = {"integer", "float", "number_literal", "identifier", "variable_name", "int_literal",
              "float_literal", "nil", "number", "null", "decimal_integer_literal", "true", "false"}
    for node in nodes(root):
        if node.type not in {"binary_expression", "comparison_operator"}:
            continue
        children = [child for child in node.children if child.type != "comment"]
        if len(children) != 3:
            continue
        left, op, right = children
        if left.type not in simple or right.type not in simple or op.text not in operators:
            continue
        if language in {"cpp", "python", "ruby"} and any(n.type == "identifier" for n in (left, right)):
            continue
        if language in {"javascript", "typescript"} and op.text not in {b"===", b"!=="}:
            continue
        if language == "php" and any(n.type == "variable_name" and
                not re.fullmatch(rb"\$[A-Za-z_]\w*", n.text) for n in (left, right)):
            continue
        if language in {"c", "cpp"}:
            ancestor = node.parent
            while ancestor is not None and not ancestor.type.startswith("preproc"):
                ancestor = ancestor.parent
            # A macro name can also occur outside its definition.
            if ancestor is not None or any(n.text in macros for n in (left, right)):
                continue
        replacements = (right.text, operators[op.text], left.text)
        if language == "go":
            tokens, _ = natgen().GoProcessor.get_tokens_for_opswap(data, node, left, op, right)
            if len(tokens) != 3:
                continue
            replacements = tuple(token.encode() for token in tokens)
        yield [(part.start_byte, part.end_byte, value)
               for part, value in zip((left, op, right), replacements)]


def c_macro_names(data):
    return set(re.findall(rb"^[ \t]*#[ \t]*define[ \t]+([A-Za-z_]\w*)", data, re.MULTILINE))


def project_tokens(data, root, original, modified):
    """Project each edit separately; refuse ambiguous token boundaries or lost trivia."""
    if list(original) == modified:
        return None
    bounds = {(n.start_byte, n.end_byte) for n in nodes(root)}
    comments = {n.start_byte: n.end_byte for n in nodes(root) if n.type == "comment"}
    spans = []
    words = []
    pos = 0
    for token in original:
        if token in STRUCTURAL_TOKENS:
            words.append(token)
            spans.append(None)
            continue
        raw = token.encode()
        if not raw.strip():
            continue
        while pos < len(data):
            if pos in comments:
                pos = comments[pos]
            elif data[pos:pos+1].isspace():
                pos += 1
            elif data.startswith(b"\\\r\n", pos):
                pos += 3
            elif data.startswith(b"\\\n", pos):
                pos += 2
            else:
                break
        end = pos + len(raw)
        if (pos, end) not in bounds or data[pos:end] != raw:
            return None
        pieces = token.split()
        words.extend(pieces)
        spans.extend([(pos, end)] if len(pieces) == 1 else [None] * len(pieces))
        pos = end

    edits = []
    for tag, a, b, c, d in difflib.SequenceMatcher(None, words, modified, autojunk=False).get_opcodes():
        if tag == "equal":
            continue
        changed = spans[a:b]
        if any(span is None for span in changed) or any(w in STRUCTURAL_TOKENS for w in modified[c:d]):
            return None
        if b - a == d - c:
            edits.extend((start, end, word.encode()) for (start, end), word in zip(changed, modified[c:d]))
            continue
        if changed:
            begin, end = changed[0][0], changed[-1][1]
            # Only synthesize contiguous token changes. Preserve all original
            # comments and reject rewrites that would erase significant newlines.
            if any(data[x[1]:y[0]].strip(b" \t") for x, y in zip(changed, changed[1:])):
                return None
        elif a < len(spans) and spans[a] is not None:
            begin = end = spans[a][0]
        elif a and spans[a-1] is not None:
            begin = end = spans[a-1][1]
        else:
            return None
        replacement = " ".join(modified[c:d]).encode()
        if not changed and replacement:
            replacement = b" " + replacement + b" "
        edits.append((begin, end, replacement))
    return apply_edits(data, edits) if edits else None
