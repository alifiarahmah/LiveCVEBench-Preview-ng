from pathlib import Path
import shutil
import subprocess
from tempfile import TemporaryDirectory
import unittest

from natgenbench.transform.engine import transform_file_with_reason
from natgenbench.transform.languages import TRANSFORM_NAMES, detect_language
from natgenbench.transform.parser import parses_cleanly


class RewriteTests(unittest.TestCase):
    def rewrite(self, filename, source, families=TRANSFORM_NAMES):
        with TemporaryDirectory() as tmp:
            path = Path(tmp, filename)
            path.write_bytes(source.encode())
            attempts = {}
            changed, record, reason = transform_file_with_reason(
                path, detect_language(path), 0, families, attempts=attempts,
            )
        self.assertEqual(list(attempts), list(families))
        return changed, attempts

    def test_all_five_families_on_executable_c(self):
        source = """int main(void) {
    int n = 0;
    while (n < 3) { ++n; if (n == 2) { continue; } }
    if (n == 3) { n = 1; } else { n = 0; }
    return n ? 0 : 1;
}
"""
        changed, attempts = self.rewrite("program.c", source)
        self.assertEqual(set(attempts.values()), {"applied"})
        self.assertEqual((changed, attempts), self.rewrite("program.c", source))
        compiler = shutil.which("cc")
        if compiler:
            with TemporaryDirectory() as tmp:
                binary = Path(tmp, "program")
                for code in [source, changed]:
                    subprocess.run([compiler, "-x", "c", "-", "-o", binary], input=code.encode(), check=True)
                    subprocess.run([binary], check=True)

    def test_go_keeps_package_newline_and_comments(self):
        source = "package foo\n\n// limit\nfunc ok(a int) bool { return a < 3 }\n"
        changed, _ = self.rewrite("src.go", source, ["operand_swap"])
        self.assertEqual(changed, source.replace("a < 3", "3 > a"))

    def test_typescript_and_javascript_modules(self):
        for extension, annotation in [("ts", ": number"), ("mjs", ""), ("cjs", "")]:
            with self.subTest(extension=extension):
                source = f"function f(x{annotation}) {{ 'use strict'; return x ? 1 : 2; }}"
                changed, attempts = self.rewrite("example." + extension, source)
                self.assertIn("'use strict';", changed)
                self.assertEqual(attempts["confusion_remove"], "applied")
                self.assertTrue(parses_cleanly(detect_language(Path("x." + extension)), changed))

    def test_short_circuit_and_python_docstring(self):
        source = """def choose(x, log):
    'keep this docstring'
    if x and log.append(x):
        return 1
    else:
        return 2
"""
        changed, _ = self.rewrite("example.py", source)
        traces = []
        for code in (source, changed):
            ns = {}
            exec(compile(code, "<test>", "exec"), ns)
            log = []
            traces.append(([ns["choose"](x, log) for x in (0, 1)], log, ns["choose"].__doc__))
        self.assertEqual(*traces)
        php = "<?php function f($x) { if ($x && called()) { return 1; } else { return 2; } }"
        changed, _ = self.rewrite("example.php", php)
        self.assertIn("$x && called()", changed)
        self.assertEqual(changed.count("called()"), 1)

    def test_declarations_and_unsafe_sites(self):
        changed, attempts = self.rewrite("shape.ts", "export interface Shape { width: number }")
        self.assertIsNone(changed)
        self.assertEqual(set(attempts.values()), {"no_eligible_site"})
        changed, _ = self.rewrite("t.py", "def f(a, b): return a < b\n", ["operand_swap"])
        self.assertIsNone(changed)

    def test_preprocessor_errors_are_confined(self):
        source = '#include "ops.h"\nint first(int a){return a and a;}\nint second(int n){return n < 2;}\n'
        changed, _ = self.rewrite("example.c", source, ["operand_swap"])
        self.assertEqual(changed, source.replace("n < 2", "2 > n"))
        changed, attempts = self.rewrite("example.c", "int bad( { return 1;")
        self.assertIsNone(changed)
        self.assertEqual(set(attempts.values()), {"parse_error"})

    def test_loop_keeps_updates_and_continue(self):
        for initial, expected in [("while (x)", "for (; x;)"), ("for (;x;)", "while (x)")]:
            source = f"function f(x) {{ {initial} {{ --x; continue; }} }}"
            changed, _ = self.rewrite("example.js", source, ["for_while"])
            self.assertEqual(changed, source.replace(initial, expected))
        source = "function f() { for (let i=0; i<5; ++i) { continue; } }"
        changed, _ = self.rewrite("example.js", source, ["for_while"])
        self.assertIsNone(changed)
