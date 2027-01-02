"""`qdbd diff`: compare two versions of a schema (two paths, or a git ref vs the working tree).

Tables match by name, columns by name within a table, relationships by their two endpoints
(normalised child -> parent). The result can be printed (text / markdown / json) or attached to
the diagram model so the page colours what changed.
"""

from __future__ import annotations

import json
import subprocess
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath

from .measure import STYLE, model_json, row_width
from .model import VIRTUAL_FIELD, Column, Relationship, Schema
from .parser import compile_sources
from .project import is_notes
from .targets import vendored

COL_FIELDS = ("type", "pk", "fk", "nullable", "unique", "index", "identity", "default")


class DiffError(Exception):
    pass


@dataclass
class TableChange:
    name: str
    added_cols: list[str] = field(default_factory=list)
    removed_cols: list[str] = field(default_factory=list)
    changed_cols: dict[str, list[str]] = field(default_factory=dict)  # col -> ["type: int -> bigint", ...]

    @property
    def empty(self) -> bool:
        return not (self.added_cols or self.removed_cols or self.changed_cols)


@dataclass
class SchemaDiff:
    added: list[str] = field(default_factory=list)
    removed: list[str] = field(default_factory=list)
    changed: list[TableChange] = field(default_factory=list)
    rels_added: list[str] = field(default_factory=list)
    rels_removed: list[str] = field(default_factory=list)

    @property
    def empty(self) -> bool:
        return not (self.added or self.removed or self.changed or self.rels_added or self.rels_removed)

    def to_json(self) -> dict:
        return {
            "tables_added": self.added,
            "tables_removed": self.removed,
            "tables_changed": [
                {
                    "table": c.name,
                    "columns_added": c.added_cols,
                    "columns_removed": c.removed_cols,
                    "columns_changed": c.changed_cols,
                }
                for c in self.changed
            ],
            "relationships_added": self.rels_added,
            "relationships_removed": self.rels_removed,
        }


def _col_value(c: Column, field_name: str):
    # nullable compares what SQL allows: a DBML column is nullable unless `not null` or pk
    return c.sql_nullable() if field_name == "nullable" else getattr(c, field_name)


def _col_desc(c: Column, field_name: str) -> str:
    v = _col_value(c, field_name)
    if isinstance(v, bool):
        return "yes" if v else "no"
    return "none" if v in (None, "") else str(v)


def _rel_keys(s: Schema) -> set[str]:
    """One key per relationship; the pairs of one multi-column DBML ref share one key."""
    many = ("many", "zeroMany")
    card = {"one": "1", "many": "N", "zeroOne": "0..1", "zeroMany": "0..N"}

    def end(e):
        t = s.tables[e.table]
        col = t.columns.get(e.column)
        return (t.name, None) if (col is None or col.virtual or e.column == VIRTUAL_FIELD) else (t.name, col.name)

    def is_pk(e) -> bool:
        col = s.tables[e.table].columns.get(e.column)
        return bool(col and col.pk)

    def a_is_child(r: Relationship) -> bool:
        if (r.a.card in many) != (r.b.card in many):
            return r.a.card in many
        # 1:1 or N:N: the cardinalities don't say which end is the child, so the order the ref was written
        # in mustn't either. The end that isn't the key is the child; otherwise a fixed (name) order.
        if is_pk(r.a) != is_pk(r.b):
            return is_pk(r.b)
        (at, ac), (bt, bc) = end(r.a), end(r.b)
        return (at, ac or "") <= (bt, bc or "")

    def label(names: list[str | None], table: str) -> str:
        cols = [n for n in names if n]
        return table if not cols else f"{table}.{cols[0]}" if len(names) == 1 else f"{table}.({', '.join(cols)})"

    groups: dict[object, list[Relationship]] = {}
    for i, r in enumerate(s.valid_relationships()):
        groups.setdefault(i if r.composite is None else (r.path, r.composite), []).append(r)
    keys = set()
    for rels in groups.values():
        a_child = a_is_child(rels[0])  # one orientation for every column pair of a composite ref
        batch = [(r.a, r.b) if a_child else (r.b, r.a) for r in rels]
        ct, pt = end(batch[0][0])[0], end(batch[0][1])[0]
        c = label([end(x[0])[1] for x in batch], ct)
        p = label([end(x[1])[1] for x in batch], pt)
        keys.add(f"{c} -> {p} ({card[batch[0][0].card]}:{card[batch[0][1].card]})")
    return keys


def diff_schemas(old: Schema, new: Schema) -> SchemaDiff:
    d = SchemaDiff()
    old_t = {t.name: t for t in old.tables.values()}
    new_t = {t.name: t for t in new.tables.values()}
    d.added = [n for n in new_t if n not in old_t]
    d.removed = [n for n in old_t if n not in new_t]
    for name, nt in new_t.items():
        ot = old_t.get(name)
        if ot is None:
            continue
        ch = TableChange(name)
        oc = {c.name: c for c in ot.columns.values() if not c.virtual}
        nc = {c.name: c for c in nt.columns.values() if not c.virtual}
        ch.added_cols = [n for n in nc if n not in oc]
        ch.removed_cols = [n for n in oc if n not in nc]
        for cname, c in nc.items():
            if cname not in oc:
                continue
            diffs = [
                f"{f}: {_col_desc(oc[cname], f)} -> {_col_desc(c, f)}"
                for f in COL_FIELDS
                if _col_value(oc[cname], f) != _col_value(c, f)
            ]
            if diffs:
                ch.changed_cols[cname] = diffs
        if not ch.empty:
            d.changed.append(ch)
    ok = _rel_keys(old)
    nk = _rel_keys(new)
    d.rels_added = sorted(nk - ok)
    d.rels_removed = sorted(ok - nk)
    return d


# --------------------------------------------------------------------------- reading a git ref


def _git_bytes(args: list[str], cwd: Path) -> bytes:
    try:
        r = subprocess.run(["git", *args], cwd=cwd, stdin=subprocess.DEVNULL, capture_output=True, check=False)
    except FileNotFoundError:
        raise DiffError("git is not installed") from None
    if r.returncode != 0:
        raise DiffError(_text(r.stderr, "replace").strip() or f"git {' '.join(args)} failed")
    return r.stdout


def _text(b: bytes, errors: str = "strict") -> str:
    return b.decode("utf-8", errors).replace("\r\n", "\n").replace("\r", "\n")  # universal newlines, as on disk


def _git(args: list[str], cwd: Path) -> str:
    return _text(_git_bytes(args, cwd), "replace")


def _show(ref: str, f: str, root: Path, folder: bool = False) -> str | None:
    """A file's text at ``ref``; one that isn't UTF-8 is an error, as it is on disk (``project.read_source``).

    With ``folder`` (found by listing a folder, not named), a README or notes file gives None: ``discover``
    skips those on disk, so the base side must too."""
    data = _git_bytes(["show", f"{ref}:{f}"], root)
    if folder and is_notes(f.rsplit("/", 1)[-1], _text(data, "replace")):
        return None
    try:
        return _text(data)
    except UnicodeDecodeError:
        raise DiffError(f"{f} at {ref}: not valid UTF-8 text (save the file as UTF-8)") from None


def check_ref(ref: str) -> None:
    """Refs reach git as arguments: one starting with "-" would be read as an option (`git show --output=…`)."""
    if not ref or ref.startswith("-") or any(c in ref for c in "\0\r\n"):
        raise DiffError(f"not a git ref: {ref!r}")


def _toplevel(inputs: list[Path]) -> Path:
    start = inputs[0].resolve()
    if not start.is_dir():
        start = start.parent
    # A deleted directory can't be a cwd (subprocess raises FileNotFoundError): use its nearest surviving ancestor.
    while not start.is_dir() and start != start.parent:
        start = start.parent
    return Path(_git(["rev-parse", "--show-toplevel"], start).strip())


def _verify_ref(ref: str, root: Path) -> None:
    try:
        _git(["rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}"], root)  # --quiet: git says nothing
    except DiffError:
        raise DiffError(
            f"unknown git ref '{ref}': no such branch, tag or commit in this repository"
            " (if it is a remote branch, run git fetch first)"
        ) from None


def merge_base(ref: str, inputs: list[Path]) -> str:
    """The commit where HEAD branched off ``ref`` (what a pull request is compared against)."""
    check_ref(ref)
    root = _toplevel(inputs)
    _verify_ref(ref, root)
    return _git(["merge-base", ref, "HEAD"], root).strip()


def sources_at_ref(ref: str, inputs: list[Path]) -> list[tuple[str, str]]:
    """The .txt and .dbml schema files under ``inputs`` as they were at git ``ref``."""
    check_ref(ref)
    root = _toplevel(inputs)
    _verify_ref(ref, root)
    out: list[tuple[str, str]] = []
    seen = set()
    for p in inputs:
        rel = p.resolve().relative_to(root).as_posix()
        listed = _git(["ls-tree", "-r", "-z", "--name-only", ref, "--", rel], root).split("\0")
        for f in sorted(listed):
            if not f or f in seen or not (f == rel or f.lower().endswith((".txt", ".dbml"))):
                continue
            if f != rel and vendored(PurePosixPath(f).relative_to(rel).parts[:-1]):  # as discover skips them
                continue
            seen.add(f)
            text = _show(ref, f, root, folder=f != rel)
            if text is not None:
                out.append((f, text))
    return out


def schema_at_ref(ref: str, inputs: list[Path]) -> Schema:
    return compile_sources(sources_at_ref(ref, inputs), dbt=False)


# --------------------------------------------------------------------------- output


def format_text(d: SchemaDiff, old_label: str, new_label: str) -> str:
    if d.empty:
        return f"No schema changes between {old_label} and {new_label}."
    lines = [f"Schema changes {old_label} -> {new_label}:"]
    for n in d.added:
        lines.append(f"  + table {n}")
    for n in d.removed:
        lines.append(f"  - table {n}")
    for c in d.changed:
        lines.append(f"  ~ table {c.name}")
        lines += [f"      + {x}" for x in c.added_cols]
        lines += [f"      - {x}" for x in c.removed_cols]
        for col, what in c.changed_cols.items():
            lines.append(f"      ~ {col}: {'; '.join(what)}")
    for r in d.rels_added:
        lines.append(f"  + relationship {r}")
    for r in d.rels_removed:
        lines.append(f"  - relationship {r}")
    lines.append(summary(d))
    return "\n".join(lines)


def summary(d: SchemaDiff) -> str:
    return (
        f"{len(d.added)} table(s) added, {len(d.removed)} removed, {len(d.changed)} changed; "
        f"{len(d.rels_added)} relationship(s) added, {len(d.rels_removed)} removed"
    )


def format_markdown(d: SchemaDiff, old_label: str, new_label: str) -> str:
    title = f"### Schema changes: `{old_label}` → `{new_label}`"
    if d.empty:
        return f"{title}\n\nNo schema changes."
    out = [title, "", f"**{summary(d)}**", ""]
    if d.added:
        out += ["#### ➕ Tables added", ""] + [f"- `{n}`" for n in d.added] + [""]
    if d.removed:
        out += ["#### ➖ Tables removed", ""] + [f"- `{n}`" for n in d.removed] + [""]
    if d.changed:
        out += ["#### ✏️ Tables changed", "", "| Table | Change |", "|---|---|"]
        for c in d.changed:
            rows = [f"➕ `{x}`" for x in c.added_cols] + [f"➖ `{x}`" for x in c.removed_cols]
            rows += [f"✏️ `{col}`: {'; '.join(w)}" for col, w in c.changed_cols.items()]
            for i, r in enumerate(rows):
                out.append(f"| {'`' + c.name + '`' if i == 0 else ''} | {r} |")
        out.append("")
    if d.rels_added or d.rels_removed:
        out += ["#### 🔗 Relationships", ""]
        out += [f"- ➕ `{r}`" for r in d.rels_added] + [f"- ➖ `{r}`" for r in d.rels_removed] + [""]
    return "\n".join(out).rstrip() + "\n"


def format_json(d: SchemaDiff) -> str:
    return json.dumps(d.to_json(), indent=2)


# --------------------------------------------------------------------------- annotate the diagram model


def annotate_model(model: dict, old: Schema, d: SchemaDiff, base_label: str) -> dict:
    """Add ``diff`` markers so render.js colours added/changed/removed tables and columns.

    Removed tables and columns are copied in from ``old`` so they can be drawn (struck through, in red).
    """
    added = set(d.added)
    changed = {c.name: c for c in d.changed}
    old_model = model_json(old)
    base = {t["name"]: t for t in old_model["tables"]}
    for t in model["tables"]:
        if t["name"] in added:
            t["diff"] = {"state": "added"}
        elif t["name"] in changed:
            c = changed[t["name"]]
            cols = {}
            for i, col in enumerate(base[t["name"]]["cols"]):  # at their old index
                if col["name"] in c.removed_cols:
                    t["cols"].insert(min(i, len(t["cols"])), col)
                    cols[col["id"]] = "removed"
                    t["w"] = max(t["w"], round(row_width(col)))
                    t["h"] += STYLE["rowH"]
            for col in t["cols"]:
                if col["name"] in c.added_cols:
                    cols[col["id"]] = "added"
                elif col["name"] in c.changed_cols:
                    cols[col["id"]] = "changed"
            t["diff"] = {
                "state": "changed",
                "cols": cols,
                "changes": {k: v for k, v in c.changed_cols.items()},
            }
    for name in d.removed:
        model["tables"].append({**base[name], "diff": {"state": "removed"}})
    # relationships of removed tables, where both ends are still drawn
    gone = {base[name]["id"] for name in d.removed}
    cols = {(t["id"], c["id"]) for t in model["tables"] for c in t["cols"]}
    for r in old_model["rels"]:
        if gone & {r["a"]["t"], r["b"]["t"]} and all((e["t"], e["c"]) in cols for e in (r["a"], r["b"])):
            model["rels"].append(r)
    model["diff"] = {
        "base": base_label,
        "added": len(d.added),
        "changed": len(d.changed),
        "removed": d.removed,
        "relsAdded": d.rels_added,
        "relsRemoved": d.rels_removed,
    }
    return model
