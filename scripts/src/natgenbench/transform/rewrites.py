"""NatGen rewrite sites expressed in original source byte offsets."""

from .parser import nodes


BRACED = {"block", "compound_statement", "statement_block"}
PAREN_LANGUAGES = {"c", "cpp", "java", "javascript", "typescript", "php"}


def replace(node, value):
    return node.start_byte, node.end_byte, value


def branch_swaps(language, root):
    for node in nodes(root):
        if language == "ruby" and node.type in {"if", "unless"}:
            left = node.child_by_field_name("consequence")
            right = node.child_by_field_name("alternative")
            if left and right and right.type == "else" and len(left.named_children) == len(right.named_children) == 1:
                first, last = left.named_children[0], right.named_children[0]
                yield [replace(node.children[0], b"unless" if node.type == "if" else b"if"),
                       replace(first, last.text), replace(last, first.text)]
            continue
        if node.type != "if_statement":
            continue
        condition = node.child_by_field_name("condition")
        left = node.child_by_field_name("consequence") or node.child_by_field_name("body")
        right = node.child_by_field_name("alternative")
        if right and right.type == "else_clause":
            right = right.named_children[-1]
        if not all((condition, left, right)) or left.type not in BRACED or right.type != left.type:
            continue
        if language == "python":
            if left.start_point[1] != right.start_point[1]:
                continue
            negate = b"not (" + condition.text + b")"
        elif language == "go":
            negate = b"!(" + condition.text + b")"
        elif language in PAREN_LANGUAGES and language != "cpp":
            negate = b"(!" + condition.text + b")"
        else:
            continue
        yield [replace(condition, negate), replace(left, right.text), replace(right, left.text)]


def empty_for_separators(node):
    header = [child for child in node.children if child.type != "comment"]
    if len(header) == 7 and header[1].type == "(" and header[2].type == header[4].type == ";":
        return header[2], header[4]
    if len(header) == 6 and header[2].type == "empty_statement" and header[3].type == "expression_statement":
        if header[3].children[-1].type == ";":
            return header[2], header[3].children[-1]
    return None


def python_single_iteration(node, data):
    target = node.child_by_field_name("left")
    values = node.child_by_field_name("right")
    body = node.child_by_field_name("body")
    if not target or target.type != "identifier" or not values or values.type not in {"list", "tuple"}:
        return None
    if len(values.named_children) != 1 or values.named_children[0].type not in {"integer", "true", "false", "none"}:
        return None
    if node.child_by_field_name("alternative") or any(n.type in {"comment", "continue_statement"} for n in nodes(node)):
        return None
    if not body or node.start_point[0] == body.start_point[0]:
        return None
    indent = data[data.rfind(b"\n", 0, body.start_byte) + 1:body.start_byte]
    newline = b"\r\n" if b"\r\n" in data[node.start_byte:body.start_byte] else b"\n"
    assignment = target.text + b" = " + values.named_children[0].text
    return [(node.start_byte, values.end_byte, b"while True"),
            (body.start_byte, body.start_byte, assignment + newline + indent),
            (body.end_byte, body.end_byte, newline + indent + b"break")]


def loop_conversions(language, data, root):
    for node in nodes(root):
        body = node.child_by_field_name("body")
        if language == "python" and node.type == "for_statement":
            edit = python_single_iteration(node, data)
            if edit:
                yield edit
            continue
        if language == "php" and node.type == "for_statement":
            body = node.named_children[-1]
        if not body or body.type not in BRACED:
            continue
        if language in PAREN_LANGUAGES and node.type == "while_statement":
            condition = node.child_by_field_name("condition")
            if condition and condition.children and condition.children[0].type == "(" and condition.children[-1].type == ")":
                yield [replace(node.children[0], b"for"),
                       (condition.start_byte + 1, condition.start_byte + 1, b"; "),
                       (condition.end_byte - 1, condition.end_byte - 1, b";")]
        elif language in PAREN_LANGUAGES and node.type == "for_statement":
            separators = empty_for_separators(node)
            if separators:
                yield [replace(node.children[0], b"while"), *(replace(s, b"") for s in separators)]
        elif language == "go" and node.type == "for_statement":
            terms = [child for child in node.named_children if child != body and child.type != "comment"]
            if len(terms) == 1 and terms[0].type == "for_clause":
                clause = terms[0].children
                if len(clause) == 3 and clause[0].type == clause[-1].type == ";":
                    yield [replace(clause[0], b""), replace(clause[-1], b"")]
            elif len(terms) == 1 and terms[0].type not in {"for_clause", "range_clause"}:
                term = terms[0]
                yield [(term.start_byte, term.start_byte, b"; "), (term.end_byte, term.end_byte, b";")]


def simplify_conditionals(language, data, root):
    for node in nodes(root):
        if node.type != "return_statement" or len(node.named_children) != 1:
            continue
        value = node.named_children[0]
        if value.type not in {"ternary_expression", "conditional_expression"}:
            continue
        if language == "python" and len(value.named_children) == 3:
            yes, condition, no = value.named_children
            indent = data[data.rfind(b"\n", 0, node.start_byte) + 1:node.start_byte]
            if indent.strip() or any(child.type == "comment" for child in value.children):
                continue
            newline = b"\r\n" if b"\r\n" in data else b"\n"
            yield [replace(node, b"if " + condition.text + b": return " + yes.text
                           + newline + indent + b"return " + no.text)]
            continue
        condition = value.child_by_field_name("condition")
        yes = value.child_by_field_name("consequence") or value.child_by_field_name("body")
        no = value.child_by_field_name("alternative")
        if not all((condition, yes, no)) or any(c.type == "comment" for c in node.children + value.children):
            continue
        if language in {"java", "c"}:
            if yes.type != no.type or yes.text not in {b"1", b"0"} or no.text not in {b"1", b"0"}:
                continue
        elif language not in {"javascript", "typescript", "php"}:
            continue
        yield [replace(node, b"{ if (" + condition.text + b") { return " + yes.text
                       + b"; } else { return " + no.text + b"; } }")]


def dead_blocks(language, data, root):
    newline = b"\r\n" if b"\r\n" in data else b"\n"
    for node in nodes(root):
        if language == "ruby" and node.parent and node.parent.type == "body_statement":
            if node.type in {"return", "call", "if", "assignment"}:
                yield [(node.start_byte, node.start_byte, b"if false then nil end; ")]
            continue
        if node.type not in {"return_statement", "if_statement", "while_statement", "for_statement",
                             "expression_statement", "echo_statement", "throw_statement", "raise_statement"}:
            continue
        parent = node.parent
        if not parent or (parent.type not in BRACED and not (language == "php" and parent.type == "program")):
            continue
        if node.type == "expression_statement" and node.named_children and node.named_children[0].type in {
            "string", "string_literal", "concatenated_string"
        }:
            continue
        start = node.start_byte
        indent = data[data.rfind(b"\n", 0, start) + 1:start]
        if language == "python":
            if indent.strip() or parent.start_point[0] == parent.parent.start_point[0]:
                continue
            snippet = b"if False: pass"
        elif language == "go":
            snippet = b"if 0 != 0 {};"
        elif language in PAREN_LANGUAGES:
            snippet = b"if (0) {}" if language in {"c", "cpp", "php"} else b"if (false) {}"
        else:
            continue
        suffix = b" " if indent.strip() else newline + indent
        yield [(start, start, snippet + suffix)]
