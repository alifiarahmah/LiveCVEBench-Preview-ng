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
    "var_rename": "VarRenamer",
}
TRANSFORM_NAMES = tuple(TRANSFORM_CLASSES)

# Languages where a transformer is known not to produce usable output.
UNSUPPORTED = {
    "for_while": {"go", "ruby", "php", "c", "cpp"},
    "block_swap": {"c", "cpp", "php"},
    "var_rename": {"c", "cpp"},
}

SKIP_DIRS = {
    ".git", "node_modules", "vendor", "third_party", "test", "tests",
    "__pycache__", ".venv", "venv", "dist", "build", "target",
    "bower_components",
}

MAX_FILE_BYTES = 400_000
STRUCTURAL_TOKENS = {"NEWLINE", "INDENT", "DEDENT"}


def detect_language(path):
    return LANGUAGE_BY_EXT.get(path.suffix.lower())
