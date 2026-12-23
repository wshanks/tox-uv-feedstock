#!/usr/bin/env python3
"""Compare (and optionally update) recipe.yaml requirements against upstream.

Upstream's pyproject.toml files are fetched from GitHub at the tag matching the
recipe version. For each output:

- ``[build-system].requires`` is compared with the output's ``host`` section
- ``[project].dependencies`` is compared with the output's ``run`` section

The recipe is edited line by line so comments and formatting are preserved.
Only standard-library modules are used (Python >= 3.11 for tomllib).

Examples::

    # report only
    python3 automation/sync_deps.py --recipe recipe/recipe.yaml

    # update the recipe in place
    python3 automation/sync_deps.py --recipe recipe/recipe.yaml --in-place

    # write the updated recipe elsewhere and a markdown report to a file
    python3 automation/sync_deps.py --recipe pr.yaml --output new.yaml --report report.md
"""

from __future__ import annotations

import argparse
import re
import sys
import tomllib
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path

# --- configuration ---------------------------------------------------------

UPSTREAM_REPO = "tox-dev/tox-uv"
# recipe output name -> pyproject.toml path within the upstream repo
OUTPUT_PYPROJECTS = {
    "tox-uv-bare": "pyproject.toml",
    "tox-uv": "meta/pyproject.toml",
}
# PyPI names whose conda-forge package has a different name
PYPI_TO_CONDA = {
    "uv": "python-uv",
}
# conda names never compared, per recipe section
IGNORED = {
    "host": {"python", "pip"},
    "run": {"python"},
}

# --- helpers ---------------------------------------------------------------

PEP508_RE = re.compile(
    r"""^\s*
    (?P<name>[A-Za-z0-9][A-Za-z0-9._-]*)
    \s*(?P<extras>\[[^\]]*\])?
    \s*(?P<spec>[^;@]*?)
    \s*(?P<url>@[^;]*)?
    \s*(?:;(?P<marker>.*))?$""",
    re.VERBOSE,
)
SECTION_RE = re.compile(r"^(?P<indent>\s*)(?P<section>host|run|build):\s*(#.*)?$")
ITEM_RE = re.compile(r"^(?P<indent>\s*)-\s+(?P<body>.*?)\s*(#.*)?$")
PACKAGE_RE = re.compile(r"^\s*(-\s+)?package:\s*$")
NAME_RE = re.compile(r"^\s*name:\s*['\"]?(?P<name>[^'\"\s#]+)")
VERSION_RE = re.compile(r"^\s*version:\s*['\"]?(?P<version>[0-9][^'\"\s#]*)")


def normalize(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def normalize_spec(spec: str) -> frozenset[str]:
    spec = spec.replace(" ", "").strip("()")
    return frozenset(s for s in spec.split(",") if s)


@dataclass
class UpstreamDep:
    conda_name: str
    spec: str
    raw: str
    problem: str | None = None  # set when the dep can't be converted automatically


@dataclass
class RecipeDep:
    line: int
    name: str
    spec: str
    indent: str


@dataclass
class Section:
    items: list[RecipeDep] = field(default_factory=list)
    last_line: int | None = None
    item_indent: str | None = None


def parse_upstream_deps(reqs: list[str]) -> list[UpstreamDep]:
    deps = []
    for raw in reqs:
        m = PEP508_RE.match(raw)
        if not m:
            deps.append(UpstreamDep(raw, "", raw, "could not parse"))
            continue
        name = normalize(m["name"])
        conda_name = PYPI_TO_CONDA.get(name, name)
        spec = (m["spec"] or "").replace(" ", "").strip("()")
        problem = None
        if m["marker"]:
            problem = f"has environment marker `{m['marker'].strip()}`"
        elif m["url"]:
            problem = "is a direct URL reference"
        elif m["extras"]:
            problem = f"requests extras `{m['extras']}`"
        deps.append(UpstreamDep(conda_name, spec, raw, problem))
    return deps


def fetch_pyproject(path: str, ref: str) -> dict:
    url = f"https://raw.githubusercontent.com/{UPSTREAM_REPO}/{ref}/{path}"
    with urllib.request.urlopen(url, timeout=30) as resp:
        return tomllib.loads(resp.read().decode())


def recipe_version(lines: list[str]) -> str:
    """Return the first ``version:`` value in the recipe's context block."""
    in_context = False
    for line in lines:
        if re.match(r"^context:\s*$", line):
            in_context = True
            continue
        if in_context and line and not line[0].isspace():
            break
        if in_context and (m := VERSION_RE.match(line)):
            return m["version"]
    raise SystemExit("could not find context.version in recipe")


def scan_recipe(lines: list[str]) -> dict[tuple[str, str], Section]:
    """Map (output name, section) -> requirement entries with line numbers."""
    sections: dict[tuple[str, str], Section] = {}
    output = None
    expect_name = False
    current: tuple[str, str] | None = None
    current_indent = -1

    for i, line in enumerate(lines):
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        indent = len(line) - len(line.lstrip())

        if current is not None and indent <= current_indent:
            current = None
        if PACKAGE_RE.match(line):
            expect_name = True
            continue
        if expect_name:
            expect_name = False
            if m := NAME_RE.match(line):
                output = m["name"]
                continue
        if m := SECTION_RE.match(line):
            if output is not None:
                current = (output, m["section"])
                current_indent = len(m["indent"])
                sections.setdefault(current, Section())
            continue
        if current is not None and (m := ITEM_RE.match(line)):
            sec = sections[current]
            sec.last_line = i
            sec.item_indent = m["indent"]
            body = m["body"]
            if body.startswith("${{") or body.endswith(":"):
                continue  # expressions / conditionals are left alone
            name, _, spec = body.partition(" ")
            sec.items.append(RecipeDep(i, normalize(name), spec.strip(), m["indent"]))
    return sections


# --- main logic ------------------------------------------------------------


def sync(lines: list[str], ref: str) -> tuple[list[str], list[str], int]:
    """Return (new lines, markdown report lines, number of changes)."""
    sections = scan_recipe(lines)
    output_names = {normalize(n) for n in OUTPUT_PYPROJECTS}
    replace: dict[int, str | None] = {}  # line -> new text, or None to delete
    insert: dict[int, list[str]] = {}  # after line -> new lines
    report: list[str] = []
    changes = 0

    for output, path in OUTPUT_PYPROJECTS.items():
        pyproject = fetch_pyproject(path, ref)
        upstream = {
            "host": parse_upstream_deps(pyproject.get("build-system", {}).get("requires", [])),
            "run": parse_upstream_deps(pyproject.get("project", {}).get("dependencies", [])),
        }
        report.append(f"### `{output}` (upstream `{path}` @ `{ref}`)")
        report.append("")
        rp = pyproject.get("project", {}).get("requires-python")
        if rp:
            report.append(f"- requires-python: `{rp}` (check against `python_min`)")

        for section, deps in upstream.items():
            sec = sections.get((output, section))
            if sec is None:
                report.append(f"- **{section}: section not found in recipe; update by hand**")
                continue
            ignored = IGNORED.get(section, set())
            have = {d.name: d for d in sec.items if d.name not in ignored}
            seen = set()
            for dep in deps:
                name = normalize(dep.conda_name)
                if name in ignored or name in output_names:
                    continue  # python/pip, or a pin_subpackage of another output
                seen.add(name)
                if dep.problem:
                    report.append(f"- **{section}: `{dep.raw}` {dep.problem}; update by hand**")
                    continue
                new_entry = f"{dep.conda_name} {dep.spec}".rstrip()
                cur = have.get(name)
                if cur is None:
                    changes += 1
                    report.append(f"- {section}: add `{new_entry}` (verify the conda-forge name)")
                    insert.setdefault(sec.last_line, []).append(f"{sec.item_indent}- {new_entry}\n")
                elif normalize_spec(cur.spec) != normalize_spec(dep.spec):
                    changes += 1
                    old_entry = f"{cur.name} {cur.spec}".rstrip()
                    report.append(f"- {section}: `{old_entry}` → `{new_entry}`")
                    replace[cur.line] = f"{cur.indent}- {new_entry}\n"
            for name, cur in have.items():
                if name not in seen:
                    changes += 1
                    report.append(
                        f"- {section}: remove `{name} {cur.spec}`".rstrip()
                        + " (not in upstream; keep it if it is a conda-only need)"
                    )
                    replace[cur.line] = None
        report.append("")

    if changes == 0:
        report.append("No requirement changes needed.")

    new_lines: list[str] = []
    for i, line in enumerate(lines):
        if i in replace:
            if replace[i] is not None:
                new_lines.append(replace[i])
        else:
            new_lines.append(line)
        new_lines.extend(insert.get(i, []))
    return new_lines, report, changes


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--recipe", type=Path, default=Path("recipe/recipe.yaml"))
    parser.add_argument("--ref", help="upstream git ref (default: the recipe version)")
    parser.add_argument("--in-place", action="store_true", help="rewrite --recipe")
    parser.add_argument("--output", type=Path, help="write the updated recipe here")
    parser.add_argument("--report", type=Path, help="write the markdown report here")
    parser.add_argument("--print-version", action="store_true", help="print the recipe version and exit")
    args = parser.parse_args()

    lines = args.recipe.read_text().splitlines(keepends=True)
    version = recipe_version(lines)
    if args.print_version:
        print(version)
        return 0

    new_lines, report, changes = sync(lines, args.ref or version)
    text = "\n".join(report) + "\n"
    if args.report:
        args.report.write_text(text)
    else:
        sys.stdout.write(text)
    if args.output:
        args.output.write_text("".join(new_lines))
    if args.in_place:
        args.recipe.write_text("".join(new_lines))
    print(f"{changes} change(s)", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
