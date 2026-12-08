"""Apply deterministic source edits and verify the resulting program syntax."""

import os
import random
from hashlib import sha256
from pathlib import Path

from .edits import apply_edits, c_macro_names, comparison_sites
from .languages import MAX_FILE_BYTES, SKIP_DIRS, TRANSFORM_CLASSES, TRANSFORM_NAMES, detect_language
from .parser import nodes, parse_source
from .rewrites import branch_swaps, dead_blocks, loop_conversions, simplify_conditionals


def parse_errors(root):
    errors = []
    pending = [root]
    while pending:
        node = pending.pop()
        if node.type == "ERROR" or node.is_missing:
            errors.append((node.type, node.start_byte, node.end_byte))
        pending.extend(child for child in reversed(node.children) if child.has_error or child.is_missing)
    return errors


def shifted_errors(errors, edits):
    def offset(pos):
        return pos + sum(len(value) - (end - start) for start, end, value in edits if end <= pos)
    return [(kind, offset(start), offset(end)) for kind, start, end in errors]


def rewrite_scopes(language, root, data):
    if not root.has_error:
        return [root]
    if language == "c" and any(n.type == "preproc_include" for n in root.named_children):
        return [node for node in root.named_children if node.type == "function_definition" and not node.has_error]
    if language == "php":
        errors = parse_errors(root)
        if errors and all(kind == "ERROR" and data[start:end] == b"self." for kind, start, end in errors):
            return [node for node in nodes(root) if node.type == "method_declaration" and not node.has_error]
    return []


def sites(name, language, data, root, macros):
    if name == "operand_swap":
        return comparison_sites(language, data, root, macros)
    if name == "dead_code_insert":
        return dead_blocks(language, data, root)
    if name == "block_swap":
        return branch_swaps(language, root)
    if name == "for_while":
        return loop_conversions(language, data, root)
    if name == "confusion_remove":
        return simplify_conditionals(language, data, root)
    raise ValueError(f"Unknown transformation: {name}")


def attempt(name, language, data, root, seed):
    scopes = rewrite_scopes(language, root, data)
    if not scopes:
        return None, root, "parse_error"
    macros = c_macro_names(data) if name == "operand_swap" and language in {"c", "cpp"} else set()
    candidates = [edit for scope in scopes for edit in sites(name, language, data, scope, macros)]
    random.Random(seed).shuffle(candidates)
    errors = parse_errors(root) if root.has_error else []
    reason = "no_eligible_site"
    for edit in candidates:
        candidate = apply_edits(data, edit)
        if candidate is None:
            reason = "projection_rejected"
            continue
        if candidate.encode() == data:
            continue
        parsed = parse_source(language, candidate.encode())
        if parsed.has_error and parse_errors(parsed) != shifted_errors(errors, edit):
            reason = "validation_rejected"
            continue
        if language == "python":
            try:
                compile(candidate, "<natgen>", "exec")
            except (SyntaxError, ValueError):
                reason = "validation_rejected"
                continue
        return candidate, parsed, "applied"
    return None, root, reason


def transform_once(language, source, transformer_cls, seed):
    name = next((name for name, cls in TRANSFORM_CLASSES.items() if cls == transformer_cls.__name__), None)
    if name is None:
        return None
    data = source.encode()
    root = parse_source(language, data)
    return attempt(name, language, data, root, seed)[0]


def transform_file(path, language, seed, transformations=TRANSFORM_NAMES):
    transformed, record, _ = transform_file_with_reason(path, language, seed, transformations)
    return transformed, record


def transform_file_with_reason(path, language, seed, transformations, *, attempts=None):
    if attempts is None:
        attempts = {}
    data = path.read_bytes()
    try:
        original = data.decode("utf-8")
    except UnicodeDecodeError:
        attempts.update(dict.fromkeys(transformations, "invalid_utf8"))
        return None, None, "invalid_utf8"
    root = parse_source(language, data)
    parse_scope = "clean_functions" if root.has_error else "file"
    current = original
    applied = []
    for name in transformations:
        candidate, root, attempts[name] = attempt(name, language, data, root, seed)
        if candidate is not None:
            current = candidate
            data = current.encode()
            applied.append(name)
    if current == original:
        reason = next((r for r in attempts.values() if r != "no_eligible_site"), "no_applicable_edit")
        return None, None, reason
    record = {
        "file": str(path), "language": language, "transformations": applied, "seed": seed,
        "parse_scope": parse_scope, "source_sha256": sha256(original.encode()).hexdigest(),
        "transformed_sha256": sha256(data).hexdigest(),
    }
    return current, record, None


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
