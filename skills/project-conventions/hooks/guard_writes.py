"""PreToolUse-хук: замечает новые файлы не на своём месте (правила — global/agent-files.md). Только stdlib.

    python guard_writes.py          # предупреждать: агент получает замечание, вызов выполняется
    python guard_writes.py --deny   # запрещать вызов

Место считается правильным, если путь лежит в папке проекта сессии, в любой рабочей копии git/SVN,
во временной папке или в ~/.claude. Уже существующие файлы не проверяются — это правка, а не мусор.
Write проверяется точно. Bash/PowerShell — по очевидным признакам (перенаправление, -o/-OutFile, cp, mv,
mkdir, touch, tee); пути с переменными и записи изнутри программ хук не видит.

Срабатывания пишутся в ~/.claude/guard-writes.log. Любая внутренняя ошибка пропускает вызов.
"""

import fnmatch
import json
import os
import re
import shlex
import sys
import tempfile
from datetime import datetime
from pathlib import Path

LOG = Path.home() / ".claude" / "guard-writes.log"
BACKUP_NAMES = ["*.bak", "*.orig", "*.old", "*_backup", "*_backup.*", "*-backup", "*-backup.*"]
OUTPUT_FLAGS = {"-o", "--output", "-outfile", "-filepath", "-destination"}
COPY = {"cp", "mv", "copy", "move", "copy-item", "move-item"}
CREATE = {"mkdir", "touch", "tee", "md"}
SEPARATORS = set("();|&")


def to_path(raw: str, cwd: Path) -> Path | None:
    """Аргумент команды -> абсолютный путь; None, если понять его нельзя."""
    raw = re.sub(r"^(\$HOME|\$\{HOME\}|\$env:USERPROFILE|~)(?=[/\\]|$)", lambda _: str(Path.home()), raw)
    if not raw or raw.startswith("-") or any(c in raw for c in "$`*?%") or "://" in raw:
        return None
    if os.name == "nt":
        if raw.lower() in ("nul", "con") or raw.startswith("/dev/"):
            return None
        if raw == "/tmp" or raw.startswith("/tmp/"):
            raw = tempfile.gettempdir() + raw[4:]
        elif m := re.match(r"^/([a-zA-Z])(/.*)?$", raw):  # /d/x из Git Bash
            raw = f"{m[1]}:{m[2] or '/'}"
        elif raw.startswith("/"):
            return None
    elif raw.startswith("/dev/"):
        return None
    return Path(os.path.abspath(cwd / raw))


def shell_targets(command: str, cwd: Path, powershell: bool) -> list[Path]:
    # тела heredoc и here-string — данные, а не команды
    command = re.sub(r"<<-?\s*(['\"]?)(\w+)\1([^\n]*)\n.*?\n\s*\2(?=\n|$)", r"\3", command, flags=re.DOTALL)
    command = re.sub(r"@(['\"])\r?\n.*?\n\1@", "''", command, flags=re.DOTALL)
    command = command.replace("`\n" if powershell else "\\\n", " ").replace("\n", " ; ")

    lexer = shlex.shlex(command, posix=True, punctuation_chars=True)
    lexer.whitespace_split = True
    lexer.commenters = ""
    if powershell:
        lexer.escape = ""

    commands: list[list[str]] = [[]]
    for token in lexer:
        if token and set(token) <= SEPARATORS:
            commands.append([])
        else:
            commands[-1].append(token)

    targets = []
    for words in commands:
        args, raw = [], []
        i = 0
        while i < len(words):
            word, following = words[i], words[i + 1] if i + 1 < len(words) else None
            if following is not None and word in (">", ">>", ">|", "&>", "&>>"):
                raw.append(following)
                i += 2
            elif word and set(word) <= set("<>&|"):  # < file, 2>&1
                i += 2
            else:
                args.append(word)
                i += 1
        if args:
            name = args[0].lower()
            plain = [a for a in args[1:] if not a.startswith("-")]
            if name in ("cd", "set-location", "pushd") and plain:
                cwd = to_path(plain[0], cwd) or cwd
                continue
            if name in COPY and len(plain) > 1:
                raw.append(plain[-1])
            elif name in CREATE:
                raw += plain
            raw += [args[k + 1] for k in range(1, len(args) - 1) if args[k].lower() in OUTPUT_FLAGS]
        targets += [p for r in raw if (p := to_path(r, cwd))]
    return targets


def is_inside(path: Path, root: Path) -> bool:
    try:
        return os.path.commonpath([os.path.normcase(path), os.path.normcase(root)]) == os.path.normcase(root)
    except ValueError:  # разные диски
        return False


def problem(path: Path, project: Path) -> str | None:
    if path.is_file():
        return None
    # realpath раскрывает короткие имена Windows (VLAD~1.MOK) и junction'ы
    path = Path(os.path.realpath(path))
    free = [Path(tempfile.gettempdir()), Path.home() / ".claude"]
    if os.name != "nt":
        free.append(Path("/tmp"))
    if any(is_inside(path, Path(os.path.realpath(r))) for r in free):
        return None
    in_project = is_inside(path, Path(os.path.realpath(project)))
    if not in_project and not any((p / ".git").exists() or (p / ".svn").exists() for p in (path, *path.parents)):
        return f"{path} is outside the project and outside any git/SVN working copy"
    if ".scratch" not in path.parts and any(fnmatch.fnmatch(path.name.lower(), g) for g in BACKUP_NAMES):
        return f"{path} looks like a backup copy"
    return None


def main() -> None:
    deny = "--deny" in sys.argv[1:]
    event = json.loads(sys.stdin.buffer.read().decode("utf-8"))
    tool, data = event["tool_name"], event["tool_input"]
    cwd = Path(event.get("cwd") or os.getcwd())
    project = Path(os.environ.get("CLAUDE_PROJECT_DIR") or cwd)

    if tool == "Write":
        targets = [p for p in [to_path(data["file_path"], cwd)] if p]
    elif tool in ("Bash", "PowerShell"):
        targets = shell_targets(data["command"], cwd, tool == "PowerShell")
    else:
        return

    problems = list(dict.fromkeys(m for p in targets if (m := problem(p, project))))
    if not problems:
        return

    text = (
        "File placement: " + "; ".join(problems) + ". Use the session scratchpad for throwaway files, .scratch/ in the "
        "project root for files that may be useful later, and version control or a patch in .scratch/ instead of backup "
        "copies. If the user named this location, "
        + ("ask them to create it or to relax the hook." if deny else "carry on; otherwise move the file.")
    )
    output = {"hookEventName": "PreToolUse"}
    if deny:
        output |= {"permissionDecision": "deny", "permissionDecisionReason": text}
    else:
        output["additionalContext"] = text
    print(json.dumps({"hookSpecificOutput": output}))

    with LOG.open("a", encoding="utf-8") as log:
        for p in problems:
            log.write(f"{datetime.now():%Y-%m-%d %H:%M}\t{'deny' if deny else 'warn'}\t{tool}\t{project}\t{p}\n")


if __name__ == "__main__":
    try:
        main()
    except Exception as e:  # сломанный хук не должен мешать работе
        print(f"guard_writes: {e!r}", file=sys.stderr)
