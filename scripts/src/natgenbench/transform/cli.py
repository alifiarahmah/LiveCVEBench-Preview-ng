"""Command line entry point for transforming a source tree."""

import argparse
import difflib
import json
import shutil
import sys
from pathlib import Path

from .engine import candidate_files, transform_file
from .languages import PARSER


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("source", type=Path, help="Source tree to transform")
    ap.add_argument("--output", type=Path, help="Directory to write transformed tree")
    ap.add_argument("--diff-only", action="store_true", help="Print a unified diff, write nothing")
    ap.add_argument("--seed", type=int, default=0)
    ap.add_argument("--manifest", type=Path, help="Where to write the JSON manifest")
    args = ap.parse_args(argv)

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
    return 0


if __name__ == "__main__":
    sys.exit(main())
