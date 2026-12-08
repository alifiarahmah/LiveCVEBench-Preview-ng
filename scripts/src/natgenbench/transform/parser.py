"""Load the vendored NatGen package and its tree-sitter parser."""

import sys
from functools import cache
from pathlib import Path

from .languages import NATGEN, PARSER


@cache
def natgen():
    if not (NATGEN / "src" / "data_preprocessors").is_dir():
        raise ImportError(f"NatGen sources are missing from {NATGEN}")
    # NatGen imports its own modules using the top-level `src` package.
    sys.path.insert(0, str(NATGEN))
    from src.data_preprocessors import transformations

    if not Path(transformations.__file__).resolve().is_relative_to(NATGEN.resolve()):
        raise ImportError(f"Expected NatGen transformations from {NATGEN}")
    return transformations


@cache
def source_parser(language):
    return natgen().TransformationBase(str(PARSER), language)


def parse_source(language, data):
    root = source_parser(language).parse_code(data)
    if language != "c" or not root.has_error:
        return root
    includes = (n.child_by_field_name("path") for n in root.named_children if n.type == "preproc_include")
    if not any(path and path.text == b"<iso646.h>" for path in includes):
        return root
    alternative = source_parser("cpp").parse_code(data)
    if alternative.has_error:
        return root
    operators = {b"and": b"&&", b"or": b"||", b"not": b"!", b"not_eq": b"!=", b"bitand": b"&",
                 b"bitor": b"|", b"xor": b"^", b"compl": b"~", b"and_eq": b"&=", b"or_eq": b"|=", b"xor_eq": b"^="}
    view = bytearray(data)
    for node in nodes(alternative):
        if not node.child_count and node.type.encode() in operators:
            word = node.text
            if word in operators:
                view[node.start_byte:node.end_byte] = operators[word].ljust(len(word))
    if source_parser("c").parse_code(bytes(view)).has_error:
        return root
    return alternative


def parses_cleanly(language, source):
    return not parse_source(language, source.encode() if isinstance(source, str) else source).has_error


def nodes(root):
    pending = [root]
    while pending:
        node = pending.pop()
        yield node
        pending.extend(reversed(node.children))
