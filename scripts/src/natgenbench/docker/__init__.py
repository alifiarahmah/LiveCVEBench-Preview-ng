"""Docker image preparation for benchmark tasks.

Import the submodules directly (``src.docker.compose``, ``src.docker.images``,
``src.docker.profiles``, ``src.docker.process``) so that ``src.tasks`` can use
``src.docker.profiles`` without a package-level import cycle.
"""
