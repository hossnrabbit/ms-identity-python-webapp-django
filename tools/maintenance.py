"""Discover verified identity-helper updates and replay bounded candidate edits."""

import argparse
import ast
import base64
import configparser
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
from urllib.parse import quote


SOURCE = "Azure-Samples/ms-identity-python"
MANIFEST = "requirements.txt"
PREFIX = "ms_identity_python[django] @ https://github.com/" + SOURCE.lower() + "/archive/"
SHA = r"[0-9a-f]{40}"
MINOR = r"(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)"
VERSION = MINOR + r"\.(?:0|[1-9][0-9]*)"
PRODUCTION = r"(?:mysite/[a-z_]+\.py|templates/[\w/-]+\.html)"
# Added after discovery; everything else in a plan must be reproducible.
ANNOTATIONS = ("audit", "proposal")


class Blocked(ValueError):
    pass


def require(condition, reason):
    if not condition:
        raise Blocked(reason)


def command(*args):
    # Never relay response bodies, git credential errors, or arbitrary PR text.
    proc = subprocess.run(args, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=90)
    require(proc.returncode == 0, "{} read failed".format(args[0]))
    return proc.stdout


def api(path, pages=False):
    flags = ["--paginate", "--slurp"] if pages else []
    value = json.loads(command("gh", "api", "--hostname", "github.com", *flags, path))
    if pages:
        require(isinstance(value, list) and all(isinstance(p, list) for p in value),
                "incomplete pagination")
        return [row for page in value for row in page]
    return value


def manifest_ref(text):
    lines = [line for line in text.splitlines()
             if re.match(r"(?i)^\s*ms[-_.]+identity[-_.]+python\b", line)]
    require(len(lines) == 1, "expected exactly one direct identity dependency")
    match = re.fullmatch(re.escape(PREFIX) + "(refs/heads/" + MINOR + "|" + SHA + r")\.zip",
                         lines[0])
    require(match, "unrecognized identity pin; manual review required")
    return match.group(1)


def version_key(text):
    require(isinstance(text, str) and re.fullmatch(VERSION, text), "unsupported stable version")
    return tuple(map(int, text.split(".")))


def source_file(commit, file):
    blob = api("repos/{}/contents/{}?ref={}".format(SOURCE, file, commit))
    require(blob["type"] == "file" and blob["encoding"] == "base64", "missing source metadata")
    return base64.b64decode(blob["content"]).decode("utf-8-sig")


def source_metadata(commit):
    require(re.fullmatch(SHA, commit), "expected an immutable source commit")
    cfg = configparser.ConfigParser(interpolation=None)
    cfg.read_string(source_file(commit, "setup.cfg"))
    declared = re.fullmatch(r"attr: ([a-z_]+)\.__version__", cfg["metadata"]["version"].strip())
    require(re.sub(r"[-_.]+", "-", cfg["metadata"]["name"].lower()) == "ms-identity-python"
            and declared, "distribution or version declaration changed")
    package = declared.group(1)
    require(re.search(r"(?im)^\s*django\s*(?:[<>=!~;]|$)", cfg["options.extras_require"]["django"]),
            "missing Django extra")
    init = ast.parse(source_file(commit, package + "/__init__.py"))
    require(any(isinstance(n, ast.ImportFrom) and n.level == 1 and n.module == "version"
                and any(a.name == "__version__" and not a.asname for a in n.names)
                for n in init.body), "unverified version import")
    tree = ast.parse(source_file(commit, package + "/version.py"))
    values = [ast.literal_eval(n.value) for n in tree.body if isinstance(n, ast.Assign)
              and any(isinstance(t, ast.Name) and t.id == "__version__" for t in n.targets)]
    require(len(values) == 1, "missing or ambiguous version declaration")
    version_key(values[0])
    runtime = cfg["options"]["python_requires"].strip()
    verify_runtime(runtime)
    return {"version": values[0], "commit": commit, "requires_python": runtime, "package": package}


def verify_runtime(runtime):
    # Conservative proof for every supported version, not just the current runner.
    # Bounds, exclusions and unknown specifiers require a reviewed migration.
    minimum = re.fullmatch(r">=\s*(\d+)\.(\d+)(?:\.(\d+))?", runtime)
    require(minimum and tuple(int(p or 0) for p in minimum.groups()) <= (3, 8, 0),
            "cannot prove Python 3.8+ compatibility; migration review required")


def stable_channel():
    root = "repos/" + SOURCE
    default = api(root)["default_branch"]
    docs_sha = api(root + "/branches/" + quote(default, safe=""))["commit"]["sha"]
    require(re.fullmatch(SHA, docs_sha), "missing upstream documentation commit")
    docs = source_file(docs_sha, "README.md")
    found = re.findall(r'(?im)^\s*pip install "' + re.escape(PREFIX) +
                       r'refs/heads/(' + MINOR + r')\.zip"\s*$', docs)
    require(len(found) == 1, "no unambiguous upstream Django installation channel")
    branches = {b["name"]: b["commit"]["sha"]
                for b in api(root + "/branches?per_page=100", pages=True)
                if re.fullmatch(MINOR, b["name"])}
    channel = found[0]
    require(channel in branches and channel == max(branches, key=lambda b: version_key(b + ".0")),
            "latest version branch is not corroborated by the installation instructions")
    return docs_sha, channel, branches


def verify_ancestry(old, new):
    require(re.fullmatch(SHA, old) and re.fullmatch(SHA, new), "invalid source commit")
    if old != new:
        compare = api("repos/{}/compare/{}...{}".format(SOURCE, old, new))
        require(compare["status"] == "ahead" and compare["merge_base_commit"]["sha"] == old,
                "version line ancestry cannot be verified")


def verify_release(branches, line):
    commit = branches[line]
    metadata = source_metadata(commit)
    version = metadata["version"]
    require(version.rsplit(".", 1)[0] == line,
            "version metadata does not match the maintenance branch")
    history = api("repos/{}/commits?sha={}&path={}/version.py&per_page=1".format(
        SOURCE, commit, metadata["package"]))
    require(len(history) == 1 and history[0]["commit"]["message"].splitlines()[:1] ==
            ["Identity " + version] and re.fullmatch(SHA, history[0]["sha"]),
            "version declaration lacks a matching upstream release commit")
    metadata.update(channel=line, release="https://github.com/{}/commit/{}".format(
        SOURCE, history[0]["sha"]))
    return metadata


def overlapping_pr(repo, paths=(MANIFEST,)):
    for pr in api("repos/{}/pulls?state=open&per_page=100".format(repo), pages=True):
        number = pr["number"]
        require(type(number) is int and number > 0, "invalid open PR number")
        path = "repos/{}/pulls/{}".format(repo, number)
        details = api(path)
        files = api(path + "/files?per_page=100", pages=True)
        require(len(files) == details["changed_files"] and
                pr["head"]["sha"] == details["head"]["sha"], "incomplete or changing PR file list")
        if any(f["filename"] in paths or f.get("previous_filename") in paths for f in files):
            return number
    return None


def earlier_release(branches, latest, current):
    """Return the next verified stable line below latest, always newer than current."""
    lines = [b for b in branches
             if version_key(current)[:2] <= version_key(b + ".0")[:2] < version_key(latest + ".0")[:2]]
    for line in sorted(lines, key=lambda b: version_key(b + ".0"), reverse=True):
        release = verify_release(branches, line)
        if version_key(release["version"]) > version_key(current):
            return release
    raise Blocked("latest release was rejected and no earlier verified upgrade exists")


def discover(plan, text, paths):
    ref = manifest_ref(text)
    docs, latest, branches = stable_channel()
    plan["feed"] = "https://github.com/{}/blob/{}/README.md".format(SOURCE, docs)
    channel = ref.rsplit("/", 1)[1] if ref.startswith("refs/heads/") else None
    require(channel is None or channel in branches, "current version line is unavailable")
    commit = branches[channel] if channel else ref
    # An installed baseline may predate today's release conventions. Only an
    # upgrade target has to prove its complete release provenance.
    current = plan["current"] = dict(source_metadata(commit), ref=ref)
    target = plan["target"] = verify_release(branches, latest)
    verify_ancestry(commit, target["commit"])
    old, new = version_key(current["version"]), version_key(target["version"])
    require(new >= old, "would downgrade the current version")
    if new == old:
        return "skip", "already at the latest stable version"
    overlap = overlapping_pr(plan["repo"], paths)
    if overlap:
        return "skip", "open PR #{} overlaps this update".format(overlap)
    if plan["rejected"]:
        require(plan["rejected"] == target["version"], "rejected release is not the latest release")
        target = plan["target"] = earlier_release(branches, latest, current["version"])
        verify_ancestry(commit, target["commit"])
    return "update", "verified stable release"


def base_text(base, path=MANIFEST):
    require(re.fullmatch(SHA, base), "expected a full base SHA")
    return command("git", "show", base + ":" + path).decode("utf-8")


def plan_update(repo, base, rejected=None, paths=(MANIFEST,)):
    plan = {"repo": repo, "base": base, "current": None, "target": None,
            "rejected": rejected, "status": "blocked"}
    try:
        require(re.fullmatch(r"[a-zA-Z0-9_-]+/[a-zA-Z0-9_.-]+", repo), "invalid repository")
        text = base_text(base)
        default = api("repos/" + repo)["default_branch"]
        tip = api("repos/{}/branches/{}".format(repo, quote(default, safe="")))["commit"]["sha"]
        require(tip == base, "default branch advanced or wrong base")
        plan["status"], plan["reason"] = discover(plan, text, paths)
    except Blocked as exc:
        plan["reason"] = str(exc)
    except (OSError, ValueError, KeyError, TypeError, AttributeError, SyntaxError,
            configparser.Error, subprocess.TimeoutExpired):
        plan["reason"] = "missing or malformed dependency, runtime, or repository evidence"
    return plan


def candidate(plan, original):
    require(plan["status"] == "update", "not an update plan")
    ref = manifest_ref(original)
    current, target = plan["current"], plan["target"]
    require(current["ref"] == ref and re.fullmatch(SHA, target["commit"])
            and re.fullmatch(SHA, current["commit"]) and
            (ref.startswith("refs/heads/") or ref == current["commit"]),
            "candidate does not match manifest")
    old, new = version_key(current["version"]), version_key(target["version"])
    require(new > old and target["commit"] != current["commit"], "invalid candidate direction")
    verify_runtime(target["requires_python"])
    require(target["channel"] == target["version"].rsplit(".", 1)[0] and
            re.fullmatch(re.escape("https://github.com/" + SOURCE + "/commit/") + SHA,
                         target["release"]), "invalid release evidence")
    return "".join(PREFIX + target["commit"] + ".zip" + line[len(PREFIX + ref + ".zip"):]
                   if line.rstrip("\r\n") == PREFIX + ref + ".zip" else line
                   for line in original.splitlines(keepends=True))


def production_sources(base):
    """Return the only files an agent may change, exactly as committed at base."""
    rows = command("git", "ls-tree", "-r", "-z", base).decode("utf-8").split("\0")
    found = (re.fullmatch("100644 blob " + SHA + "\t(" + PRODUCTION + ")", row) for row in rows)
    return {match.group(1): base_text(base, match.group(1)) for match in found if match}


def planned_paths(changes, sources):
    require(isinstance(changes, list) and len(changes) <= 10, "changes must be a short list")
    for item in changes:
        require(isinstance(item, dict) and set(item) == {"path", "reason"}
                and item["path"] in sources, "planned path is not existing production source")
        require(isinstance(item["reason"], str) and item["reason"].strip(), "missing reason")
    paths = [item["path"] for item in changes]
    require(len(set(paths)) == len(paths), "duplicate planned path")
    return set(paths)


def project_edits(proposal, base, sources):
    """Validate exact-substring edits and return the resulting text by path."""
    require(isinstance(proposal, dict) and set(proposal) == {"base", "changes", "edits"}
            and proposal["base"] == base, "edits belong to another base")
    planned = planned_paths(proposal["changes"], sources)
    edits = proposal["edits"]
    require(isinstance(edits, list) and len(edits) <= 20, "edits must be a short list")
    spans = {}
    for item in edits:
        require(isinstance(item, dict) and set(item) == {"path", "before", "after"}
                and item["path"] in planned, "edit is outside the plan")
        before, after, text = item["before"], item["after"], sources[item["path"]]
        require(isinstance(before, str) and isinstance(after, str) and before and before != after
                and "\r" not in after and "\0" not in after and len(before) + len(after) <= 8000,
                "invalid or oversized edit")
        require(text.count(before) == 1, "before must match the original source exactly once")
        start = text.index(before)
        spans.setdefault(item["path"], []).append((start, start + len(before), after))
    require(set(spans) == planned, "every planned file needs an edit")
    result = {}
    for path, rows in spans.items():
        rows.sort()
        require(all(a[1] <= b[0] for a, b in zip(rows, rows[1:])), "overlapping edits")
        text = sources[path]
        for start, end, after in reversed(rows):
            text = text[:start] + after + text[end:]
        if path.endswith(".py"):
            try:
                ast.parse(text)
            except SyntaxError:
                raise Blocked("edited Python does not parse: " + path)
        result[path] = text
    return result


def expected_files(plan, edits=None):
    files = {MANIFEST: candidate(plan, base_text(plan["base"]))}
    if edits is not None:
        files.update(project_edits(edits, plan["base"], production_sources(plan["base"])))
    return files


def edit(plan, apply=False, edits=None):
    base = plan["base"]
    require(command("git", "rev-parse", "HEAD").decode().strip() == base, "checkout is not at base")
    files = expected_files(plan, edits)
    status = command("git", "status", "--porcelain=v1", "-z", "--untracked-files=all").decode()
    if apply:
        require(not status, "apply requires a clean checkout")
    else:
        require(set(filter(None, status.split("\0"))) == {" M " + path for path in files},
                "checkout changes differ from the candidate")
    for name, expected in files.items():
        path = Path(name)
        require(not path.is_symlink() and path.is_file(), "unsafe file type")
        if apply:
            # Match checkout newline conversion, but do not normalize unrelated bytes.
            local, original = path.read_bytes().decode("utf-8"), base_text(base, name)
            require(local.replace("\r\n", "\n") == original.replace("\r\n", "\n"), "source drift")
            if "\r\n" in local and "\r\n" not in original:
                expected = expected.replace("\n", "\r\n")
            path.write_bytes(expected.encode("utf-8"))
        else:
            raw = command("git", "diff", "--raw", "--no-abbrev", base, "--", name).split()
            require(raw[:2] == [b":100644", b"100644"], "unexpected file mode")
            blob = expected.encode("utf-8")
            expected_hash = hashlib.sha1(b"blob %d\0" % len(blob) + blob).hexdigest()
            require(command("git", "hash-object", "--path=" + name, name).decode().strip()
                    == expected_hash, "file differs from the exact candidate")


def recheck(plan, edits=None):
    """Verify a clean, single-parent candidate and repeat all remote discovery."""
    base = plan["base"]
    files = expected_files(plan, edits)
    require(command("git", "show", "-s", "--format=%P", "HEAD").decode().strip() == base,
            "candidate must be one commit directly on the planned base")
    require(not command("git", "status", "--porcelain=v1", "-z", "--untracked-files=all"),
            "candidate checkout is not clean")
    raw = command("git", "diff-tree", "-r", "--raw", "--no-abbrev", "--no-renames", base, "HEAD")
    rows = [re.fullmatch(":100644 100644 " + SHA + " " + SHA + " M\t(.+)", row)
            for row in raw.decode("utf-8").splitlines()]
    require(all(rows) and sorted(row.group(1) for row in rows) == sorted(files)
            and all(command("git", "show", "HEAD:" + path) == text.encode("utf-8")
                    for path, text in files.items()), "invalid candidate commit")
    fresh = plan_update(plan["repo"], base, plan["rejected"], tuple(files))
    if fresh["status"] == "skip" and fresh["reason"].startswith("open PR #"):
        print(fresh["reason"])
        return False
    require(fresh == {k: v for k, v in plan.items() if k not in ANNOTATIONS},
            "plan evidence, open PRs, or default branch changed; replan")
    return True


def action_output(key, flag):
    if os.environ.get("GITHUB_OUTPUT"):
        with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as output:
            print("{}={}".format(key, str(flag).lower()), file=output)


def load(path):
    return json.loads(Path(path).read_text(encoding="utf-8"))


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    subs = parser.add_subparsers(dest="action", required=True)
    for action in ("apply", "validate", "recheck"):
        sub = subs.add_parser(action)
        sub.add_argument("--plan", required=True)
        sub.add_argument("--edits")
    args = parser.parse_args(argv)
    try:
        plan = load(args.plan)
        edits = load(args.edits) if args.edits else None
        if args.action == "recheck":
            require(plan["repo"] == os.environ.get("GITHUB_REPOSITORY", plan["repo"])
                    and plan["base"] == os.environ.get("GITHUB_SHA", plan["base"]),
                    "plan differs from publication context")
            action_output("publish", recheck(plan, edits))
        else:
            edit(plan, apply=args.action == "apply", edits=edits)
    except Blocked as exc:
        print("Rejected: {}".format(exc), file=sys.stderr)
        return 1
    except (ValueError, KeyError, TypeError, OSError, subprocess.TimeoutExpired):
        print("Rejected: invalid plan, checkout, or candidate diff", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
