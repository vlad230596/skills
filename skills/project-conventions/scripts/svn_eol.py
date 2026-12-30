"""Переносы строк в SVN-проекте по правилу line-endings из rules.toml. Только stdlib (Python 3.11+).

    python svn_eol.py [PROJECT]          # показать план, ничего не менять
    python svn_eol.py [PROJECT] --apply  # выполнить; коммит — отдельно, вручную

PROJECT — корень рабочей копии. Маски дописываются в svn:auto-props корня, свои маски проекта сохраняются.
Файлы под маски получают svn:eol-style; смешанные переносы выравниваются. Двоичные файлы, externals и папки
eol_skip не трогаются.
"""

import argparse
import locale
import re
import subprocess
import sys
import tempfile
import tomllib
from pathlib import Path

from check import DEFAULT_RULES, parse_auto_props, svn_auto_props, svn_files, svn_output, svn_without_eol


def svn(root: Path, *args: str) -> None:
    r = subprocess.run(["svn", *args], cwd=root, capture_output=True)
    if r.returncode:
        raise SystemExit(f"svn {args[0]}: {r.stderr.decode(errors='replace')}")


def passable(name: str) -> bool:
    """svn под Windows принимает имена только в системной кодировке (--encoding на --targets не действует)."""
    try:
        name.encode(locale.getencoding())
    except UnicodeEncodeError:
        return False
    return True


def is_mixed(data: bytes) -> bool:
    return len(set(re.findall(rb"\r\n|\r|\n", data))) > 1


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("project", nargs="?", default=".")
    ap.add_argument("--apply", action="store_true")
    args = ap.parse_args()
    root = Path(args.project).resolve()
    if not (root / ".svn").exists():
        raise SystemExit(f"{root} — не корень рабочей копии SVN")

    rule = next(r for r in tomllib.loads(DEFAULT_RULES.read_text(encoding="utf-8"))["rule"] if r["id"] == "line-endings")
    want = parse_auto_props(rule["svn_auto_props"])
    skip = rule.get("eol_skip", [])

    have = svn_auto_props(root)
    lacking = {m: p for m, p in want.items() if m not in have}
    missing = svn_without_eol(root, want, skip)
    manual = [f for f in missing if not passable(f)]
    missing = {f: style for f, style in missing.items() if f not in manual}
    mixed = [f for f in missing if is_mixed((root / f).read_bytes())]
    dirty = [f for f, state in svn_files(root, []).items() if state not in ("normal", "added")]

    print(f"svn:auto-props: дописать масок {len(lacking)}")
    print(f"svn:eol-style: поставить на {len(missing)} файлов")
    for name, style in missing.items():
        print(f"    {style:6} {name}{'  (смешанные переносы, выровнять)' if name in mixed else ''}")
    if manual:
        print("поставить svn:eol-style=native вручную (TortoiseSVN): svn не примет эти имена из командной строки")
        for name in manual:
            print(f"    {name}")
    if dirty:
        print(f"незакоммиченные правки: {', '.join(dirty)}")
    if not args.apply:
        return 0
    if dirty:
        raise SystemExit("сначала закоммить или отложи правки: смена переносов должна идти отдельным коммитом")

    if lacking:
        own = svn_output(root, "propget", "--strict", "svn:auto-props", ".").decode("utf-8")
        lines = own.splitlines() + [f"{m} = {p}" for m, p in lacking.items()]
        svn(root, "propset", "svn:auto-props", "\n".join(lines) + "\n", ".")
    for name, style in missing.items():
        path = root / name
        if name in mixed:
            path.write_bytes(re.sub(rb"\r\n|\r|\n", b"\r\n" if style == "CRLF" else b"\n", path.read_bytes()))
    with tempfile.TemporaryDirectory() as tmp:
        targets = Path(tmp) / "targets.txt"
        for style in sorted(set(missing.values())):
            names = [n + ("@" if "@" in n else "") for n, st in missing.items() if st == style]
            targets.write_text("\n".join(names) + "\n", encoding=locale.getencoding())
            svn(root, "propset", "svn:eol-style", style, "--targets", str(targets))
    print("готово, проверь `svn diff` и закоммить")
    return 0


if __name__ == "__main__":
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    sys.exit(main())
