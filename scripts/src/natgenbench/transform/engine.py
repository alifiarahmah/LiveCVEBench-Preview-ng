"""Apply NatGen transformations to one file and verify the result parses."""

import os
import random
from pathlib import Path

from .edits import comparison_swap, php_local_rename, project_tokens
from .languages import (
    MAX_FILE_BYTES, PARSER, SKIP_DIRS, TRANSFORM_CLASSES, TRANSFORM_NAMES, UNSUPPORTED, detect_language,
)
from .parser import natgen, parses_cleanly, source_parser


def transform_once(language, source, transformer_cls, seed):
    """Build and check one candidate against the original source bytes."""
    import numpy as np

    rng = random.Random(seed)
    data = source.encode()
    root = source_parser(language).parse_code(data)
    name = transformer_cls.__name__
    if language in UNSUPPORTED.get(next((k for k, v in TRANSFORM_CLASSES.items() if v == name), ""), set()):
        return None
    if name == "OperandSwap" and language in {"php", "c", "cpp", "python"}:
        candidate = comparison_swap(language, data, root, rng)
    elif name == "VarRenamer" and language == "php":
        candidate = php_local_rename(data, root, rng)
    else:
        np.random.seed(seed)
        random.seed(seed)
        transformer = transformer_cls(str(PARSER), language)
        rename = name == "VarRenamer"
        tokenize = transformer.tokenizer_function if rename else transformer.final_processor
        original = tokenize(data, root)
        if isinstance(original, tuple):
            original = original[0]
        if rename:
            # The vendor shuffles list(set(names)); sorting first makes the
            # selection independent of the interpreter's randomized hash seed.
            names = sorted(set(transformer.extract_var_names(root, data)))
            rng.shuffle(names)
            mapping = {}
            for i, old in enumerate(names[:(len(names) + 4) // 5]):
                new = f"VAR_{i}"
                if new.encode() not in data:
                    mapping[old] = new
            modified = [word for t in original for word in mapping.get(t, t).split()]
        else:
            try:
                stream, meta = transformer.transform_code(source)
            except Exception:
                return None
            if not meta.get("success"):
                return None
            modified = stream.split()
        candidate = project_tokens(data, root, original, modified, rename=rename)
        if candidate is not None:
            # A deletion or insertion at a token boundary can fuse tokens.
            tokens = tokenize(candidate.encode(), source_parser(language).parse_code(candidate))
            if isinstance(tokens, tuple):
                tokens = tokens[0]
            if [w for token in tokens for w in token.split()] != modified:
                return None
    if candidate is None or candidate == source or not parses_cleanly(language, candidate):
        return None
    if language == "python":
        try:
            compile(candidate, "<natgen>", "exec")
        except SyntaxError:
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
