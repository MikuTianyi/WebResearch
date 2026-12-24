"""Run from anywhere after building. The fresh environment uses no package index."""

import json
import os
import subprocess
import sys
import tempfile
import venv
from pathlib import Path


def main():
    (wheel,) = Path(sys.argv[1]).resolve().glob("*.whl")
    with tempfile.TemporaryDirectory() as work:
        root = Path(work)
        env = os.environ.copy()
        for name in ("PYTHONPATH", "PYTHONHOME", "BRAVE_SEARCH_API_KEY"):
            env.pop(name, None)
        env["PYTHONUTF8"] = "1"
        venv.create(root / "venv", with_pip=True)
        py = root / "venv" / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
        subprocess.run(
            [py, "-I", "-m", "pip", "install", "--no-index", "--no-deps", wheel],
            check=True,
            cwd=root,
            env=env,
        )

        def run(*args, code=0):
            proc = subprocess.run(
                [py, "-I", "-m", "web_research", *args],
                cwd=root,
                env=env,
                capture_output=True,
                encoding="utf-8",
                timeout=30,
            )
            assert proc.returncode == code, (proc.returncode, proc.stderr)
            return json.loads(proc.stdout)

        for case, exit_code in (("release", 0), ("music", 2)):
            result = run("demo", "--case", case, "--out", case, code=exit_code)
            ref = result["findings"][0]["refs"][0]
            block = run(
                "recall",
                "--run",
                case,
                "--snapshot",
                ref["snapshot_id"],
                "--block",
                ref["block_id"],
            )
            assert ref["quote"] in block["text"]
            assert result["usage"]["network_calls"] == 0
            print(case, result["status"], ref["snapshot_id"], ref["block_id"], "recall OK")


if __name__ == "__main__":
    main()
