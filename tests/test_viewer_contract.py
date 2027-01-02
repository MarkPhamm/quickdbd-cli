"""The page elements the qdbd.dev live demo drives (docs/javascripts/home-tour.js).

The tour types into the search and filter boxes, clicks tree items, relationship lines and the card's Copy JOIN, uses
the path finder, highlights the yml description, tag chips and column docs, and clicks the diff banner. Renaming any of
these breaks the tour silently, so they are pinned here.
"""

import re
from pathlib import Path

from quickdbd_cli.cli import main
from quickdbd_cli.diff import annotate_model, diff_schemas
from quickdbd_cli.jsrt import runtime
from quickdbd_cli.measure import model_json
from quickdbd_cli.parser import compile_text

ROOT = Path(__file__).resolve().parent.parent
VIEWER = (ROOT / "src" / "quickdbd_cli" / "assets" / "viewer.js").read_text(encoding="utf-8")


def test_tour_contract(tmp_path):
    out = tmp_path / "d.html"
    assert main(["build", str(ROOT / "examples" / "quickdbd-sample.txt"), "-o", str(out)]) == 0
    page = out.read_text(encoding="utf-8")
    for el in ('id="q"', 'id="filter"', 'id="zfit"', 'id="rcard"', 'id="details"', 'id="xrelationships"'):
        assert el in page, el
    for el in (
        'id="pathto"',
        'id="pathsql"',
        'id="rcopy"',
        'class="hit"',
        'class="ti"',
        'class="doc"',
        'class="cd"',
        'class="tchip',
        'id="diffonly"',
        'class="state ',
        '"qdbd-relationships"',
        '"relationships-hidden"',
    ):
        assert el in VIEWER, el


def test_toolbar_breakpoint_follows_the_stage_width():
    # serve's editor pane takes 420px of the window: a viewport media query left the toolbar over the search box
    css = (ROOT / "src" / "quickdbd_cli" / "assets" / "style.css").read_text(encoding="utf-8")
    m = re.search(r"@container stage \(max-width: (\d+)px\) \{\s*\.bar \{", css)
    assert m and "container: stage / inline-size" in css
    # explorer (16 + 270px) and the widest toolbar (~750px, with Regions) must fit side by side above it
    assert int(m.group(1)) >= 1060
    assert re.search(rf"var NARROW = {m.group(1)};", VIEWER), "fit() must know where the toolbar is"


def _function_body(name: str) -> str:
    m = re.search(rf"function {name}\(.*?\n  \}}\n", VIEWER, re.S)
    assert m, name
    return m.group(0)


def test_filter_recomputes_the_join_path():
    # A filter that hid a table on the shown path made pathSql look it up in the filtered model and throw (#246)
    body = _function_body("applyFilter")
    recompute = body.find("S.path.steps = Q.findPath(S.vm, S.focus, S.path.to)")
    assert recompute != -1, "applyFilter must recompute the path for the filtered view"
    assert recompute < body.find("showDetails(S.focus)")


def test_link_without_a_path_clears_the_shown_path():
    # Following a table-only link to the selected table kept the old path, its SQL and highlights (#253)
    body = _function_body("readHash")
    clear = body.find("S.path = null;")
    assert clear != -1, "readHash must drop the current path; only the link's p restores one"
    assert clear < body.find("select(") < body.find("findPathTo(")


def test_show_both_tables_selects_exact_ids():
    # a name glob (spaces as ?) also matched Order_Items, and 'sales:Orders' parsed as a selector method (#247)
    m = re.search(r'ev\.target\.id === "rboth".*?\n    \}', VIEWER, re.S)
    assert m
    assert '"id:" + ' in m.group(0)
    assert "replace(" not in m.group(0)


def _select(model: dict, expr: str) -> list[str]:
    rt = runtime()
    rt.load("render.js")
    return rt.call("qdbdSelect", model, expr)


def test_tag_chip_selects_tags_ending_in_plus():
    # the chip, its on-state and the details link built "tag:c++"; render.js read the trailing + as traversal (#276)
    model = model_json(compile_text("# @tag: c++\nOrders\n-\nid int\n\n# @tag: c\nLines\n-\nid int\n"))
    rt = runtime()
    rt.load("render.js")
    rt._eval(re.search(r"function tagExpr\(.*?\}\n", VIEWER, re.S).group(0))
    assert _select(model, rt.call("tagExpr", "c++")) == ["Orders"]
    assert rt.call("tagExpr", "c") == "tag:c"  # only a trailing + needs the +0
    assert _select(model, "tag:c") == ["Lines"]
    assert VIEWER.count('"tag:" +') == 1, "build every tag selector through tagExpr"


def test_show_changes_keeps_one_hop_each_way():
    # "diff:modified+1 +diff:modified": the bare leading + meant every ancestor, not one hop (#260)
    def chain(extra: str) -> str:
        names = ["Country", "Customer", "Order", "Line", "Sub", "Far"]
        out = ["Country\n-\nid int\n"]
        for up, name in zip(names, names[1:], strict=False):
            out.append(f"{name}\n-\nid int\n{extra if name == 'Line' else ''}up_id int FK >- {up}.id\n")
        return "\n".join(out)

    old, new = compile_text(chain("")), compile_text(chain("extra int\n"))
    model = annotate_model(model_json(new), old, diff_schemas(old, new), "main")
    expr = re.search(r'ev\.target\.id === "diffonly"\) applyFilter\("(.*?)"\)', VIEWER).group(1)
    assert sorted(_select(model, expr)) == ["Line", "Order", "Sub"]


def test_path_highlights_every_column_of_a_composite_key():
    # only the first column pair's line was lit, though the SQL joined on both
    text = (
        "Region\n-\nCountryCode PK string\nRegionCode PK string\n\n"
        "Store\n-\nid PK int\nCountryCode string FK >- Region.CountryCode\nRegionCode string FK >- Region.RegionCode\n"
    )
    model = model_json(compile_text(text))
    rt = runtime()
    rt.load("render.js")
    steps = rt.call("qdbd.findPath", model, "Store", "Region")
    lit = [
        r for r in model["rels"] if rt.call("qdbd.onPath", steps, r["a"]["t"], r["a"]["c"], r["b"]["t"], r["b"]["c"])
    ]
    assert len(model["rels"]) == 2 and len(lit) == 2
    assert "Q.onPath(edges, a, ac, b, bc)" in _function_body("applyFocusClasses")


def test_fit_keeps_clear_of_the_explorer():
    # the explorer floats over the stage's left side and is open by default: fit centred tables under it (#309)
    body = _function_body("fit")
    assert 'explorer.classList.contains("collapsed")' in body
    assert "explorer.getBoundingClientRect()" in body


def test_removed_table_has_no_editor_link():
    # a removed table's file:line is in the base revision; revealing it opened a missing file or another table (#285)
    assert re.search(r'function removedAtBase\(t\) \{ return !!\(t\.diff && t\.diff\.state === "removed"', VIEWER)
    details = _function_body("showDetails")
    assert details.find("if (removedAtBase(t))") < details.find('class="reveal"'), "no link for a removed table"
    m = re.search(r"var reveal = function \(id\) \{.*?\n    \};", VIEWER, re.S)
    assert m and "!removedAtBase(t)" in m.group(0), "double-click must not reveal a removed table either"


def test_path_box_prefers_the_exact_table_name():
    # DBML names are case-sensitive: asking for a path to `users` went to `Users` (the last case-insensitive match)
    body = _function_body("findPathTo")
    exact = body.find("t.name === want")
    assert exact != -1, "findPathTo must try an exact name before a case-insensitive one"
    assert exact < body.find("t.name.toLowerCase()")


def test_path_box_finds_aliases_and_reports_unknown_names():
    # `qdbd path` takes aliases (export.find_table); the page's path box ignored them and said nothing (#355)
    body = _function_body("findPathTo")
    assert body.find("t.name === want") < body.find("t.aliases.indexOf(want)") < body.find("a.toLowerCase() === lower")
    assert "No table named " in body


def test_reload_and_filter_keep_a_quiet_selection_quiet():
    # The VS Code preview focuses the table under the cursor quietly; a live reload on save opened the panel (#348)
    setdata = re.search(r"setData: function.*?\n    \},\n", VIEWER, re.S)
    assert setdata
    for body in (setdata.group(0), _function_body("applyFilter")):
        assert "showDetails(S.focus)" in body
        assert re.search(r'details\.classList\.contains\("open"\)\) showDetails\(S\.focus\)', body), body


def test_esc_in_a_text_box_keeps_the_selection():
    # The search and filter boxes blur themselves on Esc, so a document.activeElement guard let the same Esc
    # deselect the table and close its panel (#363). The global handler must look at the event's target.
    m = re.search(
        r'document\.addEventListener\("keydown", function \(ev\) \{\n    if \(ev\.key !== "Escape"\).*?\n  \}\);',
        VIEWER,
        re.S,
    )
    assert m, "the global Esc handler"
    body = m.group(0)
    assert "ev.target" in body and "INPUT|SELECT|TEXTAREA" in body and "activeElement" not in body
    assert body.find("return;", body.find("INPUT|SELECT|TEXTAREA")) < body.find("select(null)")


def test_exports_hold_the_shown_join_path():
    # with a join path shown, SVG/PNG/draw.io exported the selected table's neighbours, not the path (#381)
    body = _function_body("exported")
    assert body.find("S.path.steps") < body.find("neighbours(S.focus)")
    assert VIEWER.count("only = exported()") == 2  # exportSvg (SVG and PNG) and draw.io
    assert "only = S.focus ? Object.keys(neighbours(S.focus))" not in VIEWER
