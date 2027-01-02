"""Input discovery and the compile pipeline shared by every command."""

from __future__ import annotations

import os
import re
import sys
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from . import layout
from .measure import model_json
from .model import Schema
from .parser import compile_sources, syntax_of
from .targets import has_table, vendored

SCHEMA_SUFFIXES = (".txt", ".dbml")


class SourceError(ValueError):
    """A schema file that can't be read as text. ``path`` and ``reason`` are set when one file is at fault."""

    def __init__(self, message: str, path: str | None = None, reason: str | None = None):
        super().__init__(message)
        self.path, self.reason = path, reason


NOT_UTF8 = "not valid UTF-8 text (save the file as UTF-8)"


def read_source(f: Path) -> str:
    try:
        return f.read_text(encoding="utf-8")
    except UnicodeDecodeError:
        p = display_path(f)
        raise SourceError(f"{p}: {NOT_UTF8}", path=p, reason=NOT_UTF8) from None


def is_notes(name: str, text: str) -> bool:
    """A non-empty .txt with no table that isn't DBML: a README or notes file, not a schema.

    Folders skip these on disk (``discover``) and at a git ref (``diff.sources_at_ref``) alike."""
    return (
        name.lower().endswith(".txt") and bool(text.strip()) and not has_table(text) and syntax_of(name, text) != "dbml"
    )


def _is_notes(f: Path) -> bool:
    return f.suffix.lower() == ".txt" and is_notes(f.name, f.read_text(encoding="utf-8", errors="replace"))


def _schema_files(folder: Path):
    """Schema-suffixed files under ``folder``, not descending into dot-folders or VENDOR ones (.venv, node_modules)."""
    for d, dirs, names in os.walk(folder):
        dirs[:] = [n for n in dirs if not vendored((n,))]
        for n in names:
            f = Path(d, n)
            if f.suffix.lower() in SCHEMA_SUFFIXES and f.is_file():
                yield f


def discover(inputs: list[Path], skipped: list[Path] | None = None) -> list[Path]:
    """Expand directories to every ``*.txt`` and ``*.dbml`` beneath them (recursive, sorted).

    Dot-folders, ``node_modules``, ``venv`` and ``dbt_packages`` below a folder aren't searched. A folder's notes
    files (see ``_is_notes``) are left out, and added to ``skipped`` when given;
    a file named in ``inputs`` is always kept, so a broken schema named on the command line still errors.
    """
    files: list[Path] = []
    for p in inputs:
        if p.is_dir():
            for f in sorted(_schema_files(p)):
                if not _is_notes(f):
                    files.append(f)
                elif skipped is not None:
                    skipped.append(f)
        elif p.exists():
            if p.suffix.lower() == ".json":  # parsed as QuickDBD it would give an error per line
                raise SourceError(
                    f"{display_path(p)} is JSON, not a schema file. For a dbt manifest, generate the schema "
                    f"first: qdbd import dbt {p} -o erd/ (see qdbd import dbt --help)"
                )
            files.append(p)
        else:
            raise FileNotFoundError(f"no such file or directory: {p}")
    seen: set[Path] = set()
    out = []
    for f in files:
        r = f.resolve()
        if r not in seen:
            seen.add(r)
            out.append(f)
    return out


def display_path(p: Path) -> str:
    cwd = Path.cwd().resolve()
    if cwd == Path(cwd.anchor):  # relative to / would just drop the leading slash
        return str(p.resolve())
    try:
        return str(p.resolve().relative_to(cwd))
    except ValueError:
        return str(p)


@dataclass
class Project:
    inputs: list[Path]
    files: list[Path]
    sidecar: Path

    @classmethod
    def open(cls, inputs: list[Path], sidecar: Path | None = None) -> Project:
        skipped: list[Path] = []
        files = discover(inputs, skipped)
        for f in skipped:
            print(f"warning: skipped {display_path(f)}: no tables, so not a schema file", file=sys.stderr)
        if not files:
            msg = "no .txt or .dbml schema files found in: " + ", ".join(map(str, inputs))
            dbt = [m for p in inputs for m in (p / "manifest.json", p / "target" / "manifest.json") if m.is_file()]
            if dbt:
                msg += f". For a dbt project, generate them first: qdbd import dbt {dbt[0]} -o erd/"
            raise FileNotFoundError(msg)
        return cls(inputs, files, sidecar or layout.default_sidecar(files, inputs))

    def sources(self, overrides: dict[Path, str] | None = None) -> list[tuple[str, str]]:
        """``overrides``: text to use instead of a file on disk, by resolved path (an editor's unsaved buffer)."""
        over = {p.resolve(): t for p, t in (overrides or {}).items()}
        return [(display_path(f), over[f.resolve()] if f.resolve() in over else read_source(f)) for f in self.files]

    def compile(self, overrides: dict[Path, str] | None = None) -> Schema:
        return compile_sources(self.sources(overrides))

    def build(
        self,
        schema: Schema,
        reset: bool = False,
        select: str | None = None,
        by_group: bool = False,
        annotate: Callable[[dict], object] | None = None,
    ) -> tuple[dict, dict]:
        """Returns (model, positions) with positions keyed by table id as [x, y].

        ``annotate`` changes the model before selection and layout (``diff.annotate_model`` adds removed tables and
        columns, so they must be laid out at their drawn size). ``select`` is a dbt-style selector expression (see
        ``select_model``); unselected tables are dropped.
        """
        model = model_json(schema)
        if annotate:
            annotate(model)
        if select:
            model = select_model(model, select)
        if by_group:  # fresh grouped layout; saved positions are ignored
            model["regions"] = True
            pos = layout.group_layout(model["tables"], model["rels"])
            return model, {k: [v[0], v[1]] for k, v in pos.items()}
        side = {} if reset else layout.read_sidecar(self.sidecar)
        pos = layout.resolve_positions(model, side, schema.layout, reset=reset)
        return model, {k: [v[0], v[1]] for k, v in pos.items()}

    def save_positions(self, model: dict, positions: dict, keep_missing: bool = False) -> None:
        """Writes the model's positions. ``keep_missing`` keeps the file's entries for tables not in the model, so
        a table that's gone for a moment (deleted then undone, a file mid-save) comes back where it was (#316)."""
        by_name = {
            t["name"]: tuple(positions[t["id"]])
            for t in model["tables"]
            if t["id"] in positions and t.get("diff", {}).get("state") != "removed"  # gone, only drawn by a diff
        }
        if keep_missing:
            try:
                kept = layout.read_sidecar(self.sidecar)
            except layout.SidecarError:
                kept = {}
            by_name = {**kept, **by_name}
        layout.write_sidecar(self.sidecar, by_name)


class SelectionError(ValueError):
    pass


def selector_expr(select: list[str] | None, exclude: list[str] | None) -> str:
    """Combine CLI --select / --exclude values into one selector expression."""
    parts = [x for v in (select or []) for x in v.split()]
    parts += ["!" + x for v in (exclude or []) for x in v.split()]
    return " ".join(parts)


def select_model(model: dict, expr: str) -> dict:
    """Keep only the tables matched by a dbt-style selector (and relationships among them)."""
    from .jsrt import runtime

    rt = runtime()
    rt.load("render.js")
    try:
        ids = rt.call("qdbdSelect", model, expr)
    except Exception as e:  # JS exceptions from mini-racer: "<anonymous>:N: Error: message"
        msg = str(e).splitlines()[0]
        raise SelectionError(re.sub(r"^.*?Error: ", "", msg)) from None
    if ids is None:
        return model
    if not ids:
        raise SelectionError(f"no tables match '{expr}'")
    keep = set(ids)
    return {
        **model,
        "tables": [t for t in model["tables"] if t["id"] in keep],
        "rels": [r for r in model["rels"] if r["a"]["t"] in keep and r["b"]["t"] in keep],
    }
