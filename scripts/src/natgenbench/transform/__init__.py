"""Vendored NatGen transformations projected back onto source text."""

from .engine import candidate_files, transform_file, transform_file_with_reason, transform_once
from .languages import (
    MAX_FILE_BYTES, PARSER, SKIP_DIRS, TRANSFORM_CLASSES, TRANSFORM_NAMES, UNSUPPORTED, detect_language,
)
from .parser import natgen, nodes, parses_cleanly, source_parser

__all__ = [
    "MAX_FILE_BYTES", "PARSER", "SKIP_DIRS", "TRANSFORM_CLASSES", "TRANSFORM_NAMES", "UNSUPPORTED",
    "candidate_files", "detect_language", "natgen", "nodes", "parses_cleanly", "source_parser",
    "transform_file", "transform_file_with_reason", "transform_once",
]
