#!/usr/bin/env python3
"""Build the native NatGen parser with the benchmark's virtual environment."""

import argparse
import os
from pathlib import Path
import shlex
import subprocess
import sys
from tempfile import TemporaryDirectory

sys.path.insert(0, str(Path(__file__).resolve().parent / "src"))

from natgenbench.transform.languages import NATGEN, PARSER, ROOT  # noqa: E402


GRAMMAR_REVISIONS = {
    "typescript": "48a522a14349b179e0e20c0cf8583ad037e0692d",
    "c": "34f4c7e751f4d661be3e23682fe2631d6615141d",
    "c-sharp": "dd5e59721a5f8dae34604060833902b882023aaf",
    "cpp": "a71474021410973b29bfe99440d57bcd750246b1",
    "go": "ff86c7f1734873c8c4874ca4dd95603695686d7a",
    "java": "2b57cd9541f9fd3a89207d054ce8fbe72657c444",
    "javascript": "f1e5a09b8d02f8209a68249c93f0ad647b228e6e",
    "php": "33e30169e6f9bb29845c80afaa62a4a87f23f6d6",
    "python": "4bfdd9033a2225cc95032ce77066b7aeca9e2efc",
    "ruby": "4d9ad3f010fdc47a8433adcf9ae30c8eb8475ae7",
}


def fetch_grammars(directory):
    for grammar, revision in GRAMMAR_REVISIONS.items():
        checkout = directory / grammar
        checkout.mkdir()
        url = f"https://github.com/tree-sitter/tree-sitter-{grammar}.git"
        print(f"Fetching tree-sitter-{grammar}", flush=True)
        subprocess.run(["git", "init", "--quiet"], cwd=checkout, check=True)
        subprocess.run(["git", "fetch", "--quiet", "--no-tags", "--depth=1", url, revision],
                       cwd=checkout, check=True)
        subprocess.run(["git", "checkout", "--quiet", "--detach", "FETCH_HEAD"],
                       cwd=checkout, check=True)


def compile_grammars(grammars, library):
    cc = shlex.split(os.environ.get("CC") or "cc")
    cxx = shlex.split(os.environ.get("CXX") or "c++")
    objects = []
    for grammar in GRAMMAR_REVISIONS:
        src = grammars / grammar / "src"
        if grammar == "typescript":
            src = grammars / grammar / "typescript" / "src"
        sources = [src / "parser.c"]
        for scanner in (src / "scanner.cc", src / "scanner.c"):
            if scanner.is_file():
                sources.append(scanner)
                break
        for source in sources:
            compiler = [*cc, "-std=c99"] if source.suffix == ".c" else cxx
            obj = library.parent / f"{grammar}-{source.stem}.o"
            subprocess.run([*compiler, "-fPIC", "-I", str(src), "-c", str(source),
                            "-o", str(obj)], check=True)
            objects.append(str(obj))

    shared_flag = "-dynamiclib" if sys.platform == "darwin" else "-shared"
    subprocess.run([*cxx, shared_flag, *objects, "-o", str(library)], check=True)


def build_parser(language_class, parser_class):
    if not (NATGEN / "create_tree_sitter_parser.py").is_file():
        subprocess.run(["git", "submodule", "update", "--init", "--depth=1", "--",
                        str(NATGEN.relative_to(ROOT))], cwd=ROOT, check=True)

    PARSER.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(prefix=".build-", dir=PARSER.parent) as directory:
        build_dir = Path(directory)
        grammars = build_dir / "sitter-libs"
        grammars.mkdir()
        fetch_grammars(grammars)

        library = build_dir / PARSER.name
        print("Compiling the NatGen parser", flush=True)
        compile_grammars(grammars, library)

        validator = parser_class()
        for grammar in GRAMMAR_REVISIONS:
            validator.set_language(language_class(str(library), grammar.replace("-", "_")))
        library.replace(PARSER)


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.parse_args()
    try:
        from tree_sitter import Language, Parser
    except ImportError:
        cli.error("Install tree-sitter==0.20.4 in the benchmark virtual environment.")
    if not hasattr(Parser, "set_language"):
        cli.error("Install tree-sitter==0.20.4 in the benchmark virtual environment.")
    try:
        build_parser(Language, Parser)
    except (AttributeError, OSError, ValueError, subprocess.CalledProcessError) as error:
        cli.exit(1, f"NatGen parser setup failed: {error}\n")
    print(f"Built {PARSER}")


if __name__ == "__main__":
    main()
