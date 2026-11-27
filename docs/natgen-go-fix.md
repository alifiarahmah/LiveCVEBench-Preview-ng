# NatGen Go transformation: known failure and fix

## Symptom

`scripts/natgen_bench.py transform` silently skips every Go file. The manifest
reports `files_transformed: 0` for a tree that clearly contains transformable
`if/else` blocks.

## Cause

NatGen's Go tokenizer (`GoProcessor.get_tokens` in
`tools/NatGen/src/data_preprocessors/language_processors/go_processor.py`)
returns a flat token list with no newline tokens. `BlockSwap.transform_code`
then joins that list with single spaces:

```python
return re.sub("[ \t\n]+", " ", " ".join(tokens)), {...}
```

For Go this produces a single-line file:

```
package m func f ( a int , b int ) int { if a <= b { return 2 } else { return 1 } }
```

Go's grammar requires a newline (or at least a semicolon) after the `package`
clause. tree-sitter-go therefore reports `root_node.has_error == True`, and the
script's re-parse guard rejects the file. The guard is behaving correctly — the
output really is invalid Go.

Verified directly:

```python
p = Parser(); p.set_language(Language(lib, "go"))
p.parse(b"package m func f ( a int , b int ) int { ... }").root_node.has_error  # True
p.parse(b"package m\nfunc f(a int, b int) int { ... }").root_node.has_error     # False
```

## Fix

Post-process Go output before the re-parse check, the same way Python already
gets `PythonProcessor.beautify_python_code`:

1. Insert a newline after the `package <name>` clause.
2. Insert a newline before top-level `func`, `type`, `var`, `const` and `import`
   declarations, so the flattened token stream becomes valid Go again.
3. Leave everything else alone — do not attempt full gofmt-style formatting.

The relevant hook is `transform_once` in
`scripts/src/natgenbench/transform/engine.py`. The vendor token stream is
projected back onto source text by `project_tokens`, which refuses any edit that
would fuse tokens or drop trivia:

```python
candidate = project_tokens(data, root, original, modified)
if candidate is not None:
    # A deletion or insertion at a token boundary can fuse tokens.
    tokens = tokenize(candidate.encode(), source_parser(language).parse_code(candidate))
    if isinstance(tokens, tuple):
        tokens = tokens[0]
    if [w for token in tokens for w in token.split()] != modified:
        return None
```

A `language == "go"` branch belongs beside the `comparison_swap` and
`php_local_rename` special cases at the top of that function, repairing the
flattened stream before it reaches `project_tokens`.

## Why not fix it upstream

The flattening is intentional in NatGen: the token stream is designed for
sequence-model training, not for round-tripping to compilable source. Patching
`tools/NatGen` would diverge from upstream and have to be reapplied on every
re-clone. Keeping the repair in our adapter script keeps the dependency clean.

## Related limitation (C/C++)

`BlockSwap` returns no candidates for C and C++ for a different reason:
`JavaAndCPPProcessor.extract_if_else` (`java_c_processor.py:753`) detects an
else-branch by looking for a child node whose type is the literal string
`"else"`, but tree-sitter-c and tree-sitter-cpp emit a node of type
`else_clause`. The condition `flagx == 1` is therefore never satisfied and the
candidate list stays empty. `OperandSwap` is unaffected and works on C/C++.

This is not fixed here; the script simply falls back to `OperandSwap` for those
languages, which is why C/C++ files still get transformed.
