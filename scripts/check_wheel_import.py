"""Import every module from the built wheels, outside the source tree.

    python3 scripts/check_wheel_import.py

Builds both Python packages with the running interpreter (needs ``build``),
installs the wheels into a fresh environment and imports each module from a
temporary directory, so only what the wheels ship can satisfy the imports.
The installs download dependencies from the package index.
"""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]

IMPORT_ALL = """
import importlib, pkgutil, sys
for name in sys.argv[1:]:
    package = importlib.import_module(name)
    if 'site-packages' not in package.__file__:
        raise SystemExit(f'not the installed wheel: {package.__file__}')
    for module in pkgutil.walk_packages(package.__path__, name + '.'):
        importlib.import_module(module.name)
        print('imported', module.name)
"""


def main() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        work = Path(tmp)

        def run(*argv: str | Path) -> None:
            subprocess.run([str(arg) for arg in argv], cwd=work, check=True)

        wheels = []
        for name in ("livekit-plugins-lingospeak", "pipecat-lingospeak"):
            out = work / "dist" / name
            run(
                sys.executable,
                "-m",
                "build",
                "--wheel",
                "--outdir",
                out,
                REPO_ROOT / "python" / name,
            )
            wheels.append(next(out.glob("*.whl")))

        run(sys.executable, "-m", "venv", work / "venv")
        python = work / "venv" / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
        # LiveKit goes first so a Pipecat dependency conflict cannot hide its result.
        for wheel, package in zip(wheels, ("livekit.plugins.lingospeak", "lingospeak_pipecat")):
            run(python, "-m", "pip", "install", "--quiet", wheel)
            run(python, "-I", "-c", IMPORT_ALL, package)
        run(python, "-m", "pip", "check")


if __name__ == "__main__":
    main()
