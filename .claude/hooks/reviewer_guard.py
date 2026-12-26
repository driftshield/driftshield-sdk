"""The reviewer's read only check: what the reviewer subagent may run and read.

Only a small plain form of a shell command is read, so there is nothing in it for bash to expand or run that this check did not
see. Every path is followed to its real place, links included, and must be inside the clone, or be a long tool output that Claude
Code saved to a file.
"""

from __future__ import annotations

import os
import re
import shlex
from pathlib import Path

import dslib

# bash turns a ~ into a home folder at the start of a word and after = or :
WORD = r"""(?:[A-Za-z0-9_@%+=:,./^-]|(?<![=:\s|;&])(?<!^)~|'[^']*'|"(?:[^"$`\\]|\\[^"$`\\\n])*")+"""
TOKEN = re.compile(rf"[ \t]*(?:(?P<quiet>2>/dev/null|2>&1)(?=[\s|;&]|$)|(?P<join>\|\||&&|[|;\n])|(?P<word>{WORD}))")
READERS = {"cat", "head", "tail", "wc", "ls", "grep", "nl", "stat"}
FOLLOWS_LINKS = {"grep": r"-[^-]*R|--d", "ls": r"-[^-]*L|--d"}  # options that go through links the check has not followed
GIT_READERS = {"diff", "log", "show", "status", "rev-parse", "ls-files", "blame", "cat-file"}
JQ = r"(?is)(?!.*\benv\b).+"
ACCEPT = r"Accept: [\w./+-]+"
GH_OPTIONS = {"-H": ACCEPT, "--header": ACCEPT, "-q": JQ, "--jq": JQ, "-X": "GET", "--method": "GET"}
# TodoWrite keeps the reviewer's own list and SubagentHandback delivers its verdict: neither touches the clone or GitHub.
OTHER_TOOLS = {"TodoWrite", "SubagentHandback"}
ALLOWED = ("The reviewer is read only: cat head tail wc ls grep nl stat, git diff log show status rev-parse ls-files blame cat-file "
           "from the top of the clone, gh api GET on repos/... and ds-check --list. Join them with | && || ;. Put anything with "
           "a special character in single quotes. cd only first, followed by &&, and without `..`.")


def plain_commands(command: str) -> list[tuple[list[str], str]] | None:
    """Each simple command as its words and what joins it to the next, or None when the command is not in the plain form."""
    out, words, at, command = [], [], 0, command.strip(" \t\n")
    while at < len(command):
        m = TOKEN.match(command, at)
        if not m:
            return None
        at = m.end()
        if m["word"]:
            words += shlex.split(m["word"])
        elif m["join"]:
            if words:
                out.append((words, m["join"]))
            words = []
    return out + ([(words, "")] if words else [])


def leads_out(path: str, cwd: str) -> bool:
    """True when a path, with every link followed, is a file the review has no business with."""
    real = Path(os.path.realpath(os.path.join(cwd, path)))
    saved_output = real.is_relative_to(os.path.realpath(Path.home() / ".claude" / "projects")) and "tool-results" in real.parts
    inside = real.is_relative_to(os.path.realpath(dslib.root())) or saved_output
    return not inside and (os.path.lexists(real) or real.parts[1:2] in (("proc",), ("sys",)))


def word_leads_out(word: str, cwd: str) -> bool:
    """An option may hold a path anywhere in it, such as `-f/proc/1/environ` or `--file=link`."""
    return any(leads_out(word[i:], cwd) for i in range(len(word) if word.startswith("-") else 1))


def git_may_run(args: list[str], cwd: str) -> bool:
    if args[:1] == ["-C"] and len(args) > 2:
        cwd, args = os.path.join(cwd, args[1]), args[2:]
    # A folder inside the clone can be a repository the PR brought along, whose settings name programs for git to run.
    at_the_top = os.path.realpath(cwd) == os.path.realpath(dslib.root())
    # git takes a shortened option, so --ou is --output
    writes_or_runs = any(a.startswith(("-o", "--o", "--ext")) and a != "--oneline" for a in args[1:])
    return at_the_top and args[:1] != [] and args[0] in GIT_READERS and not writes_or_runs


def gh_may_run(args: list[str]) -> bool:
    if args[:1] != ["api"]:
        return False
    words = iter(args[1:])
    endpoints = []
    for w in words:
        if w in GH_OPTIONS:
            if not re.fullmatch(GH_OPTIONS[w], next(words, "")):
                return False
        elif w != "--paginate":
            endpoints.append(w)
    return len(endpoints) == 1 and re.fullmatch(r"/?repos/(?!.*\.\./)\S+", endpoints[0]) is not None


def may_run(words: list[str], cwd: str) -> bool:
    name, args = words[0], words[1:]
    if name == "gh":
        return gh_may_run(args)
    if words == ["ds-check", "--list"]:
        return True
    if any(len(w) > 1000 or word_leads_out(w, cwd) for w in args):
        return False
    if name == "git":
        return git_may_run(args, cwd)
    follows_links = name in FOLLOWS_LINKS and any(re.match(FOLLOWS_LINKS[name], w) for w in args)
    reads_a_list_of_paths = name == "wc" and any(w.startswith("--f") for w in args)
    return name in READERS and not follows_links and not reads_a_list_of_paths


def check_bash(command: str, cwd: str) -> str | None:
    commands = plain_commands(command)
    if not commands:
        return ALLOWED
    first, joined = commands[0]
    if first[0] == "cd" and len(first) == 2 and joined == "&&":
        # `cd -` and `cd -P` go elsewhere, and bash reads `link/..` as the link's own folder where the kernel does not
        if first[1].startswith("-") or ".." in Path(first[1]).parts:
            return ALLOWED
        cwd = os.path.join(cwd, first[1])
        if not os.path.isdir(cwd):
            return "That folder is not there."
        commands = commands[1:]
    if leads_out(".", cwd) or not commands or not all(may_run(words, cwd) for words, _ in commands):
        return ALLOWED
    return None


def refusal(tool: str, given: dict, cwd: str) -> str | None:
    """Why the reviewer may not make this tool call, or None when it may."""
    if tool == "Bash":
        return check_bash(given.get("command") or "", cwd)
    if tool in ("Read", "Grep", "Glob"):
        paths = [given.get("file_path") or given.get("path") or "."]
        pattern = given.get("pattern") or ""
        if tool == "Glob":  # the folder before the first wildcard
            paths.append(os.path.join(paths[0], os.path.dirname(re.split(r"[*?\[{]", pattern)[0])))
        climbs = tool == "Glob" and ".." in pattern
        return "Read only the clone." if climbs or any(leads_out(p, cwd) for p in paths) else None
    return None if tool in OTHER_TOOLS else f"The reviewer is read only, so {tool} is not available to it."
