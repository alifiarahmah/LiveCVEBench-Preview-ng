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


def parses_cleanly(language, source):
    return not source_parser(language).parse_code(source).has_error


def nodes(root):
    pending = [root]
    while pending:
        node = pending.pop()
        yield node
        pending.extend(reversed(node.children))
