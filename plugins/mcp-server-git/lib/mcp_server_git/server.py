"""MCP git server implemented with Python stdlib and the system git binary.

No GitPython, pydantic, click or MCP SDK is imported at runtime. Git commands
are the same system CLI operations the upstream server performs through
GitPython, with matching guards for flag injection, path confinement, output
stability and credential redaction.
"""

from __future__ import annotations

import argparse
import ipaddress
import json
import os
import re
import stat
import subprocess
import sys
from pathlib import Path
from urllib.parse import urlunparse

from .protocol import MCPServer, ToolError, ToolResult

DEFAULT_CONTEXT_LINES = 3
GIT_TIMEOUT_SECONDS = 30
OUTPUT_CONFIG: tuple[tuple[str, str], ...] = (
    ("core.pager", "cat"),
    ("submodule.recurse", "false"),
    ("status.submoduleSummary", "false"),
    ("merge.autoStash", "false"),
    ("diff.submodule", "short"),
)
_DIFF_FLAGS = ("--no-ext-diff", "--no-textconv")
_NO_SUBMODULE_STATUS = "--ignore-submodules=dirty"


class FlagInjectionError(Exception):
    pass


class GitToolError(Exception):
    pass


def _config_env(entries, base: int | None = None) -> dict[str, str]:
    if base is None:
        try:
            base = int(os.environ.get("GIT_CONFIG_COUNT", "0"))
        except ValueError:
            base = 0
    env = {"GIT_CONFIG_COUNT": str(base + len(entries))}
    for i, (key, value) in enumerate(entries, start=base):
        env[f"GIT_CONFIG_KEY_{i}"] = key
        env[f"GIT_CONFIG_VALUE_{i}"] = value
    return env


def _git_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    env = dict(os.environ)
    env["GIT_OPTIONAL_LOCKS"] = "0"
    env["GIT_TERMINAL_PROMPT"] = "0"
    env.update(_config_env(OUTPUT_CONFIG))
    if extra:
        env.update(extra)
    return env


def _git_run(
    repo: str,
    args: list[str],
    *,
    timeout: int = GIT_TIMEOUT_SECONDS,
    env_extra: dict[str, str] | None = None,
    input_bytes: bytes | None = None,
) -> subprocess.CompletedProcess:
    cmd = ["git", "--no-pager", "-C", repo, *args]
    try:
        return subprocess.run(
            cmd,
            input=input_bytes,
            stdin=subprocess.DEVNULL if input_bytes is None else None,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=timeout,
            env=_git_env(env_extra),
            check=False,
        )
    except FileNotFoundError:
        raise GitToolError("git is not installed") from None
    except subprocess.TimeoutExpired:
        raise GitToolError(f"git command timed out: {' '.join(args[:2])}") from None


def _stderr_text(proc: subprocess.CompletedProcess) -> str:
    text = proc.stderr.decode("utf-8", errors="replace").strip()
    return text or "git command failed"


def _git_text(repo: str, args: list[str], *, env_extra: dict[str, str] | None = None) -> str:
    proc = _git_run(repo, args, env_extra=env_extra)
    if proc.returncode != 0:
        raise GitToolError(_stderr_text(proc))
    return proc.stdout.decode("utf-8", errors="replace")


def _git_bytes(repo: str, args: list[str]) -> bytes:
    proc = _git_run(repo, args)
    if proc.returncode != 0:
        raise GitToolError(_stderr_text(proc))
    return proc.stdout


def _git_ok(repo: str, args: list[str]) -> bool:
    return _git_run(repo, args).returncode == 0


# ---------------------------------------------------------------------------
# Repository path confinement, matching upstream --repository behavior.


class RepoRoot:
    def __init__(self, path: str):
        self.given = Path(path)
        self.resolved, self.identity = self._record(path)

    @staticmethod
    def _record(path: str) -> tuple[Path, tuple[int, int]]:
        given = Path(path).resolve()
        if not given.exists():
            raise ValueError(f"{path} does not exist")
        proc = _git_run(str(given), ["rev-parse", "--is-bare-repository"])
        if proc.returncode != 0:
            raise ValueError(f"{path} is not a valid Git repository")
        bare = proc.stdout.decode("utf-8", errors="replace").strip() == "true"
        if bare:
            root = given
            git_dir = given
        else:
            top = _git_run(str(given), ["rev-parse", "--show-toplevel"])
            if top.returncode != 0:
                raise ValueError(f"{path} is not a valid Git repository")
            root = Path(top.stdout.decode("utf-8", errors="replace").strip()).resolve()
            git_proc = _git_run(str(given), ["rev-parse", "--absolute-git-dir"])
            git_dir = Path(git_proc.stdout.decode("utf-8", errors="replace").strip()).resolve()
            if given == git_dir or git_dir in given.parents:
                raise ValueError(f"{path} is inside the Git directory {git_dir}, not a working tree")
            if given != root and root not in given.parents:
                raise ValueError(f"{path} is outside the working tree {root}")
        st = os.lstat(root)
        return root, (st.st_dev, st.st_ino)

    def validate(self, repo_path: str) -> str:
        raw = str(repo_path or "").strip()
        if not raw:
            raise ValueError("repo_path cannot be empty")
        resolved = Path(raw).resolve()
        try:
            resolved.relative_to(self.resolved)
        except ValueError:
            raise ValueError(
                f"Repository path '{repo_path}' is outside the allowed repository '{self.given}'"
            ) from None
        check_root(self)
        return str(resolved)


_ROOTS: dict[Path, tuple[Path, tuple[int, int]]] = {}


def record_root(root: RepoRoot) -> None:
    _ROOTS[root.given] = (root.resolved, root.identity)


def check_root(root: RepoRoot) -> None:
    resolved, identity = root.resolved, root.identity
    try:
        st = os.lstat(resolved)
        same = not stat.S_ISLNK(st.st_mode) and (st.st_dev, st.st_ino) == identity
    except OSError:
        same = False
    if not same:
        raise ValueError(
            f"The allowed repository '{resolved}' is no longer the directory "
            "the server started with; restart the server to use the directory "
            "now at this path"
        )


def validate_repo_path(repo_path, allowed: RepoRoot | None) -> str:
    if not isinstance(repo_path, str) or not repo_path.strip():
        raise ValueError("repo_path must be a non-empty string")
    if allowed is not None:
        path = allowed.validate(repo_path)
    else:
        path = os.path.realpath(repo_path)
        if not os.path.isdir(path):
            raise ValueError(f"Invalid path: {repo_path}")
    proc = _git_run(path, ["rev-parse", "--git-dir"])
    if proc.returncode != 0:
        raise ValueError(f"{repo_path} is not a valid Git repository")
    return path


# ---------------------------------------------------------------------------
# Argument helpers and git guards.


def _reject_option(value, label: str) -> str:
    if not isinstance(value, str) or not value:
        raise ValueError(f"Invalid {label}: {value!r}")
    if value.startswith("-"):
        raise FlagInjectionError(f"Invalid {label}: '{value}' - cannot start with '-'")
    return value


def _context_lines(args: dict) -> int:
    value = args.get("context_lines", DEFAULT_CONTEXT_LINES)
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError("context_lines must be an integer")
    if value < 0:
        raise ValueError(f"Invalid context_lines: {value} - must be at least 0")
    return value


def _validate_diff_target(repo: str, target: str) -> None:
    if not isinstance(target, str) or not target:
        raise ValueError("target must be a non-empty string")
    if target.startswith("-"):
        raise FlagInjectionError(f"Invalid target: '{target}' - cannot start with '-'")
    if _git_ok(repo, ["rev-parse", "--verify", "--quiet", target]):
        return
    start = target.find("..")
    if start == -1 or target in ("..", "..."):
        raise GitToolError(f"Invalid target: '{target}'")
    end = start + 3 if target.startswith("...", start) else start + 2
    for endpoint in (target[:start], target[end:]):
        if endpoint.startswith("-"):
            raise FlagInjectionError(
                f"Invalid target: '{target}' - range endpoint '{endpoint}' cannot start with '-'"
            )
        if not _git_ok(repo, ["rev-parse", "--verify", "--quiet", endpoint or "HEAD"]):
            raise GitToolError(f"Invalid target: '{target}'")


# ---------------------------------------------------------------------------
# Credential redaction (ported behavior from upstream).

_URL_SCHEME = re.compile(r"^(?P<scheme>[A-Za-z][A-Za-z0-9+.-]*)://")
_USERINFO = re.compile(r"(?P<userinfo>[^/]*)@")
_REMOTE_HELPER = re.compile(r"^(?P<transport>(?:[A-Za-z0-9][A-Za-z0-9+.-]*)?)::")
_SCHEME_RELATIVE = "//"
_EMBEDDED_URL = re.compile(r"[A-Za-z][A-Za-z0-9+.-]*://")
_REMOTE_ENTRY = re.compile(
    r"^(?P<url>.*) \((?P<direction>fetch|push)\)(?P<filter> \[.*\])?$"
)
_REMOTE_URL_KEYS = r"^(remote\..*\.(url|pushurl)|url\..*\.(insteadof|pushinsteadof))$"
_URL_START_IN_TEXT = re.compile(
    r"(?:[A-Za-z0-9][A-Za-z0-9+.-]*::)?[A-Za-z][A-Za-z0-9+.-]*://"
    r"|(?<![^\s'\"])//"
)
_SSH_SCHEMES = frozenset({"ssh", "git+ssh", "ssh+git"})
REDACTED = "<redacted>"


def _redact_query_and_fragment(rest: str) -> str:
    rest, hash_mark, fragment = rest.partition("#")
    rest, question_mark, query = rest.partition("?")
    if question_mark:
        params = []
        for param in query.split("&"):
            name, equals, _ = param.partition("=")
            if equals:
                params.append(f"{name}={REDACTED}")
            else:
                params.append(REDACTED if param else param)
        rest += "?" + "&".join(params)
    if hash_mark:
        rest += "#" + (REDACTED if fragment else "")
    return rest


def redact_url(url: str) -> str:
    helper = _REMOTE_HELPER.match(url)
    if helper is not None:
        address = url[helper.end():]
        if _REMOTE_HELPER.match(address) is not None or (
            _URL_SCHEME.match(address) is not None
            and not any(c.isspace() for c in address)
        ):
            return url[: helper.end()] + redact_url(address)
        return url[: helper.end()] + (REDACTED if address else "")
    authority = _URL_SCHEME.match(url)
    if authority is not None:
        scheme, prefix = authority["scheme"], url[: authority.end()]
    elif _EMBEDDED_URL.search(url):
        return REDACTED
    elif url.startswith(_SCHEME_RELATIVE):
        scheme, prefix = "", _SCHEME_RELATIVE
    else:
        return url
    match = _USERINFO.match(url, len(prefix))
    if match is None:
        head, rest = prefix, url[len(prefix):]
    else:
        userinfo = match["userinfo"]
        if "?" in userinfo or "#" in userinfo:
            return f"{prefix}{REDACTED}"
        if scheme.lower() in _SSH_SCHEMES:
            user, has_password, _ = userinfo.partition(":")
            kept = f"{user}:{REDACTED}" if has_password else user
        else:
            kept = REDACTED
        head, rest = f"{prefix}{kept}@", url[match.end():]
    if scheme.lower() == "file":
        return head + rest
    return head + _redact_query_and_fragment(rest)


def redact_urls_in(text: str) -> str:
    start = _URL_START_IN_TEXT.search(text)
    if start is None:
        return text
    before, url = text[: start.start()], text[start.start():]
    if "//" in text[start.end():]:
        if any(sign in url for sign in "@?#"):
            return before + start[0] + REDACTED
        return text
    redacted = redact_url(url)
    marks = [i for i in (redacted.find("?"), redacted.find("#")) if i >= 0]
    if marks:
        cut = min(marks) + 1
        redacted = redacted[:cut] + REDACTED
    return before + redacted


def _withheld_helper_addresses(repos: list[str]) -> list[str]:
    addresses: set[str] = set()
    for repo in repos:
        proc = _git_run(repo, ["config", "-z", "--get-regexp", _REMOTE_URL_KEYS])
        entries = proc.stdout.decode("utf-8", errors="replace") if proc.returncode == 0 else ""
        for entry in filter(None, entries.split("\0")):
            key, _, value = entry.partition("\n")
            values = [value]
            for suffix in (".insteadof", ".pushinsteadof"):
                if key.lower().endswith(suffix):
                    values.append(key[len("url."): -len(suffix)])
            for url in values:
                helper = _REMOTE_HELPER.match(url)
                if helper is None:
                    continue
                address = url[helper.end():]
                if address and redact_url(url) == url[: helper.end()] + REDACTED:
                    addresses.add(address)
    return sorted(addresses, key=len, reverse=True)


def redact_error(message: str, repos: list[str] | None = None) -> str:
    message = redact_urls_in(message)
    for address in _withheld_helper_addresses(repos or []):
        message = message.replace(address, REDACTED)
    return message


def _remote_url_has_newline(repo: str) -> bool:
    proc = _git_run(repo, ["config", "-z", "--get-regexp", _REMOTE_URL_KEYS])
    if proc.returncode != 0:
        return False
    entries = proc.stdout.decode("utf-8", errors="replace")
    return any("\n" in entry.partition("\n")[2] for entry in entries.split("\0"))


def _parse_numstat(output: str) -> list[dict]:
    files = []
    fields = iter(output.split("\0")[:-1])
    for record in fields:
        try:
            added, deleted, path = record.split("\t", 2)
        except ValueError:
            continue
        old_path = None
        if not path:
            try:
                old_path, path = next(fields), next(fields)
            except StopIteration:
                break
        entry = {
            "path": path,
            "added": None if added == "-" else int(added),
            "deleted": None if deleted == "-" else int(deleted),
        }
        if old_path is not None:
            entry["old_path"] = old_path
        files.append(entry)
    return files


# ---------------------------------------------------------------------------
# Tool implementations.


def git_status(repo: str) -> str:
    output = _git_text(repo, ["status", _NO_SUBMODULE_STATUS]).rstrip("\n")
    return f"Repository status:\n{output}"


def git_diff_unstaged(repo: str, context_lines: int) -> str:
    output = _git_text(
        repo,
        ["diff", *_DIFF_FLAGS, _NO_SUBMODULE_STATUS, f"--unified={context_lines}"],
    ).rstrip("\n")
    return f"Unstaged changes:\n{output}"


def git_diff_staged(repo: str, context_lines: int) -> str:
    output = _git_text(
        repo,
        ["diff", *_DIFF_FLAGS, f"--unified={context_lines}", "--cached"],
    ).rstrip("\n")
    return f"Staged changes:\n{output}"


def git_diff(repo: str, target: str, context_lines: int) -> str:
    _validate_diff_target(repo, target)
    output = _git_text(
        repo,
        [
            "diff", *_DIFF_FLAGS, _NO_SUBMODULE_STATUS,
            f"--unified={context_lines}", target, "--",
        ],
    ).rstrip("\n")
    return f"Diff with {target}:\n{output}"


def git_diff_summary(repo: str, scope: str, target: str) -> ToolResult:
    if scope == "revision":
        if not target:
            raise ValueError("scope 'revision' needs a target: a revision or a range")
        _validate_diff_target(repo, target)
        compared = [_NO_SUBMODULE_STATUS, target, "--"]
    else:
        if target:
            raise ValueError(
                f"target '{target}' cannot be used with scope '{scope}': "
                "pass scope 'revision' to compare with it, or omit target"
            )
        compared = ["--cached"] if scope == "staged" else [_NO_SUBMODULE_STATUS]
    output = _git_text(
        repo, ["diff", *_DIFF_FLAGS, "--numstat", "-z", *compared]
    )
    files = _parse_numstat(output)
    structured = {"files": files}
    return ToolResult(json.dumps(structured, ensure_ascii=False), structured=structured)


def _git_dir(repo: str) -> Path:
    proc = _git_run(repo, ["rev-parse", "--absolute-git-dir"])
    if proc.returncode != 0:
        raise GitToolError(_stderr_text(proc))
    return Path(proc.stdout.decode("utf-8", errors="replace").strip())


def _has_staged_changes(repo: str) -> bool:
    git_dir = _git_dir(repo)
    if (git_dir / "MERGE_HEAD").exists():
        return True
    if not _git_ok(repo, ["rev-parse", "--verify", "--quiet", "HEAD"]):
        files = _git_text(repo, ["ls-files", "--cached"]).strip()
        return bool(files)
    return not _git_ok(repo, ["diff", "--cached", "--quiet"])


def git_commit(repo: str, message: str) -> str:
    git_dir = _git_dir(repo)
    if (git_dir / "MERGE_HEAD").exists() and (git_dir / "MERGE_AUTOSTASH").exists():
        raise ValueError(
            "The merge in progress has an autostash (.git/MERGE_AUTOSTASH) "
            "holding local changes that git_commit does not reapply. Nothing "
            "was changed. Conclude the merge with `git commit`, which "
            "reapplies the autostash."
        )
    if not _has_staged_changes(repo):
        raise ValueError(
            "No changes staged for commit. Use git_add to stage changes first; "
            "git_status shows what is currently staged."
        )
    proc = _git_run(repo, ["commit", "--no-verify", "--no-gpg-sign", "-m", message])
    if proc.returncode != 0:
        raise GitToolError(_stderr_text(proc))
    sha = _git_text(repo, ["rev-parse", "HEAD"]).strip()
    return f"Changes committed successfully with hash {sha}"


def _index_entries(repo: str, files: list[str]) -> str:
    return _git_text(repo, ["ls-files", "--stage", "--", *files])


def git_add(repo: str, files: list[str]) -> str:
    if not isinstance(files, list) or not files:
        raise ValueError(
            "No files provided to stage. Pass one or more paths, "
            "or ['.'] to stage everything."
        )
    if any(not isinstance(item, str) or not item for item in files):
        raise ValueError("files must contain non-empty strings")
    if files == ["."]:
        before = _index_entries(repo, files)
        _git_text(repo, ["add", "."])
    else:
        top = _git_text(repo, ["rev-parse", "--show-toplevel"]).strip()
        repo_root = Path(top).resolve()
        for item in files:
            try:
                resolved = (repo_root / item).resolve()
            except (OSError, RuntimeError):
                raise ValueError(f"Invalid path: '{item}'") from None
            try:
                resolved.relative_to(repo_root)
            except ValueError:
                raise ValueError(
                    f"Path '{item}' is outside the repository '{repo_root}'"
                ) from None
        before = _index_entries(repo, files)
        _git_text(repo, ["add", "--", *files])
    if _index_entries(repo, files) == before:
        return (
            "No changes were staged: the given paths had nothing new to stage. "
            "git_status shows what is modified or untracked."
        )
    return "Files staged successfully"


def git_reset(repo: str) -> str:
    _git_text(repo, ["reset"])
    return "All staged changes reset"


def git_log(repo: str, max_count: int, start_timestamp: str | None, end_timestamp: str | None) -> str:
    if start_timestamp and start_timestamp.startswith("-"):
        raise ValueError(
            f"Invalid start_timestamp: '{start_timestamp}' - cannot start with '-'"
        )
    if end_timestamp and end_timestamp.startswith("-"):
        raise ValueError(
            f"Invalid end_timestamp: '{end_timestamp}' - cannot start with '-'"
        )
    if isinstance(max_count, bool) or not isinstance(max_count, int) or max_count < 1:
        raise ValueError(f"Invalid max_count: {max_count} - must be at least 1")
    cmd = [
        "log",
        f"-n{max_count}",
        "--date=iso-strict",
        "--format=%H%x1f%an <%ae>%x1f%aI%x1f%B%x1e",
    ]
    if start_timestamp:
        cmd.append(f"--since={start_timestamp}")
    if end_timestamp:
        cmd.append(f"--until={end_timestamp}")
    proc = _git_run(repo, cmd)
    if proc.returncode != 0:
        # A repository with no commits yet: return empty rather than crashing.
        if "does not have any commits yet" in _stderr_text(proc).lower():
            output = ""
        else:
            raise GitToolError(_stderr_text(proc))
    else:
        output = proc.stdout.decode("utf-8", errors="replace")
    entries = []
    for chunk in output.split("\x1e"):
        chunk = chunk.strip("\n")
        if not chunk:
            continue
        fields = chunk.split("\x1f", 3)
        if len(fields) != 4:
            continue
        sha, author, date, message = fields
        date = date.replace("T", " ", 1)
        entries.append(
            f"Commit: {sha}\nAuthor: {author}\nDate: {date}\nMessage: {message}\n"
        )
    if not entries and (start_timestamp or end_timestamp):
        return (
            "Commit history:\n"
            "No commits match the given start_timestamp/end_timestamp. "
            "Omit both to see the latest commits."
        )
    return "Commit history:\n" + "\n".join(entries)


def git_create_branch(repo: str, branch_name: str, base_branch: str | None) -> str:
    branch_name = _reject_option(branch_name, "branch name")
    if base_branch is not None:
        base_branch = _reject_option(base_branch, "base branch")
    short_name = branch_name.removeprefix("refs/heads/")
    proc = _git_run(repo, ["check-ref-format", "--branch", short_name])
    valid = proc.returncode == 0 and proc.stdout.decode("utf-8", errors="replace").strip() == short_name
    if not valid:
        raise ValueError(
            f"Invalid branch name: '{branch_name}' - not a valid git branch name"
        )
    base: str
    if base_branch:
        is_ref = any(
            _git_ok(repo, ["show-ref", "--verify", "--quiet", f"{prefix}{base_branch}"])
            for prefix in ("refs/heads/", "refs/tags/", "refs/remotes/")
        )
        if is_ref:
            base = base_branch
            base_label = f"'{base_branch}'"
        else:
            if not _git_ok(repo, ["rev-parse", "--verify", "--quiet", f"{base_branch}^{{commit}}"]):
                raise ValueError(f"Unknown base branch or commit: '{base_branch}'")
            base = _git_text(repo, ["rev-parse", "--verify", f"{base_branch}^{{commit}}"]).strip()
            base_label = f"commit {base[:7]}"
    else:
        sym = _git_run(repo, ["symbolic-ref", "--quiet", "--short", "HEAD"])
        if sym.returncode == 0:
            base = sym.stdout.decode("utf-8", errors="replace").strip()
            base_label = f"'{base}'"
        else:
            if not _git_ok(repo, ["rev-parse", "--verify", "--quiet", "HEAD"]):
                raise GitToolError("HEAD is unborn")
            base = _git_text(repo, ["rev-parse", "HEAD"]).strip()
            base_label = f"commit {base[:7]}"
    if _git_ok(repo, ["show-ref", "--verify", "--quiet", f"refs/heads/{branch_name}"]):
        raise ValueError(
            f"Cannot create branch '{branch_name}': refs/heads/{branch_name} already exists"
        )
    _git_text(repo, ["branch", branch_name, base])
    return f"Created branch '{branch_name}' from {base_label}"


def git_checkout(repo: str, branch_name: str) -> str:
    branch_name = _reject_option(branch_name, "branch name")
    if not _git_ok(repo, ["rev-parse", "--verify", "--quiet", branch_name]):
        raise GitToolError(f"Ref '{branch_name}' did not resolve to an object")
    proc = _git_run(repo, ["checkout", "--quiet", branch_name, "--"])
    if proc.returncode != 0:
        raise GitToolError(_stderr_text(proc))
    sym = _git_run(repo, ["symbolic-ref", "--quiet", "--short", "HEAD"])
    if sym.returncode == 0:
        return f"Switched to branch '{sym.stdout.decode('utf-8', errors='replace').strip()}'"
    head = _git_text(repo, ["rev-parse", "HEAD"]).strip()[:7]
    return f"HEAD is now detached at {head}"


def _is_ancestor(repo: str, ancestor: str, descendant: str) -> bool:
    proc = _git_run(repo, ["merge-base", "--is-ancestor", ancestor, descendant])
    if proc.returncode == 0:
        return True
    if proc.returncode == 1:
        return False
    raise GitToolError(_stderr_text(proc))


def _merge_failure(repo: str, proc: subprocess.CompletedProcess, what: str) -> str:
    unchanged = "The merge was aborted and the repository is unchanged."
    git_dir = _git_dir(repo)
    error_text = _stderr_text(proc)
    if not (git_dir / "MERGE_HEAD").exists():
        return f"{what} failed. {unchanged} Git reported:\n{error_text}"
    aborted = (
        "The merge was aborted: HEAD and the tracked files are as they were, "
        "but, as with `git merge --abort`, an ignored file the merge "
        "overwrote or a replaced submodule's files are not restored."
    )
    conflicts_proc = _git_run(
        repo, ["diff", _NO_SUBMODULE_STATUS, "--name-only", "--diff-filter=U"]
    )
    conflicts = conflicts_proc.stdout.decode("utf-8", errors="replace").splitlines()
    _git_run(repo, ["merge", "--abort"])
    if conflicts:
        return (
            f"{what} stopped on conflicts in: {', '.join(conflicts)}. {aborted} "
            "Resolve the conflicts by hand."
        )
    return f"{what} failed. {aborted} Git reported:\n{error_text}"


def git_merge(repo: str, source_branch: str, fast_forward_only: bool) -> str:
    source_branch = _reject_option(source_branch, "source branch")
    sym = _git_run(repo, ["symbolic-ref", "--quiet", "--short", "HEAD"])
    if sym.returncode != 0:
        raise ValueError(
            "HEAD is detached; check out the branch to merge into first (git_checkout)"
        )
    target = sym.stdout.decode("utf-8", errors="replace").strip()
    if not _git_ok(repo, ["rev-parse", "--verify", "--quiet", "HEAD"]):
        raise ValueError(f"Branch '{target}' has no commits yet; nothing to merge into")
    git_dir = _git_dir(repo)
    if (git_dir / "MERGE_HEAD").exists():
        raise ValueError("A merge is already in progress; conclude it with git_commit first")
    status = _git_text(
        repo, ["status", "--porcelain", "--untracked-files=no", _NO_SUBMODULE_STATUS]
    )
    if status.strip():
        raise ValueError(
            f"Cannot merge into '{target}': the working tree has uncommitted "
            "changes. Commit or discard them first, so a failed merge can be "
            "undone cleanly."
        )
    source_proc = _git_run(repo, ["rev-parse", "--verify", "--quiet", f"{source_branch}^{{commit}}"])
    if source_proc.returncode != 0:
        raise GitToolError(f"Ref '{source_branch}' did not resolve to an object")
    source = source_proc.stdout.decode("utf-8", errors="replace").strip()
    head = _git_text(repo, ["rev-parse", "HEAD"]).strip()
    if _is_ancestor(repo, source, head):
        return f"Already up to date: '{target}' already contains '{source_branch}'"
    fast_forward = _is_ancestor(repo, head, source)
    if fast_forward_only and not fast_forward:
        raise ValueError(
            f"Cannot fast-forward '{target}' to '{source_branch}': the branches "
            "have diverged. Nothing was changed. Pass fast_forward_only=false "
            "to create a merge commit."
        )
    mode = "--ff-only" if fast_forward_only else "--ff"
    what = f"Merge of '{source_branch}' into '{target}'"
    extra_env = _config_env(
        [(f"branch.{target}.mergeOptions", "")],
        base=int(_git_env().get("GIT_CONFIG_COUNT", "0")),
    )
    proc = _git_run(
        repo,
        [
            "merge", mode, "--commit", "--no-squash", "--no-edit",
            "--no-gpg-sign", "--no-verify-signatures", "--no-log",
            "--no-overwrite-ignore", "-m",
            f"Merge '{source_branch}' into '{target}'", source,
        ],
        env_extra=extra_env,
    )
    if proc.returncode != 0:
        raise ValueError(_merge_failure(repo, proc, what))
    merged = _git_text(repo, ["rev-parse", "HEAD"]).strip()
    if fast_forward:
        return f"Fast-forwarded '{target}' to '{source_branch}' ({merged[:7]})"
    return (
        f"Merged '{source_branch}' into '{target}' with merge commit {merged[:7]}"
    )


def git_show(repo: str, revision: str) -> str:
    revision = _reject_option(revision, "revision")
    if not _git_ok(repo, ["rev-parse", "--verify", "--quiet", revision]):
        raise GitToolError(f"Ref '{revision}' did not resolve to an object")
    type_proc = _git_run(repo, ["cat-file", "-t", revision])
    obj_type = type_proc.stdout.decode("utf-8", errors="replace").strip() if type_proc.returncode == 0 else ""
    if obj_type == "tag":
        revision = _git_text(repo, ["rev-parse", "--verify", f"{revision}^{{}}"]).strip()
        type_proc = _git_run(repo, ["cat-file", "-t", revision])
        obj_type = type_proc.stdout.decode("utf-8", errors="replace").strip()
    if obj_type == "blob":
        data = _git_bytes(repo, ["cat-file", "blob", revision])
        return data.decode("utf-8", errors="replace")
    if obj_type == "tree":
        proc = _git_run(repo, ["ls-tree", revision])
        if proc.returncode != 0:
            raise GitToolError(_stderr_text(proc))
        lines = []
        for line in proc.stdout.decode("utf-8", errors="replace").splitlines():
            if "\t" not in line:
                continue
            meta, name = line.split("\t", 1)
            parts = meta.split()
            kind = parts[1] if len(parts) > 1 else ""
            lines.append(name + "/" if kind == "tree" else name)
        return "\n".join(lines)
    if obj_type != "commit":
        raise ValueError(f"Object {revision} is not a commit, tree or blob")
    header = _git_bytes(
        repo, ["show", "-s", "--format=%H%x00%an <%ae>%x00%ai%x00%B", revision]
    ).decode("utf-8", errors="replace")
    parts = header.split("\x00", 3)
    if len(parts) != 4:
        raise GitToolError("git show returned malformed commit metadata")
    sha, author, date, message = parts
    output = [
        f"commit {sha}\nAuthor: {author}\nDate:   {date}\n"
        + "\n" + "".join(f"    {line}\n" for line in message.rstrip("\n").split("\n"))
    ]
    patch = _git_bytes(
        repo, ["diff-tree", "--no-commit-id", "--patch", "--root", "--first-parent", revision, "--"]
    ).decode("utf-8", errors="replace")
    if patch:
        output.append("\n" + patch if not patch.startswith("\n") else patch)
    return "".join(output)


def git_branch(repo: str, branch_type: str, contains: str | None, not_contains: str | None) -> str:
    if contains is not None:
        if not isinstance(contains, str):
            raise ValueError("contains must be a string")
        if contains.startswith("-"):
            raise FlagInjectionError(
                f"Invalid contains value: '{contains}' - cannot start with '-'"
            )
    if not_contains is not None:
        if not isinstance(not_contains, str):
            raise ValueError("not_contains must be a string")
        if not_contains.startswith("-"):
            raise FlagInjectionError(
                f"Invalid not_contains value: '{not_contains}' - cannot start with '-'"
            )
    if branch_type == "local":
        namespaces = (("refs/heads/", "refs/heads/"),)
    elif branch_type == "remote":
        namespaces = (("refs/remotes/", "refs/remotes/"),)
    elif branch_type == "all":
        namespaces = (("refs/heads/", "refs/heads/"), ("refs/remotes/", "refs/"))
    else:
        raise ValueError(f"Invalid branch type: {branch_type}")
    filters: list[str] = []
    if contains is not None:
        filters += ["--contains", contains]
    if not_contains is not None:
        filters += ["--no-contains", not_contains]
    names: list[str] = []
    for pattern, prefix in namespaces:
        output = _git_text(repo, ["for-each-ref", "--format=%(refname)", *filters, pattern])
        names += [
            ref.removeprefix(prefix)
            for ref in output.split("\n")
            if ref
        ]
    return "\n".join(names)


def git_remote(repo: str) -> str:
    if _remote_url_has_newline(repo):
        raise ValueError(
            "A configured remote URL contains a newline, so the remotes cannot "
            "be listed without risking a credential in it; git refuses such "
            "URLs as well"
        )
    names = sorted(
        filter(None, _git_text(repo, ["remote"]).split("\n")), key=len, reverse=True
    )
    output = _git_text(repo, ["remote", "-v"]).rstrip("\n")
    if not output:
        return "No remotes configured"
    lines = []
    for line in output.split("\n"):
        name = next((n for n in names if line.startswith(n + "\t")), None)
        match = None if name is None else _REMOTE_ENTRY.match(line[len(name) + 1:])
        if name is None or match is None:
            lines.append(REDACTED)
            continue
        url = redact_url(match["url"])
        lines.append(f"{name}\t{url} ({match['direction']}){match['filter'] or ''}")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Tool schemas and dispatch.

REPO_PATH_SCHEMA = {
    "description": "The path to the Git repository.",
    "type": "string",
}
CONTEXT_LINES_SCHEMA = {
    "default": DEFAULT_CONTEXT_LINES,
    "description": (
        "Number of context lines to show around each change. "
        f"Must be at least 0. Defaults to {DEFAULT_CONTEXT_LINES}."
    ),
    "minimum": 0,
    "type": "integer",
}
TIMESTAMP_FORMATS = (
    "Accepts: ISO 8601 format (e.g., '2024-01-15T14:30:25'), relative dates "
    "(e.g., '2 weeks ago', 'yesterday'), or absolute dates (e.g., '2024-01-15', "
    "'Jan 15 2024')"
)


def _tool(name: str, description: str, properties: dict, required: list[str], *, read_only: bool = False, destructive: bool | None = None, idempotent: bool | None = None) -> dict:
    schema = {
        "type": "object",
        "properties": properties,
        "required": required,
    }
    tool = {"name": name, "description": description, "inputSchema": schema}
    if read_only:
        tool["annotations"] = {
            "readOnlyHint": True,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": False,
        }
    elif destructive is not None:
        tool["annotations"] = {
            "readOnlyHint": False,
            "destructiveHint": destructive,
            "idempotentHint": bool(idempotent),
            "openWorldHint": False,
        }
    return tool


GIT_TOOLS = [
    _tool(
        "git_status", "Shows the working tree status",
        {"repo_path": REPO_PATH_SCHEMA}, ["repo_path"], read_only=True,
    ),
    _tool(
        "git_diff_unstaged", "Shows changes in the working directory that are not yet staged",
        {"repo_path": REPO_PATH_SCHEMA, "context_lines": CONTEXT_LINES_SCHEMA},
        ["repo_path"], read_only=True,
    ),
    _tool(
        "git_diff_staged", "Shows changes that are staged for commit",
        {"repo_path": REPO_PATH_SCHEMA, "context_lines": CONTEXT_LINES_SCHEMA},
        ["repo_path"], read_only=True,
    ),
    _tool(
        "git_diff",
        "Shows differences between branches or commits, or across a revision range (main..feature, main...feature)",
        {
            "repo_path": REPO_PATH_SCHEMA,
            "target": {
                "description": (
                    "A branch, tag, commit SHA or relative revision (HEAD~1) "
                    "to diff the working tree against, or a revision range "
                    "(main..feature, main...feature) to diff between"
                ),
                "type": "string",
            },
            "context_lines": CONTEXT_LINES_SCHEMA,
        },
        ["repo_path", "target"], read_only=True,
    ),
    _tool(
        "git_diff_summary",
        "Lists the changed files with their added and deleted line counts, "
        "without any file content, for unstaged changes, staged changes, "
        "or a revision or revision range. Untracked files are not listed",
        {
            "repo_path": REPO_PATH_SCHEMA,
            "scope": {
                "description": (
                    "What to summarize: 'unstaged' (what git_diff_unstaged "
                    "shows), 'staged' (what git_diff_staged shows), or "
                    "'revision' (what git_diff shows for target)"
                ),
                "enum": ["unstaged", "staged", "revision"],
                "type": "string",
            },
            "target": {
                "default": "",
                "description": (
                    "Required with scope 'revision', and refused with any "
                    "other: a branch, tag, commit SHA or relative revision "
                    "(HEAD~1) to compare the working tree with, or a revision "
                    "range (main..feature, main...feature)"
                ),
                "type": "string",
            },
        },
        ["repo_path", "scope"], read_only=True,
    ),
    _tool(
        "git_commit", "Records changes to the repository",
        {
            "repo_path": REPO_PATH_SCHEMA,
            "message": {"description": "The commit message", "type": "string"},
        },
        ["repo_path", "message"], destructive=False, idempotent=False,
    ),
    _tool(
        "git_add", "Adds file contents to the staging area",
        {
            "repo_path": REPO_PATH_SCHEMA,
            "files": {
                "description": (
                    "Paths of the files to stage, relative to the repository "
                    "root or absolute inside it. ['.'] stages everything"
                ),
                "items": {"type": "string"},
                "minItems": 1,
                "type": "array",
            },
        },
        ["repo_path", "files"], destructive=False, idempotent=True,
    ),
    _tool(
        "git_reset", "Unstages all staged changes",
        {"repo_path": REPO_PATH_SCHEMA}, ["repo_path"],
        destructive=True, idempotent=True,
    ),
    _tool(
        "git_log",
        "Shows the commit log, newest commit first. For the latest commits, "
        "pass only repo_path (and optionally max_count). start_timestamp and "
        "end_timestamp are optional filters for a date range: omit them unless "
        "a specific period is asked for, because a range that holds no commits returns none.",
        {
            "repo_path": REPO_PATH_SCHEMA,
            "max_count": {
                "default": 10,
                "description": "Maximum number of commits to show. Must be at least 1.",
                "minimum": 1,
                "type": "integer",
            },
            "start_timestamp": {
                "anyOf": [{"type": "string"}, {"type": "null"}],
                "default": None,
                "description": (
                    "Optional: only show commits at or after this time. "
                    f"Omit for no lower bound. {TIMESTAMP_FORMATS}"
                ),
            },
            "end_timestamp": {
                "anyOf": [{"type": "string"}, {"type": "null"}],
                "default": None,
                "description": (
                    "Optional: only show commits at or before this time. "
                    f"Omit for no upper bound. {TIMESTAMP_FORMATS}"
                ),
            },
        },
        ["repo_path"], read_only=True,
    ),
    _tool(
        "git_create_branch", "Creates a new branch from an optional base branch or commit",
        {
            "repo_path": REPO_PATH_SCHEMA,
            "branch_name": {
                "description": "The name of the new branch to create",
                "type": "string",
            },
            "base_branch": {
                "anyOf": [{"type": "string"}, {"type": "null"}],
                "default": None,
                "description": (
                    "Branch, tag or commit SHA to create the branch from. "
                    "Defaults to the current branch, or to the current commit "
                    "when HEAD is detached"
                ),
            },
        },
        ["repo_path", "branch_name"], destructive=False, idempotent=False,
    ),
    _tool(
        "git_checkout", "Switches branches",
        {
            "repo_path": REPO_PATH_SCHEMA,
            "branch_name": {
                "description": (
                    "The branch to switch to. A tag, commit SHA or "
                    "remote-tracking branch is also accepted, and detaches HEAD"
                ),
                "type": "string",
            },
        },
        ["repo_path", "branch_name"], destructive=True, idempotent=False,
    ),
    _tool(
        "git_merge",
        "Merges a branch into the current branch. Fast-forward only unless "
        "fast_forward_only is false; refuses a dirty working tree, and "
        "aborts a merge that conflicts, restoring HEAD and the tracked "
        "files (as git merge --abort does)",
        {
            "repo_path": REPO_PATH_SCHEMA,
            "source_branch": {
                "description": "Branch, tag or commit to merge into the current branch",
                "type": "string",
            },
            "fast_forward_only": {
                "default": True,
                "description": (
                    "Only fast-forward, failing if the branches have diverged. "
                    "False allows a merge commit"
                ),
                "type": "boolean",
            },
        },
        ["repo_path", "source_branch"], destructive=True, idempotent=True,
    ),
    _tool(
        "git_show",
        "Shows the contents of a commit, or of a file or directory given as <revision>:<path>",
        {
            "repo_path": REPO_PATH_SCHEMA,
            "revision": {
                "description": (
                    "The commit to show: a branch, tag, commit SHA or relative "
                    "revision (HEAD~1). <revision>:<path> shows a file's "
                    "contents or a directory's listing at that revision"
                ),
                "type": "string",
            },
        },
        ["repo_path", "revision"], read_only=True,
    ),
    _tool(
        "git_branch", "List Git branches",
        {
            "repo_path": REPO_PATH_SCHEMA,
            "branch_type": {
                "description": (
                    "Whether to list local branches ('local'), remote branches "
                    "('remote') or all branches('all')."
                ),
                "type": "string",
            },
            "contains": {
                "anyOf": [{"type": "string"}, {"type": "null"}],
                "default": None,
                "description": (
                    "The commit sha that branch should contain. Do not pass "
                    "anything to this param if no commit sha is specified"
                ),
            },
            "not_contains": {
                "anyOf": [{"type": "string"}, {"type": "null"}],
                "default": None,
                "description": (
                    "The commit sha that branch should NOT contain. Do not pass "
                    "anything to this param if no commit sha is specified"
                ),
            },
        },
        ["repo_path", "branch_type"], read_only=True,
    ),
    _tool(
        "git_remote",
        "Lists the repository's remotes with their fetch and push URLs, "
        "like `git remote -v`. Credentials embedded in a URL's userinfo, "
        "query values or fragment are shown as <redacted>; path segments "
        "are shown as configured",
        {"repo_path": REPO_PATH_SCHEMA}, ["repo_path"], read_only=True,
    ),
]


def _make_call_tool(allowed: RepoRoot | None):
    opened: list[str] = []

    def call_tool(name: str, arguments: dict) -> ToolResult | str:
        opened.clear()
        try:
            repo = validate_repo_path(arguments.get("repo_path"), allowed)
            opened.append(repo)
            if name == "git_status":
                return git_status(repo)
            if name == "git_diff_unstaged":
                return git_diff_unstaged(repo, _context_lines(arguments))
            if name == "git_diff_staged":
                return git_diff_staged(repo, _context_lines(arguments))
            if name == "git_diff":
                target = arguments.get("target")
                if not isinstance(target, str):
                    raise ValueError("target must be a string")
                return git_diff(repo, target, _context_lines(arguments))
            if name == "git_diff_summary":
                scope = arguments.get("scope")
                if not isinstance(scope, str):
                    raise ValueError("scope must be a string")
                target = arguments.get("target", "")
                if target is None:
                    target = ""
                if not isinstance(target, str):
                    raise ValueError("target must be a string")
                return git_diff_summary(repo, scope, target)
            if name == "git_commit":
                message = arguments.get("message")
                if not isinstance(message, str):
                    raise ValueError("message must be a string")
                return git_commit(repo, message)
            if name == "git_add":
                files = arguments.get("files")
                return git_add(repo, files)
            if name == "git_reset":
                return git_reset(repo)
            if name == "git_log":
                max_count = arguments.get("max_count", 10)
                start = arguments.get("start_timestamp")
                end = arguments.get("end_timestamp")
                if start is not None and not isinstance(start, str):
                    raise ValueError("start_timestamp must be a string or null")
                if end is not None and not isinstance(end, str):
                    raise ValueError("end_timestamp must be a string or null")
                return git_log(repo, max_count, start, end)
            if name == "git_create_branch":
                branch_name = arguments.get("branch_name")
                base = arguments.get("base_branch")
                if not isinstance(branch_name, str):
                    raise ValueError("branch_name must be a string")
                if base is not None and not isinstance(base, str):
                    raise ValueError("base_branch must be a string or null")
                return git_create_branch(repo, branch_name, base)
            if name == "git_checkout":
                branch_name = arguments.get("branch_name")
                if not isinstance(branch_name, str):
                    raise ValueError("branch_name must be a string")
                return git_checkout(repo, branch_name)
            if name == "git_merge":
                source = arguments.get("source_branch")
                ff = arguments.get("fast_forward_only", True)
                if not isinstance(source, str):
                    raise ValueError("source_branch must be a string")
                if not isinstance(ff, bool):
                    raise ValueError("fast_forward_only must be a boolean")
                return git_merge(repo, source, ff)
            if name == "git_show":
                revision = arguments.get("revision")
                if not isinstance(revision, str):
                    raise ValueError("revision must be a string")
                return git_show(repo, revision)
            if name == "git_branch":
                branch_type = arguments.get("branch_type")
                if not isinstance(branch_type, str):
                    raise ValueError("branch_type must be a string")
                contains = arguments.get("contains")
                not_contains = arguments.get("not_contains")
                if contains is not None and not isinstance(contains, str):
                    raise ValueError("contains must be a string or null")
                if not_contains is not None and not isinstance(not_contains, str):
                    raise ValueError("not_contains must be a string or null")
                return git_branch(repo, branch_type, contains, not_contains)
            if name == "git_remote":
                return git_remote(repo)
            raise ToolError(f"Unknown tool: {name}")
        except ToolError:
            raise
        except (ValueError, FlagInjectionError, GitToolError, OSError) as exc:
            raise ToolError(redact_error(str(exc), opened)) from None
        except Exception as exc:  # noqa: BLE001
            raise ToolError(redact_error(f"{type(exc).__name__}: {exc}", opened)) from None

    return call_tool


def make_server(allowed: RepoRoot | None = None) -> MCPServer:
    if allowed is not None:
        record_root(allowed)
        instructions = (
            f"This server is confined to the Git repository at {allowed.resolved}. "
            "Pass exactly that path as repo_path to every tool: a path outside "
            "that repository is refused."
        )
    else:
        instructions = ""
    return MCPServer(
        name="mcp-git",
        version="2027.1.2",
        tools=GIT_TOOLS,
        call_tool=_make_call_tool(allowed),
        instructions=instructions,
    )


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="NoPass stdlib git MCP server")
    parser.add_argument("--repository", "-r", type=str)
    parser.add_argument("-v", "--verbose", action="count", default=0)
    parser.add_argument("--transport", choices=["stdio"], default="stdio")
    args = parser.parse_args(argv)
    allowed = None
    if args.repository:
        try:
            allowed = RepoRoot(args.repository)
        except ValueError as exc:
            parser.error(str(exc))
    make_server(allowed).serve()


if __name__ == "__main__":
    main()
