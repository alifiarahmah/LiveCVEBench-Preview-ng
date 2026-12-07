import json
import os
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from uuid import uuid4

from natgenbench.docker.flatten import flatten_image
from natgenbench.utils.process import ConfigurationNeeded


BASE_IMAGE = os.environ.get("NATGEN_FLATTEN_FIXTURE")
DOCKERFILE = """\
FROM {base}
RUN touch /deleted
RUN rm /deleted && mkdir /payload && echo fixture > /payload/seed && \\
    chmod 640 /payload/seed && chown 123:456 /payload/seed && \\
    ln /payload/seed /payload/hard && ln -s seed /payload/link
ENV SAMPLE="two words"
LABEL fixture.kind="benign"
WORKDIR /payload
USER 123:456
EXPOSE 8080/tcp 5353/udp
VOLUME ["/payload"]
SHELL ["/bin/sh", "-e", "-c"]
HEALTHCHECK --interval=17s --timeout=2s --retries=4 CMD test -r /payload/seed
STOPSIGNAL SIGUSR1
ONBUILD RUN echo child
ENTRYPOINT ["/bin/sh", "-c"]
CMD ["test ! -e /deleted && test -L link && test seed -ef hard && \
test \\"$(stat -c '%u:%g %a' seed)\\" = '123:456 640' && echo \\"$SAMPLE $(cat link)\\""]
"""


def docker(*args, check=True):
    return subprocess.run(["docker", *args], check=check, capture_output=True, text=True, timeout=120)


def inspect(tag):
    return json.loads(docker("image", "inspect", tag).stdout)[0]


@unittest.skipUnless(BASE_IMAGE, "Set NATGEN_FLATTEN_FIXTURE to a local BusyBox image")
class FlattenDockerTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.directory = Path(cls.enterClassContext(TemporaryDirectory()))
        tag = f"natgen-flatten-test:{uuid4().hex}"
        cls.source, cls.target = f"{tag}-source", f"{tag}-target"
        cls.addClassCleanup(docker, "image", "rm", "--no-prune", cls.source, cls.target, check=False)
        (cls.directory / "Dockerfile").write_text(DOCKERFILE.format(base=BASE_IMAGE), encoding="utf-8")
        built = docker("build", "--pull=false", "--tag", cls.source, str(cls.directory), check=False)
        if built.returncode:
            raise RuntimeError(built.stderr)

    def test_preserves_runtime_and_filesystem(self):
        before = inspect(self.source)
        result = flatten_image(self.source, self.target)
        after = inspect(self.target)
        self.assertGreater(len(before["RootFS"]["Layers"]), 1)
        self.assertEqual(after["RootFS"]["Layers"], [result.diff_id])
        self.assertNotIn(result.diff_id, before["RootFS"]["Layers"])
        self.assertEqual(before["Config"], after["Config"])
        self.assertEqual((before["Os"], before["Architecture"]), (after["Os"], after["Architecture"]))
        self.assertEqual(result.volumes, ("/payload",))
        for image in (self.source, self.target):
            runtime = docker("run", "--rm", "--network", "none", image, check=False)
            self.assertEqual(runtime.returncode, 0, runtime.stderr)
            self.assertEqual(runtime.stdout, "two words fixture\n")
        with self.assertRaisesRegex(ConfigurationNeeded, "Target image already exists"):
            flatten_image(self.source, self.target)
        self.assertEqual(inspect(self.source)["Id"], before["Id"])
        self.assertEqual(inspect(self.target)["Id"], result.image_id)

    def test_validation_failure_cleans_up_temporary_tag(self):
        log = self.directory / "failure.log"
        target = self.target + "-failed"
        with patch("natgenbench.docker.flatten._verify", side_effect=ConfigurationNeeded("fixture mismatch")):
            with self.assertRaisesRegex(ConfigurationNeeded, "fixture mismatch"):
                flatten_image(self.source, target, log=log)
        commands = [json.loads(line[2:]) for line in log.read_text().splitlines() if line.startswith("$ ")]
        removed_tag = next(args[-1] for args in commands if args[1:4] == ["image", "rm", "--no-prune"])
        self.assertTrue(removed_tag.startswith("natgen-flatten:"))
        for tag in (removed_tag, target):
            self.assertNotEqual(docker("image", "inspect", tag, check=False).returncode, 0)
        container = next(args[args.index("--name") + 1] for args in commands if args[1] == "create")
        self.assertNotEqual(docker("container", "inspect", container, check=False).returncode, 0)
