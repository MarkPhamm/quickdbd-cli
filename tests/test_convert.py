"""`qdbd convert` between QuickDBD and DBML: round trips, warned losses, the self-check and the CLI."""

import json
import tomllib
from pathlib import Path

import pytest

from quickdbd_cli import convert as conv
from quickdbd_cli.cli import main
from quickdbd_cli.parser import compile_sources
from quickdbd_cli.project import Project

ROOT = Path(__file__).resolve().parent.parent
TEAM = (Path(__file__).parent / "fixtures" / "dbml" / "team.dbml").read_text()


def _sources(path: Path) -> list[tuple[str, str, str]]:
    project = Project.open([path])
    out = []
    for f in project.files:
        rel = f.relative_to(path).as_posix() if path.is_dir() else f.name
        out.append((str(f), rel, f.read_text(encoding="utf-8")))
    return out


def _demo_sources() -> list[str]:
    cat = tomllib.loads((ROOT / "gallery" / "demos.toml").read_text())
    paths = sorted({d["source"] for d in cat["demo"] if "source" in d})
    return [*sorted(str(p.relative_to(ROOT)) for p in (ROOT / "examples").glob("*.txt")), *paths]


@pytest.mark.parametrize("src", _demo_sources())
def test_round_trip_examples_and_demos(src):
    sources = _sources(ROOT / src)
    # dbt=False matches `qdbd convert`: a converted copy keeps `# @dbt:` as written and does not read the yml.
    original = compile_sources([(d, t) for d, _, t in sources], dbt=False)
    to_dbml = conv.convert(sources, "dbml", split_groups=False)
    back = conv.convert([(k, k, v) for k, v in to_dbml.files.items()], "quickdbd", split_groups=False)
    again = compile_sources(list(back.files.items()), dbt=False)
    assert again.errors == []
    lost = to_dbml.lost | back.lost
    assert conv.canonical(again, lost) == conv.canonical(original, lost)
    kinds = {w.message.split(":")[0] for w in to_dbml.warnings}
    allowed = {"table-level relationship", "alias", "settings"}
    if src in ("gallery/dbt-docs/schema.txt", "gallery/skytrax/erd"):
        allowed.add("type")  # column types are left blank so the linked yml's data_type is what the diagram shows
    assert kinds <= allowed, kinds


def test_dbml_to_quickdbd_teammate_style():
    res = conv.convert([("team.dbml", "team.dbml", TEAM)], "quickdbd", split_groups=False)
    (name, text), *_ = res.files.items()
    assert name == "team.txt"
    schema = compile_sources([(name, text)])
    assert schema.errors == []
    assert len(schema.tables) == 10 and len(schema.relationships) == 10
    visits = text.split("visits\n", 1)[1].split("\n\n", 1)[0]
    assert visits.count("FK - visits_trend.") == 3


@pytest.mark.parametrize("op", ["-0", "0-", "0-0", "-0<", ">0-", "-", "-<", ">-", ">-<"])
def test_quickdbd_operators_round_trip(op):
    text = f"a\n-\nid PK int\n\nb\n-\nid PK int\na_id int FK {op} a.id\n"
    sources = [("s.txt", "s.txt", text)]
    dbml = conv.convert(sources, "dbml", split_groups=False)
    assert dbml.warnings == []
    back = conv.convert([(k, k, v) for k, v in dbml.files.items()], "quickdbd", split_groups=False)
    assert conv.canonical(compile_sources(list(back.files.items())), set()) == conv.canonical(
        compile_sources([("s.txt", text)]), set()
    )


def test_dbml_only_operator_is_approximated_with_a_warning():
    text = "Table a {\n  id int [pk]\n}\nTable b {\n  a_id int\n}\nRef: b.a_id >? a.id\n"
    res = conv.convert([("s.dbml", "s.dbml", text)], "quickdbd", split_groups=False)
    assert [w.line for w in res.warnings if "relationship" in w.message] == [7]
    assert compile_sources(list(res.files.items())).errors == []


def test_composite_ref_is_warned_once():
    text = (
        "Table orgs {\n  id int\n  region int\n  indexes {\n    (id, region) [pk]\n  }\n}\n"
        "Table users {\n  id int [pk]\n  org_id int\n  org_region int\n}\n"
        "Ref: users.(org_id, org_region) > orgs.(id, region)\n"
    )
    res = conv.convert([("s.dbml", "s.dbml", text)], "quickdbd", split_groups=False)
    assert [(w.line, w.message) for w in res.warnings] == [
        (13, "composite ref: QuickDBD has no multi-column relationship; written as one FK per column")
    ]
    assert "org_id int NULL FK >- orgs.id" in res.files["s.txt"]


def test_tablegroup_split():
    text = (
        "Table a {\n  id int\n}\nTable b {\n  id int\n}\nTable c {\n  id int\n}\n"
        "TableGroup sales {\n  a\n}\nTableGroup ops {\n  b\n}\n"
    )
    src = [("s.dbml", "s.dbml", text)]
    split = conv.convert(src, "quickdbd", split_groups=True)
    assert sorted(split.files) == ["ops.txt", "s.txt", "sales.txt"]
    assert "a\n-" in split.files["sales.txt"] and "c\n-" in split.files["s.txt"]
    single = conv.convert(src, "quickdbd", split_groups=False)
    assert list(single.files) == ["s.txt"]
    assert [w.line for w in single.warnings if w.message.startswith("TableGroup")] == [10, 13]


def test_losses_are_warned():
    text = """\
Enum status {
  active
  gone
}
Table a [headercolor: #ff0000] {
  id int [pk]
  s status
  x int
  y int
  indexes {
    (x, y) [unique]
  }
  checks {
    `id > 0`
  }
}
Table b {
  a_id int [ref: > a.id]
}
Ref: b.a_id < a.id [delete: cascade]
"""
    res = conv.convert([("s.dbml", "s.dbml", text)], "quickdbd", split_groups=False)
    lines = sorted({w.line for w in res.warnings})
    assert {1, 5, 11, 13, 20} <= set(lines), [w.format() for w in res.warnings]
    out = res.files["s.txt"]
    assert "# enum status: active, gone" in out
    schema = compile_sources([("s.txt", out)])
    cols = schema.tables["a"].columns
    assert cols["x"].index and cols["y"].index


def test_defaults_round_trip():
    text = (
        "a\n-\nid PK int\ns string default=pending\nt datetime default=CURRENT_TIMESTAMP\nn int=0\n"
        "b bool default=TRUE\n"
    )
    sources = [("s.txt", "s.txt", text)]
    dbml = conv.convert(sources, "dbml", split_groups=False)
    out = dbml.files["s.dbml"]
    assert "default: 'pending'" in out and "default: `CURRENT_TIMESTAMP`" in out and "default: 0" in out
    back = conv.convert([("s.dbml", "s.dbml", out)], "quickdbd", split_groups=False)
    cols = compile_sources(list(back.files.items())).tables["a"].columns
    assert [cols[c].default for c in ("s", "t", "n", "b")] == ["pending", "CURRENT_TIMESTAMP", "0", "true"]


def test_docs_and_tags_round_trip():
    text = "# @tag: core\n# The customer.\n#   indented\nCustomer\n-\nId PK int # the key\n"
    sources = [("s.txt", "s.txt", text)]
    dbml = conv.convert(sources, "dbml", split_groups=False).files["s.dbml"]
    back = conv.convert([("s.dbml", "s.dbml", dbml)], "quickdbd", split_groups=False).files["s.txt"]
    t = compile_sources([("s.txt", back)]).tables["Customer"]
    assert t.tags == ["core"]
    assert [x.strip() for x in t.comments] == ["The customer.", "indented"]
    assert t.columns["Id"].comments == ["the key"]


def test_column_tags_round_trip():
    text = "a\n-\nid PK int\nnew int # @tag: added\n# @tag: removed, pii\nold int\n"
    dbml = conv.convert([("s.txt", "s.txt", text)], "dbml", split_groups=False).files["s.dbml"]
    assert "  new int [not null] // @tag: added\n" in dbml
    back = conv.convert([("s.dbml", "s.dbml", dbml)], "quickdbd", split_groups=False).files["s.txt"]
    cols = compile_sources([("s.txt", back)]).tables["a"].columns
    assert cols["new"].tags == ["added"] and cols["old"].tags == ["removed", "pii"]


def test_already_in_target_syntax_is_copied():
    res = conv.convert([("t.dbml", "t.dbml", TEAM)], "dbml", split_groups=False)
    assert res.files == {"t.dbml": TEAM}


def test_cli_convert_stdout_and_dir(tmp_path, capsys):
    (tmp_path / "in").mkdir()
    (tmp_path / "in" / "team.dbml").write_text(TEAM)
    (tmp_path / "in" / "shop.txt").write_text("shop\n-\nid PK int\n\n[layout]\nshop 10 20\n")
    assert main(["convert", str(tmp_path / "in" / "team.dbml"), "--to", "quickdbd"]) == 0
    out = capsys.readouterr().out
    assert "guests\n-\n" in out
    assert main(["convert", str(tmp_path / "in"), "--to", "dbml", "-o", str(tmp_path / "out")]) == 0
    assert sorted(p.name for p in (tmp_path / "out").iterdir()) == ["qdbd.layout.json", "shop.dbml", "team.dbml"]
    assert json.loads((tmp_path / "out" / "qdbd.layout.json").read_text())["tables"]["shop"] == {"x": 10, "y": 20}
    assert main(["check", str(tmp_path / "out")]) == 0


def test_cli_convert_self_check_failure(tmp_path, capsys, monkeypatch):
    src = tmp_path / "team.dbml"
    src.write_text(TEAM)
    real = conv._quickdbd_column

    def drop_pk(col, *a, **k):
        return real(col, *a, **k).replace(" PK", "")

    monkeypatch.setattr(conv, "_quickdbd_column", drop_pk)
    out = tmp_path / "out.txt"
    assert main(["convert", str(src), "--to", "quickdbd", "-o", str(out)]) == 1
    assert "converted schema differs from the input" in capsys.readouterr().err
    assert not out.exists()


def test_header_comments_round_trip():
    text = "// Shop schema.\n// Second line.\n\nTable a {\n  id int\n}\n"
    out = conv.convert([("s.dbml", "s.dbml", text)], "quickdbd", split_groups=False).files["s.txt"]
    assert out.startswith("# Shop schema.\n# Second line.\n\n")
    back = conv.convert([("s.txt", "s.txt", out)], "dbml", split_groups=False).files["s.dbml"]
    assert back.startswith("// Shop schema.\n// Second line.\n\n")


def _roundtrip_ok(sources, to, split=False):
    """Convert, then hold the CLI's self-check: the output compiles and matches, minus warned losses."""
    res = conv.convert(sources, to, split_groups=split)
    original = compile_sources([(d, t) for d, _, t in sources])
    again = compile_sources(list(res.files.items()))
    assert again.errors == [], [d.format() for d in again.errors]
    assert conv.canonical(again, res.lost) == conv.canonical(original, res.lost)
    return res


@pytest.mark.parametrize("ref", ["parent.id < child.id", "child.id > parent.id"])
def test_pk_to_pk_ref_keeps_the_foreign_key_on_the_child(ref):
    src = f"Table parent {{ id int [pk] }}\nTable child {{ id int [pk] }}\nRef: {ref}\n"
    res = _roundtrip_ok([("p/s.dbml", "s.dbml", src)], "quickdbd")
    schema = compile_sources(list(res.files.items()))
    cols = {t.name: t.columns["id"] for t in schema.tables.values()}
    assert (cols["parent"].pk, cols["parent"].fk) == (True, False)
    assert (cols["child"].pk, cols["child"].fk) == (True, True)
    (rel,) = schema.relationships
    assert (rel.a.table, rel.a.card, rel.b.table, rel.b.card) == ("child", "many", "parent", "one")


def test_cross_file_refs_convert_to_quickdbd():
    a = "Table orders {\n  id int [pk]\n  member_id int\n}\n"
    b = "Table members {\n  id int [pk]\n}\nRef: orders.member_id > members.id\n"
    res = _roundtrip_ok([("two/a.dbml", "a.dbml", a), ("two/b.dbml", "b.dbml", b)], "quickdbd")
    assert "member_id int NULL FK >- members.id" in res.files["a.txt"]  # nullable in DBML
    assert res.lost == set()


def test_mixed_folder_converts_to_quickdbd():
    a = "orders\n-\nid PK int\nmember_id int\n"
    b = "Table members {\n  id int [pk]\n}\nRef: members.id < orders.member_id\n"
    res = _roundtrip_ok([("m/a.txt", "a.txt", a), ("m/b.dbml", "b.dbml", b)], "quickdbd")
    assert res.files["a.txt"] == a  # already QuickDBD: copied as is, so the FK goes on the other end
    assert "id PK int FK -< orders.member_id" in res.files["b.txt"]
    assert res.lost == set() and res.warnings == []
    # A DBML file holding only a Ref between two QuickDBD tables: nowhere to write it.
    c = "Ref: orders.member_id > people.id\n"
    people = "people\n-\nid PK int\n"
    res = _roundtrip_ok([("m/a.txt", "a.txt", a), ("m/p.txt", "p.txt", people), ("m/c.dbml", "c.dbml", c)], "quickdbd")
    assert res.lost == {("rel", ("orders", "member_id"), ("people", "id"))}
    assert [(w.path, w.line) for w in res.warnings] == [("m/c.dbml", 1)]


def test_hash_in_notes_is_warned():
    text = "Table a [note: 'issue #12'] {\n  c varchar [note: 'hex like #fff']\n  d int [note: 'plain']\n}\n"
    res = _roundtrip_ok([("s.dbml", "s.dbml", text)], "quickdbd")
    assert sorted(w.line for w in res.warnings if "#" in w.message) == [1, 2]
    assert ("col", "a", "d", "doc") not in res.lost


def test_special_characters_in_defaults_and_docs():
    text = "Table a {\n  c varchar [default: '#000000']\n  d varchar [default: 'say hi now']\n}\n"
    res = _roundtrip_ok([("s.dbml", "s.dbml", text)], "quickdbd")
    cols = compile_sources(list(res.files.items())).tables["a"].columns
    assert (cols["c"].default, cols["d"].default) == ("#000000", "say hi now")
    quoted = "Table a {\n  q varchar [default: 'say \"hi\" now']\n}\n"
    res = _roundtrip_ok([("s.dbml", "s.dbml", quoted)], "quickdbd")
    assert [w.line for w in res.warnings if "default" in w.message] == [2]
    docs = "# path C:\\new\\table and ''' quotes\nCustomer\n-\nId PK int\n"
    res = _roundtrip_ok([("s.txt", "s.txt", docs)], "dbml")
    t = compile_sources(list(res.files.items())).tables["Customer"]
    assert t.comments == ["path C:\\new\\table and ''' quotes"]


@pytest.mark.parametrize("value", ["' '", "'x '", "'a\\tb'", "'a\\nb'"])
def test_defaults_quickdbd_cannot_hold_are_dropped_with_a_warning(value):
    # QuickDBD strips a default's trailing space and has no escapes: convert failed its self-check (#311)
    text = f"Table t {{\n  id int [pk]\n  f char(1) [default: {value}]\n}}\n"
    res = _roundtrip_ok([("s.dbml", "s.dbml", text)], "quickdbd")
    assert [w.line for w in res.warnings if "default" in w.message] == [3]
    assert compile_sources(list(res.files.items())).tables["t"].columns["f"].default is None


@pytest.mark.parametrize(
    "note",
    ["note: 'a\\tb'", "note: '''\n    A\tactive\n    D\tdeleted\n  '''"],
)
def test_notes_with_a_tab_convert(note):
    # QuickDBD reads a tab as a space: a tab inside a note failed convert's self-check (#365)
    text = f"Table t {{\n  id int [pk]\n  code char(1) [{note}]\n  Note: 'x\\ty'\n}}\n"
    res = _roundtrip_ok([("s.dbml", "s.dbml", text)], "quickdbd")
    out = "".join(res.files.values())
    assert "\t" not in out
    t = compile_sources(list(res.files.items())).tables["t"]
    assert t.comments == ["x y"]
    assert all("\t" not in x for x in t.columns["code"].comments) and t.columns["code"].comments


def test_defaults_with_inner_or_leading_spaces_are_kept():
    text = "Table t {\n  a varchar [default: ' x']\n  b varchar [default: 'a  b']\n}\n"
    res = _roundtrip_ok([("s.dbml", "s.dbml", text)], "quickdbd")
    cols = compile_sources(list(res.files.items())).tables["t"].columns
    assert (cols["a"].default, cols["b"].default) == (" x", "a  b")
    assert not [w for w in res.warnings if "default" in w.message]


def test_split_puts_the_header_in_a_written_file_and_avoids_name_clashes():
    text = (
        "// Shop.\n// @color core #ff0000\nEnum s {\n  a\n}\n"
        "Table a {\n  id int\n}\nTable b {\n  id int\n}\nTable c {\n  id int\n}\n"
        "TableGroup schema {\n  a\n}\nTableGroup g {\n  b\n  c\n}\n"
    )
    res = _roundtrip_ok([("schema.dbml", "schema.dbml", text)], "quickdbd", split=True)
    assert sorted(res.files) == ["g.txt", "schema.txt"]  # `schema` group and the source share a name: no clash
    whole = "".join(res.files.values())
    assert whole.count("# @color core #ff0000") == 1 and "# enum s: a" in whole and "# Shop." in whole
    grouped = "Table a {\n  id int\n}\nTableGroup g {\n  a\n}\n"
    other = "Table b {\n  id int\n}\nTableGroup g {\n  b\n}\n"
    res = _roundtrip_ok([("x/1.dbml", "1.dbml", grouped), ("x/2.dbml", "2.dbml", other)], "quickdbd", split=True)
    assert len(res.files) == 2 and all("-\nid int" in t for t in res.files.values())
    assert sorted(res.files) == ["g-2.txt", "g.txt"]


def test_dbml_output_quotes_types_dbdiagram_rejects():
    text = "a\n-\nx XML(Person.Schema)\ny decimal(10,2)\nz int\n"
    out = conv.convert([("s.txt", "s.txt", text)], "dbml", split_groups=False).files["s.dbml"]
    assert 'x "XML(Person.Schema)"' in out and "y decimal(10,2)" in out and "z int" in out


def test_nullability_keeps_its_meaning_in_both_directions():
    dbml = "Table users {\n  id int [pk]\n  email varchar [not null]\n  nickname varchar\n  bio text [null]\n}\n"
    out = conv.convert([("u.dbml", "u.dbml", dbml)], "quickdbd", split_groups=False).files["u.txt"]
    assert "id PK int\n" in out and "email varchar\n" in out
    assert "nickname varchar NULL" in out and "bio text NULL" in out

    qdbd = "users\n-\nid PK int\nemail varchar\nnickname varchar NULL\n"
    res = conv.convert([("u.txt", "u.txt", qdbd)], "dbml", split_groups=False)
    out = res.files["u.dbml"]
    assert "id int [pk]" in out and "email varchar [not null]" in out and "nickname varchar [null]" in out
    back = conv.convert([("u.dbml", "u.dbml", out)], "quickdbd", split_groups=False).files["u.txt"]
    assert back.strip() == qdbd.strip()


@pytest.mark.parametrize("value", [".5", "1.", "-.5", ".5e3", "-1.5e-3", "+5"])
def test_numeric_defaults_dbml_cannot_read_bare_are_quoted(value):
    """`.5` and `1.` are numbers to QuickDBD but not DBML number literals: write them so DBML reads them back."""
    sources = [("s.txt", "s.txt", f"a\n-\nid PK int\nr decimal default={value}\n")]
    out = conv.convert(sources, "dbml", split_groups=False).files["s.dbml"]
    schema = compile_sources([("s.dbml", out)])
    assert not schema.diagnostics, [d.format() for d in schema.diagnostics]
    assert schema.tables["a"].columns["r"].default == value


@pytest.mark.parametrize(
    ("value", "dbml"),
    [
        ("01234", "'01234'"),
        ("0049", "'0049'"),
        ("-007", "'-007'"),
        ("00.5", "'00.5'"),
        ("0", "0"),
        ("0.5", "0.5"),
        ("-0.5", "-0.5"),
        ("10", "10"),
        ("1e3", "1e3"),
    ],
)
def test_leading_zero_defaults_are_strings_in_dbml(value, dbml):
    """DBML reads a bare `01234` as the number 1234: a zip code or phone prefix must stay a string (#345)."""
    sources = [("s.txt", "s.txt", f"a\n-\nid PK int\nz varchar default={value}\n")]
    out = conv.convert(sources, "dbml", split_groups=False).files["s.dbml"]
    assert f"default: {dbml}]" in out
    assert compile_sources([("s.dbml", out)]).tables["a"].columns["z"].default == value


def test_all_caps_string_defaults_stay_strings_in_dbml(tmp_path):
    src = tmp_path / "d.dbml"
    src.write_text(
        "Table c {\n  id int [pk]\n  a char(1) [default: 'Y']\n  b char(3) [default: 'USD']\n"
        "  t timestamp [default: `CURRENT_TIMESTAMP`]\n  d date [default: `current_date`]\n"
        "  n timestamp [default: `now()`]\n}\n"
    )
    assert main(["convert", str(src), "--to", "quickdbd", "-o", str(tmp_path / "d.txt")]) == 0
    assert main(["convert", str(tmp_path / "d.txt"), "--to", "dbml", "-o", str(tmp_path / "back.dbml")]) == 0
    out = (tmp_path / "back.dbml").read_text()
    assert "default: 'Y'" in out and "default: 'USD'" in out
    assert "default: `CURRENT_TIMESTAMP`" in out and "default: `current_date`" in out and "default: `now()`" in out


@pytest.mark.parametrize(
    "text",
    [
        "Table users {\n  id int [pk]\n}\n\nTable Users {\n  id int [pk]\n  uid int [not null, ref: > users.id]\n}\n",
        "Table users {\n  id int [pk]\n  ID int [not null]\n  parent int [not null, ref: > users.ID]\n}\n",
    ],
)
def test_names_differing_only_by_case_stay_case_sensitive(tmp_path, text):
    """DBML is case-sensitive; the QuickDBD output must say so or it re-links (#307)."""
    (tmp_path / "case.dbml").write_text(text)
    out = tmp_path / "case.txt"
    assert main(["convert", str(tmp_path / "case.dbml"), "--to", "quickdbd", "-o", str(out)]) == 0
    assert out.read_text().rstrip().endswith("[settings]\nCaseSensitive on")


def test_case_setting_only_when_names_collide():
    res = conv.convert([("s.dbml", "s.dbml", TEAM)], "quickdbd", split_groups=False)
    assert all("CaseSensitive" not in t for t in res.files.values())


def test_composite_refs_sharing_a_pair_convert_to_one_fk(tmp_path):
    # two composite refs both join tenant_id: QuickDBD gets that FK once (#315)
    src = tmp_path / "mt.dbml"
    src.write_text(
        "Table addresses {\n  tenant_id int [pk]\n  id int [pk]\n}\n"
        "Table orders {\n  tenant_id int [pk]\n  billing int\n  shipping int\n}\n"
        "Ref: orders.(tenant_id, billing) > addresses.(tenant_id, id)\n"
        "Ref: orders.(tenant_id, shipping) > addresses.(tenant_id, id)\n"
    )
    out = tmp_path / "mt.txt"
    assert main(["convert", str(src), "--to", "quickdbd", "-o", str(out)]) == 0
    text = out.read_text()
    assert text.count("FK >- addresses.tenant_id") == 1
    assert "billing int NULL FK >- addresses.id" in text and "shipping int NULL FK >- addresses.id" in text


def test_fk_to_its_own_column_has_no_dbml_form(tmp_path, capsys):
    # QuickDBD accepts `id ... FK >- T.id`; DBML rejects a ref whose two endpoints are the same column (#368)
    src = tmp_path / "c.txt"
    src.write_text("T\n-\nid int PK FK >- T.id\nparent int FK >- T.id\n")
    res = conv.convert(_sources(src), "dbml", split_groups=False)
    assert [(w.line, w.message) for w in res.warnings] == [
        (3, "relationship: T.id references itself, which DBML rejects; kept as a comment")
    ]
    text = res.files["c.dbml"]
    assert "// Ref: T.id > T.id" in text and "Ref: T.parent > T.id" in text
    assert compile_sources([("c.dbml", text)]).errors == []
    assert main(["convert", str(src), "--to", "dbml"]) == 0
    assert "please report" not in capsys.readouterr().err
