"""Проверка проекта на соответствие rules.toml. Только stdlib (Python 3.11+).

    python check.py [PROJECT]          # один проект (по умолчанию — текущая папка)
    python check.py --all <папка>     # каждая подпапка — отдельный проект, сводка
    python check.py --workspace <папка>  # мусор между проектами и в корне диска (только показывает)
    python check.py --json PROJECT     # машинный вывод
    python check.py --rules X.toml ... # другой файл правил (или env PROJECT_CONVENTIONS_RULES)

Код выхода: 0 — нарушений нет, 1 — есть хотя бы одно error (с --workspace — любая находка), 2 — ошибка запуска.
Glob'ы сравниваются с именами в корне проекта с учётом регистра (Windows иначе путает Docs и docs).
"""

import argparse
import fnmatch
import json
import os
import re
import stat
import subprocess
import sys
import tomllib
from dataclasses import asdict, dataclass, field
from pathlib import Path

DEFAULT_RULES = Path(__file__).resolve().parent.parent / "rules.toml"


@dataclass
class Result:
    id: str
    title: str
    severity: str
    status: str  # ok | fail | n/a
    problems: list[str] = field(default_factory=list)


def matches(names: list[str], pattern: str) -> list[str]:
    return [n for n in names if fnmatch.fnmatchcase(n, pattern)]


def check_limits(item: dict, text: str) -> list[str]:
    problems = []
    name = item["file"]
    lines = len(text.splitlines())
    if "max_lines" in item and lines > item["max_lines"]:
        problems.append(f"{name}: {lines} строк, максимум {item['max_lines']}")
    size = len(text.encode("utf-8"))
    if "max_bytes" in item and size > item["max_bytes"]:
        problems.append(f"{name}: {size} байт, максимум {item['max_bytes']}")
    if "max_cyrillic" in item:
        letters = re.findall(r"[^\W\d_]", text)
        cyr = sum(1 for ch in letters if "Ѐ" <= ch <= "ӿ")
        share = cyr / len(letters) if letters else 0.0
        if share > item["max_cyrillic"]:
            problems.append(f"{name}: кириллица {share:.0%} букв — не на английском")
    return problems


def vcs_ignores(root: Path, name: str) -> bool:
    """True, если путь исключён из git/SVN или проект не под версионированием."""
    parents = (root, *root.parents)
    if any((p / ".git").exists() for p in parents):
        # проверяем файл внутри: у папки со своим .gitignore «*» сама папка исключённой не считается
        probe = ["git", "check-ignore", "-q", f"{name}/probe" if (root / name).is_dir() else name]
        return subprocess.run(probe, cwd=root, capture_output=True).returncode == 0
    if any((p / ".svn").exists() for p in parents):
        out = subprocess.run(["svn", "status", "--no-ignore", "--depth", "empty", name], cwd=root, capture_output=True)
        return out.stdout.startswith(b"I")
    return True


def check_rule(root: Path, names: list[str], rule: dict) -> Result:
    res = Result(rule["id"], rule["title"], rule.get("severity", "error"), "ok")

    applies = rule.get("applies_if_any", [])
    if applies and not any(matches(names, p) for p in applies):
        res.status = "n/a"
        return res

    for pattern in rule.get("require", []):
        if not matches(names, pattern):
            res.problems.append(f"нет {pattern}")

    allow = set(rule.get("allow", []))
    for pattern in rule.get("forbid", []):
        for name in matches(names, pattern):
            if name not in allow:
                res.problems.append(f"лишнее: {name}")

    for item in rule.get("forbid_text", []):
        path = root / item["file"]
        if path.is_file():
            text = path.read_text(encoding="utf-8", errors="replace")
            if re.search(item["pattern"], text, re.MULTILINE):
                res.problems.append(f"{item['file']}: {item.get('message', item['pattern'])}")

    for item in rule.get("file_limits", []):
        path = root / item["file"]
        if path.is_file():
            res.problems += check_limits(item, path.read_text(encoding="utf-8", errors="replace"))

    for name in rule.get("vcs_ignored", []):
        if (root / name).exists() and not vcs_ignores(root, name):
            res.problems.append(f"{name} не исключена из git/SVN")

    if res.problems:
        res.status = "fail"
    return res


def check_project(root: Path, rules: list[dict]) -> list[Result]:
    names = sorted(os.listdir(root))
    return [check_rule(root, names, r) for r in rules]


def check_workspace(base: Path, junk: list[str]) -> dict[str, list[str]]:
    """Посторонние файлы и папки в папке с проектами и в корне её диска."""
    found = {}
    for folder in dict.fromkeys([base, Path(base.anchor)]):
        problems = []
        for entry in sorted(os.scandir(folder), key=lambda e: e.name.lower()):
            attributes = getattr(entry.stat(follow_symlinks=False), "st_file_attributes", 0)
            if attributes & (stat.FILE_ATTRIBUTE_HIDDEN | stat.FILE_ATTRIBUTE_SYSTEM) or entry.name.startswith("."):
                continue
            path = Path(entry.path)
            if not entry.is_dir():
                problems.append(f"файл: {entry.name}")
            elif any(matches([entry.name], p) for p in junk):
                problems.append(f"похоже на мусор: {entry.name}/")
            elif folder == base and not (path / ".git").exists() and not (path / ".svn").exists():
                problems.append(f"не под git/SVN: {entry.name}/")
        found[str(folder)] = problems
    return found


def has_errors(results: list[Result]) -> bool:
    return any(r.status == "fail" and r.severity == "error" for r in results)


def print_project(root: Path, results: list[Result]) -> None:
    print(f"{root}")
    for r in results:
        mark = {"ok": "  ok ", "n/a": "  -- ", "fail": "  ERR" if r.severity == "error" else "  WRN"}[r.status]
        print(f"{mark} {r.id}: {r.title}")
        for p in r.problems:
            print(f"        {p}")


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("project", nargs="?", default=".")
    ap.add_argument("--all", action="store_true", help="PROJECT — папка с проектами, проверить каждую подпапку")
    ap.add_argument("--workspace", action="store_true", help="PROJECT — папка с проектами, найти мусор между ними")
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--rules", default=os.environ.get("PROJECT_CONVENTIONS_RULES", DEFAULT_RULES))
    args = ap.parse_args()

    try:
        rules = tomllib.loads(Path(args.rules).read_text(encoding="utf-8"))["rule"]
    except (OSError, tomllib.TOMLDecodeError, KeyError) as e:
        print(f"не удалось прочитать правила {args.rules}: {e}", file=sys.stderr)
        return 2

    base = Path(args.project).resolve()
    if not base.is_dir():
        print(f"нет такой папки: {base}", file=sys.stderr)
        return 2

    if args.workspace:
        junk = [p for r in rules if r["id"] == "no-junk" for p in r["forbid"]]
        found = check_workspace(base, junk)
        if args.json:
            print(json.dumps(found, ensure_ascii=False, indent=2))
        else:
            for folder, problems in found.items():
                print(folder)
                for p in problems or ["чисто"]:
                    print(f"        {p}")
        return 1 if any(found.values()) else 0

    roots = sorted(p for p in base.iterdir() if p.is_dir() and not p.name.startswith((".", "$"))) if args.all else [base]

    report = {str(root): check_project(root, rules) for root in roots}

    if args.json:
        print(json.dumps({k: [asdict(r) for r in v] for k, v in report.items()}, ensure_ascii=False, indent=2))
    else:
        for root, results in report.items():
            print_project(Path(root), results)
        if args.all:
            bad = sum(has_errors(v) for v in report.values())
            print(f"\nпроектов: {len(report)}, с ошибками: {bad}")

    return 1 if any(has_errors(v) for v in report.values()) else 0


if __name__ == "__main__":
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    sys.exit(main())
