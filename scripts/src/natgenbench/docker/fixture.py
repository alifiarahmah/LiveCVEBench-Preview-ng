"""Validate the bundled inventory fixture without starting either container."""

import ast
from pathlib import Path
import sys
from tempfile import TemporaryDirectory

from ..utils.docker import managed_container
from ..utils.process import CommandFailed, ConfigurationNeeded, command


def check_fixture_source(path):
    if path.is_symlink() or not path.is_file() or path.stat().st_size > 4096:
        raise ValueError("Expected a small regular inventory.py in the fixture image")
    tree = ast.parse(path.read_bytes())
    # Only the bundled fixture's comparison may run on the host.
    match tree.body:
        case [ast.FunctionDef(
            name="has_room", decorator_list=[], returns=None,
            args=ast.arguments(posonlyargs=[], args=[ast.arg(arg=first, annotation=None),
                                                   ast.arg(arg=second, annotation=None)],
                               vararg=None, kwonlyargs=[], kwarg=None, defaults=[]),
            body=[ast.Return(value=ast.Compare(
                left=ast.Name(id=left), ops=[op], comparators=[ast.Name(id=right)],
            ))],
        ) as function]:
            if (
                not getattr(function, "type_params", ())
                and {left, right} == {first, second}
                and isinstance(op, (ast.Lt, ast.LtE, ast.Gt, ast.GtE))
            ):
                return
    raise ValueError("Expected inventory.py to contain only the fixture comparison")


def validate_fixture_images(task, transformed_image, smoke, log):
    """Check the bundled Python fixture without starting either container."""
    if len(smoke) != 3 or smoke[1] != "-c":
        raise ConfigurationNeeded("The inventory fixture requires a Python -c smoke check")

    def docker(*words, timeout=60):
        return command(["docker", *words], log, timeout)

    outputs = []
    for stage, image in (("baseline", task.baseline_image), ("transformed", transformed_image)):
        try:
            with TemporaryDirectory(prefix="natgen-inventory-") as staging:
                source = Path(staging) / "inventory.py"
                with managed_container(docker, image) as container:
                    docker("cp", f"{container}:/app/inventory.py", str(source))
                check_fixture_source(source)
                # The fixture is a standalone module. Ignore the caller's
                # Python search paths and load only the copied module.
                script = "import sys; sys.path.insert(0, sys.argv.pop(1)); " + smoke[2]
                outputs.append(command(
                    [sys.executable, "-I", "-S", "-B", "-c", script, staging], log, 60,
                ))
        except (CommandFailed, OSError, SyntaxError, ValueError) as error:
            return {"status": "validation-failed", "reason": f"{stage} fixture smoke: {error}"}
    if outputs[0] != outputs[1]:
        return {"status": "validation-failed", "reason": "Fixture smoke stdout differs between images"}
    return {"status": "validated"}
