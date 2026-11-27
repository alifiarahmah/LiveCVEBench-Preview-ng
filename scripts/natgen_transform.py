#!/usr/bin/env python3
"""Apply the vendored NatGen transformations to a source tree.

NatGen produces token streams for model training. This adapter projects those
changes back onto source text and checks that the result parses.

Usage:
    python scripts/natgen_transform.py <source-dir> --output <dir> [--seed N]
    python scripts/natgen_transform.py <source-dir> --diff-only
"""
import argparse
import difflib
import json
import os
import random
import re
import shutil
import sys
from functools import cache
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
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
    "for_while": {"go", "ruby"},
    "block_swap": {"c", "cpp"},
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


def token_spans(source, tokens):
    """Recover character offsets for the tokens supplied by NatGen."""
    spans = []
    pos = 0
    for token in tokens:
        if token in STRUCTURAL_TOKENS:
            spans.append((pos, pos))
            continue
        found = source.find(token, pos)
        if found < 0:
            return None
        pos = found + len(token)
        spans.extend((found + part.start(), found + part.end()) for part in re.finditer(r"\S+", token))
    return spans


def restore_source(source, original_tokens, transformed_tokens):
    """Replace the changed token range while retaining surrounding source."""
    # NatGen's training stream splits on whitespace, even inside a single
    # tokenizer token such as a string literal. Align both streams the same way.
    original_words = [word for token in original_tokens for word in token.split()]
    matcher = difflib.SequenceMatcher(a=original_words, b=transformed_tokens, autojunk=False)
    changes = [change for change in matcher.get_opcodes() if change[0] != "equal"]
    if not changes:
        return None
    spans = token_spans(source, original_tokens)
    if spans is None:
        return None

    _, start, _, new_start, _ = changes[0]
    _, _, end, _, new_end = changes[-1]
    begin = spans[start][0] if start < len(spans) else len(source)
    finish = spans[end - 1][1] if end > start else begin
    replacement = " ".join(transformed_tokens[new_start:new_end])
    if start == end and replacement:
        replacement = replacement + " " if start < len(spans) else " " + replacement
    return source[:begin] + replacement + source[finish:]


def transform_once(language, source, transformer_cls, seed):
    """Apply one transformer. Returns new source, or None if it did not apply."""
    import numpy as np

    np.random.seed(seed)
    random.seed(seed)
    try:
        transformer = transformer_cls(str(PARSER), language)
        token_stream, meta = transformer.transform_code(source)
    except Exception:
        return None
    if not meta.get("success"):
        return None

    if isinstance(transformer, natgen().VarRenamer):
        tokenize = transformer.tokenizer_function
    else:
        tokenize = transformer.final_processor
    original_tokens = tokenize(source.encode(), transformer.parse_code(source))
    if isinstance(original_tokens, tuple):
        original_tokens, _ = original_tokens
    candidate = restore_source(source, original_tokens, token_stream.split())
    if candidate is None or candidate == source:
        return None

    if language == "python":
        try:
            compile(candidate, "<natgen>", "exec")
        except SyntaxError:
            return None
    if not parses_cleanly(language, candidate):
        return None
    return candidate


def transform_file(path, language, seed, transformations=TRANSFORM_NAMES):
    """Return (transformed_source, record) or (None, None)."""
    transformed, record, _ = transform_file_with_reason(path, language, seed, transformations)
    return transformed, record


def transform_file_with_reason(path, language, seed, transformations):
    """Return the edit and its record, or the reason the file was left alone."""
    try:
        original = path.read_bytes().decode("utf-8")
    except UnicodeDecodeError:
        return None, None, "invalid_utf8"
    if not parses_cleanly(language, original):
        return None, None, "parse_error"

    applied = []
    current = original
    for name in transformations:
        if language in UNSUPPORTED.get(name, set()):
            continue
        transformer_cls = getattr(natgen(), TRANSFORM_CLASSES[name])
        candidate = transform_once(language, current, transformer_cls, seed)
        if candidate is None:
            continue
        current = candidate
        applied.append(name)

    if not applied or current == original:
        return None, None, "no_applicable_edit"

    return current, {
        "file": str(path),
        "language": language,
        "transformations": applied,
        "seed": seed,
    }, None


def candidate_files(root):
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if d not in SKIP_DIRS)
        for name in sorted(filenames):
            path = Path(dirpath) / name
            language = detect_language(path)
            if not language:
                continue
            try:
                if path.is_symlink() or not path.is_file() or path.stat().st_size > MAX_FILE_BYTES:
                    continue
            except OSError:
                continue
            yield path, language


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("source", type=Path, help="Source tree to transform")
    ap.add_argument("--output", type=Path, help="Directory to write transformed tree")
    ap.add_argument("--diff-only", action="store_true", help="Print a unified diff, write nothing")
    ap.add_argument("--seed", type=int, default=0)
    ap.add_argument("--manifest", type=Path, help="Where to write the JSON manifest")
    args = ap.parse_args()

    if not args.source.is_dir():
        sys.exit(f"Not a directory: {args.source}")
    if not PARSER.exists():
        sys.exit(f"Parser library missing: {PARSER}")
    if not args.diff_only and args.output is None:
        sys.exit("--output is required unless --diff-only is given")

    records = []
    for path, language in candidate_files(args.source):
        transformed, record = transform_file(path, language, args.seed)
        if transformed is None:
            continue
        records.append(record)
        rel = path.relative_to(args.source)
        if args.diff_only:
            original = path.read_bytes().decode("utf-8").splitlines(keepends=True)
            sys.stdout.writelines(
                difflib.unified_diff(
                    original,
                    transformed.splitlines(keepends=True),
                    fromfile=f"a/{rel}",
                    tofile=f"b/{rel}",
                )
            )
        else:
            dest = args.output / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(transformed.encode("utf-8"))
            shutil.copymode(path, dest)

    manifest = {
        "source": str(args.source),
        "seed": args.seed,
        "files_transformed": len(records),
        "files": records,
    }
    if args.manifest:
        args.manifest.parent.mkdir(parents=True, exist_ok=True)
        args.manifest.write_text(json.dumps(manifest, indent=2) + "\n")

    languages = len({r["language"] for r in records})
    print(
        f"transformed {len(records)} file(s) across {languages} language(s)",
        file=sys.stderr,
    )


if __name__ == "__main__":
    main()
