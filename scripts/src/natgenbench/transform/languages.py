"""Language and transform metadata for the vendored NatGen adapter."""

from pathlib import Path


ROOT = Path(__file__).resolve().parents[4]
NATGEN = ROOT / "tools" / "NatGen"
PARSER = ROOT / "tools" / "natgen-parser" / "languages.so"

LANGUAGE_BY_EXT = {
    ".java": "java",
    ".php": "php",
    ".py": "python",
    ".js": "javascript",
    ".mjs": "javascript",
    ".cjs": "javascript",
    ".ts": "typescript",
    ".jsx": "javascript",
    ".c": "c",
    ".h": "c",
    ".cpp": "cpp",
    ".cc": "cpp",
    ".cxx": "cpp",
    ".hpp": "cpp",
    ".go": "go",
    ".rb": "ruby",
}

TRANSFORM_CLASSES = {
    "block_swap": "BlockSwap",
    "operand_swap": "OperandSwap",
    "for_while": "ForWhileTransformer",
    "confusion_remove": "ConfusionRemover",
    "dead_code_insert": "DeadCodeInserter",
}
TRANSFORM_NAMES = tuple(TRANSFORM_CLASSES)

SKIP_DIRS = {
    ".git", "node_modules", "vendor", "third_party", "test", "tests",
    "__pycache__", ".venv", "venv", "dist", "build", "target",
    "bower_components",
}

MAX_FILE_BYTES = 400_000
MAX_AFFECTED_FILE_BYTES = 8 * 1024 * 1024
STRUCTURAL_TOKENS = {"NEWLINE", "INDENT", "DEDENT"}


def detect_language(path):
    return LANGUAGE_BY_EXT.get(path.suffix.lower())
