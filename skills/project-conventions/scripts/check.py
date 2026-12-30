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
import xml.etree.ElementTree as ET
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


def vcs_of(root: Path) -> str | None:
    for p in (root, *root.parents):
        if (p / ".git").exists():
            return "git"
        if (p / ".svn").exists():
            return "svn"
    return None


def parse_auto_props(text: str) -> dict[str, str]:
    """{маска: свойства} из svn:auto-props."""
    pairs = (line.split("=", 1) for line in text.splitlines() if "=" in line and not line.lstrip().startswith("#"))
    return {pattern.strip(): props.strip() for pattern, props in pairs}


def eol_style_for(name: str, masks: dict[str, str]) -> str | None:
    """svn:eol-style, который файл получил бы по маскам."""
    for pattern, props in masks.items():
        if fnmatch.fnmatchcase(name.lower(), pattern.lower()):
            for prop in props.split(";"):
                if prop.strip().startswith("svn:eol-style="):
                    return prop.split("=", 1)[1].strip()
    return None


def svn_output(root: Path, *args: str) -> bytes:
    return subprocess.run(["svn", *args], cwd=root, capture_output=True).stdout


def svn_auto_props(root: Path) -> dict[str, str]:
    """Маски auto-props, действующие в корне проекта, вместе с унаследованными."""
    out = svn_output(root, "propget", "svn:auto-props", "--show-inherited-props", "--xml", ".")
    props = ET.fromstring(out).iter("property") if out.strip() else []
    return {k: v for p in props for k, v in parse_auto_props(p.text or "").items()}


def svn_files(root: Path, skip: list[str]) -> dict[str, str]:
    """{файл под версионированием: статус}, без externals, папок из skip и двоичных файлов."""
    files = {}
    for entry in ET.fromstring(svn_output(root, "status", "-v", "--ignore-externals", "--xml", ".")).iter("entry"):
        state = entry.find("wc-status").get("item")
        path = Path(entry.get("path"))
        if state in ("unversioned", "ignored", "external", "deleted", "missing", "none") or set(path.parts) & set(skip):
            continue
        if (root / path).is_file():
            files[path.as_posix()] = state
    return files


def svn_without_eol(root: Path, masks: dict[str, str], skip: list[str]) -> dict[str, str]:
    """{файл: нужный eol-style} для файлов под маски, у которых svn:eol-style не задан."""
    out = svn_output(root, "propget", "-R", "--xml", "svn:eol-style", ".")
    # propget -R пишет в XML абсолютные пути, status — относительные
    done = {Path(t.get("path")) for t in ET.fromstring(out).iter("target")} if out.strip() else set()
    missing = {}
    for name in svn_files(root, skip):
        style = eol_style_for(name.rsplit("/", 1)[-1], masks)
        if style and not {Path(name), root / name} & done and b"\0" not in (root / name).read_bytes():
            missing[name] = style
    return missing


def check_line_endings(root: Path, rule: dict) -> list[str]:
    vcs = vcs_of(root)
    if vcs == "git":
        out = subprocess.run(["git", "check-attr", "text", "--", "probe.txt"], cwd=root, capture_output=True, text=True)
        return [] if out.stdout.strip().endswith((": auto", ": set")) else ["нет `* text=auto` в .gitattributes"]
    if vcs == "svn":
        problems = []
        want = parse_auto_props(rule["svn_auto_props"])
        have = svn_auto_props(root)
        lacking = [m for m in want if m not in have]
        if lacking:
            problems.append(f"svn:auto-props корня: нет масок {len(lacking)} из {len(want)}")
        missing = svn_without_eol(root, want, rule.get("eol_skip", []))
        if missing:
            problems.append(f"без svn:eol-style файлов: {len(missing)} (например, {', '.join(list(missing)[:3])})")
        return problems
    return []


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

    if rule.get("line_endings"):
        if vcs_of(root) is None:
            res.status = "n/a"
        res.problems += check_line_endings(root, rule)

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
