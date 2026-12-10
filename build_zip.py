"""Build a ready-to-upload deployment zip for the Linux / Python 3.11 Function App.

    python build_zip.py            # writes relay-backend-deploy.zip

Dependencies are downloaded as Linux (manylinux, CPython 3.11) wheels into .python_packages, so the
zip does not depend on the Python version or operating system of the machine that builds it.
"""
from __future__ import annotations

import shutil
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent
OUT = ROOT / "relay-backend-deploy.zip"
APP_FILES = ["app.py", "users.py", "function_app.py", "host.json", "requirements.txt"]


def main() -> int:
    with tempfile.TemporaryDirectory() as tmp:
        site = Path(tmp) / ".python_packages" / "lib" / "site-packages"
        requirements = [
            line.strip() for line in (ROOT / "requirements.txt").read_text().splitlines()
            if line.strip() and not line.startswith(("#", "-"))
        ]
        pure = [r for r in requirements if r.lower().startswith("mysql-connector-python")]
        rest = [r for r in requirements if r not in pure]
        base = [sys.executable, "-m", "pip", "install", "--quiet", "--disable-pip-version-check",
                "--target", str(site), "--only-binary=:all:", "--implementation", "cp", "--python-version", "3.11"]
        # mysql-connector-python: the pure-Python wheel (no bundled C extension / OpenSSL to go wrong).
        subprocess.run([*base, "--platform", "any", "--no-deps", *pure], check=True)
        subprocess.run([*base, "--platform", "manylinux_2_28_x86_64", "--platform", "manylinux2014_x86_64",
                        "--platform", "any", *rest], check=True)
        for cache in site.rglob("__pycache__"):
            shutil.rmtree(cache, ignore_errors=True)
        if OUT.exists():
            OUT.unlink()
        with zipfile.ZipFile(OUT, "w", zipfile.ZIP_DEFLATED, compresslevel=6) as z:
            for name in APP_FILES:
                z.write(ROOT / name, name)  # forward-slash names, files at the zip root
            for path in sorted(Path(tmp, ".python_packages").rglob("*")):
                if path.is_file():
                    z.write(path, path.relative_to(tmp).as_posix())
    print(f"Wrote {OUT.name} ({OUT.stat().st_size / 1e6:.1f} MB)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
