"""Byte-offset edit construction for the NatGen adapter."""

import difflib
import re

from .languages import STRUCTURAL_TOKENS
from .parser import nodes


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


def comparison_swap(language, data, root, rng):
    operators = {b"<": b">", b">": b"<", b"<=": b">=", b">=": b"<=",
                 b"==": b"==", b"!=": b"!=", b"===": b"===", b"!==": b"!=="}
    simple = {"integer", "float", "number_literal", "identifier", "variable_name"}
    macros = c_macro_names(data) if language in {"c", "cpp"} else set()
    choices = []
    for node in nodes(root):
        if node.type not in {"binary_expression", "comparison_operator"}:
            continue
        children = [child for child in node.children if child.type != "comment"]
        if len(children) != 3:
            continue
        left, op, right = children
        if left.type not in simple or right.type not in simple or op.text not in operators:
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
        choices.append([(left.start_byte, left.end_byte, right.text),
                        (op.start_byte, op.end_byte, operators[op.text]),
                        (right.start_byte, right.end_byte, left.text)])
    return apply_edits(data, rng.choice(choices)) if choices else None


def c_macro_names(data):
    return set(re.findall(rb"^[ \t]*#[ \t]*define[ \t]+([A-Za-z_]\w*)", data, re.MULTILINE))


def php_local_rename(data, root, rng):
    # Prove locality only in simple functions. Calls, variable variables, references,
    # closures, includes, reflection and symbol-table access are outside this subset.
    allowed = {"compound_statement", "expression_statement", "assignment_expression",
               "variable_name", "name", "return_statement", "echo_statement", "integer",
               "float", "boolean", "null", "binary_expression", "parenthesized_expression",
               "if_statement", "else_clause", "comment"}
    reserved = {b"$this", b"$GLOBALS", b"$argc", b"$argv", b"$http_response_header",
                b"$php_errormsg", b"$HTTP_RAW_POST_DATA"}
    choices = []
    for fn in nodes(root):
        if fn.type not in {"function_definition", "method_declaration"}:
            continue
        body = fn.child_by_field_name("body")
        params = fn.child_by_field_name("parameters")
        if body is None or params is None:
            continue
        locals_ = {}
        assigned = set()
        parameters = {n.text for n in nodes(params) if n.type == "variable_name"}
        for n in nodes(body):
            if n.is_named and n.type not in allowed:
                break
            if n.type == "variable_name":
                name = n.text
                if (name in parameters or name in reserved or name.startswith(b"$_")
                        or not re.fullmatch(rb"\$[A-Za-z_]\w*", name)):
                    continue
                locals_.setdefault(name, []).append(n)
                if n.parent.type == "assignment_expression" and n == n.parent.child_by_field_name("left"):
                    assigned.add(name)
        else:
            choices.extend(locals_[name] for name in sorted(assigned))
    if not choices:
        return None
    i = 0
    while (replacement := f"$VAR_{i}".encode()) in data:
        i += 1
    return apply_edits(data, [(n.start_byte, n.end_byte, replacement) for n in rng.choice(choices)])


def project_tokens(data, root, original, modified, *, rename=False):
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
        if not raw:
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
    if rename:
        if len(words) != len(modified):
            return None
        for word, replacement, span in zip(words, modified, spans):
            if word != replacement:
                if span is None:
                    return None
                edits.append((*span, replacement.encode()))
        return apply_edits(data, edits) if edits else None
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
