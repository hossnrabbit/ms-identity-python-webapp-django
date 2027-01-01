"""Test an applied candidate and collect factual evidence for the repair agents."""

import argparse
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

from tools import maintenance as m


def run(args, **kwargs):
    proc = subprocess.run(args, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=900,
                          encoding="utf-8", errors="replace", **kwargs)
    return proc.returncode, proc.stdout


def test_candidate(interpreter, directory):
    code, output = run([interpreter, "-m", "venv", directory])
    m.require(code == 0, "cannot create a test environment")
    python = str(Path(directory, "bin", "python"))
    env = dict(os.environ, PATH=str(Path(directory, "bin")) + os.pathsep + os.environ["PATH"],
               DJANGO_SETTINGS_MODULE="tests.settings")
    rows = []
    for step in ([python, "-m", "pip", "install", "--quiet", "-r", m.MANIFEST],
                 [python, "-m", "pip", "check"],
                 [python, "manage.py", "check"],
                 ["bash", "ci/test-offline.sh", str(Path(directory, "reports"))]):
        code, output = run(step, env=env)
        name = " ".join(step).replace(str(directory), "VENV")
        rows.append({"python": interpreter, "command": name, "exit": code,
                     "output": output[-12000:] if code else ""})
        print("{}: {} -> {}".format(interpreter, name, code))
    return rows


def helper_source(snapshot, destination):
    requirement = m.PREFIX.replace("[django]", "") + snapshot["commit"] + ".zip"
    with tempfile.TemporaryDirectory() as directory:
        code, output = run([sys.executable, "-m", "pip", "install", "--quiet", "--no-deps",
                            "--target", directory, requirement])
        m.require(code == 0, "cannot obtain helper API evidence")
        shutil.copytree(Path(directory, snapshot["package"]), destination / snapshot["package"],
                        ignore=shutil.ignore_patterns("__pycache__"))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--plan", required=True)
    parser.add_argument("--output", required=True)
    parser.add_argument("--python", action="append", required=True)
    args = parser.parse_args()
    plan, output = m.load(args.plan), Path(args.output)
    for side in ("current", "target"):
        helper_source(plan[side], output / "sdk" / side)
    code, diff = run(["git", "diff", "--no-index", "--find-renames", "sdk/current", "sdk/target"],
                     cwd=str(output))
    m.require(code in (0, 1), "cannot compare helper APIs")
    (output / "sdk.diff").write_text(diff, encoding="utf-8")
    runs = []
    for interpreter in args.python:
        with tempfile.TemporaryDirectory() as directory:
            runs += test_candidate(interpreter, directory)
    passed = not any(row["exit"] for row in runs)
    (output / "diagnostics.json").write_text(
        json.dumps({"passed": passed, "runs": runs}, indent=2) + "\n", encoding="utf-8")
    print("Candidate passed" if passed else "Candidate failed; evidence recorded")


if __name__ == "__main__":
    main()
