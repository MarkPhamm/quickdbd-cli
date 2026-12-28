"""`qdbd serve` HTTP endpoints, driven without a browser."""

import json
import os
import shutil
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

import pytest

from quickdbd_cli import layout
from quickdbd_cli.project import Project, display_path
from quickdbd_cli.serve import make_server, poll_once

SCHEMA = """Customer
-
CustomerId PK int
Name string

Order
-
OrderId PK int
CustomerId int FK >- Customer.CustomerId
"""


@pytest.fixture
def srv(tmp_path):
    f = tmp_path / "shop.txt"
    f.write_text(SCHEMA)
    server, state = make_server(Project.open([f]), port=0)
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    base = f"http://127.0.0.1:{server.server_address[1]}"
    yield base, state, f
    server.shutdown()
    server.server_close()


def call(base, path, method="GET", body=None):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(base + path, data=data, method=method, headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            raw = r.read()
            return r.status, (json.loads(raw) if r.headers.get_content_type() == "application/json" else raw)
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read())


def bump_mtime(path):
    st = path.stat()
    os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000_000))


def test_page_and_state(srv):
    base, _, f = srv
    code, page = call(base, "/")
    assert code == 200 and b'id="side"' in page and b'"serve":true' in page
    assert b"addon/comment/comment.min.js" in page  # Ctrl/Cmd+/ toggles comments
    code, st = call(base, "/state")
    assert code == 200
    assert [t["name"] for t in st["model"]["tables"]] == ["Customer", "Order"]
    mtime = st["files"][0]["mtime"]
    assert st["files"] == [{"path": display_path(f), "text": SCHEMA, "mtime": mtime, "syntax": "quickdbd"}]
    assert isinstance(st["files"][0]["mtime"], str)  # ns mtimes overflow JS numbers
    assert st["diagnostics"] == []


def test_initial_layout_written_to_sidecar(srv):
    _, state, f = srv
    side = layout.read_sidecar(f.with_name("shop.layout.json"))
    assert set(side) == {"Customer", "Order"}


def test_put_file_saves_and_returns_new_mtime(srv):
    base, _, f = srv
    _, st = call(base, "/state")
    path, mtime = st["files"][0]["path"], st["files"][0]["mtime"]
    new = SCHEMA + "\nProduct\n-\nProductId PK int\n"
    code, res = call(base, "/file", "PUT", {"path": path, "text": new, "mtime": mtime})
    assert code == 200 and res["mtime"] != mtime
    assert f.read_text() == new


def test_put_file_refuses_stale_write(srv):
    base, _, f = srv
    _, st = call(base, "/state")
    path, mtime = st["files"][0]["path"], st["files"][0]["mtime"]
    f.write_text(SCHEMA + "\n# edited elsewhere\n")
    bump_mtime(f)
    code, res = call(base, "/file", "PUT", {"path": path, "text": "clobber", "mtime": mtime})
    assert code == 409
    assert "# edited elsewhere" in res["text"]
    assert "# edited elsewhere" in f.read_text()  # disk untouched


def test_overlapping_saves_from_one_revision_cannot_both_succeed(srv, monkeypatch):
    base, _, f = srv
    _, st = call(base, "/state")
    path, mtime = st["files"][0]["path"], st["files"][0]["mtime"]
    real_write = type(f).write_text

    def slow_write(self, *a, **kw):  # widen the gap between the revision check and the write
        time.sleep(0.3)
        return real_write(self, *a, **kw)

    monkeypatch.setattr(type(f), "write_text", slow_write)
    results = {}

    def save(text):
        results[text] = call(base, "/file", "PUT", {"path": path, "text": text, "mtime": mtime})[0]

    threads = [threading.Thread(target=save, args=(SCHEMA + f"\n# tab {i}\n",)) for i in (1, 2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert sorted(results.values()) == [200, 409]
    winner = next(text for text, code in results.items() if code == 200)
    assert f.read_text() == winner


def test_put_unknown_file(srv):
    base, _, _ = srv
    code, _ = call(base, "/file", "PUT", {"path": "nope.txt", "text": "x", "mtime": None})
    assert code == 404


def test_post_layout_updates_sidecar(srv):
    base, state, f = srv
    code, _ = call(base, "/layout", "POST", {"Customer": [1234, 567], "Unknown": [1, 1]})
    assert code == 200
    side = layout.read_sidecar(f.with_name("shop.layout.json"))
    assert side["Customer"] == (1234, 567)
    assert "Unknown" not in side
    _, st = call(base, "/state")
    assert st["positions"]["Customer"] == [1234, 567]


def test_external_edit_reloads_and_places_new_table(srv):
    base, state, f = srv
    _, before = call(base, "/state")
    f.write_text(SCHEMA + "\nLine\n-\nLineId PK int\nOrderId int FK >- Order.OrderId\n")
    bump_mtime(f)
    assert poll_once(state)
    _, after = call(base, "/state")
    assert after["version"] > before["version"]
    assert "Line" in after["positions"]
    # existing tables did not move
    for t in ("Customer", "Order"):
        assert after["positions"][t] == before["positions"][t]
    assert not poll_once(state)  # nothing changed since


def test_errors_draw_no_tables_and_keep_saved_positions(srv):
    base, state, f = srv
    side = f.with_name("shop.layout.json")
    before = layout.read_sidecar(side)
    f.write_text("Order\n-\nOrderId PK int\nCustomerId int FK >- Customer.CustomerId\n")  # Customer removed
    bump_mtime(f)
    poll_once(state)
    _, st = call(base, "/state")
    assert [d["severity"] for d in st["diagnostics"]] == ["error"]
    assert "Invalid relationship, the table 'Customer' does not exist" in st["diagnostics"][0]["text"]
    assert st["model"]["tables"] == [] and st["model"]["rels"] == []
    assert layout.read_sidecar(side) == before
    f.write_text(SCHEMA)  # fixed: tables come back where they were
    bump_mtime(f)
    poll_once(state)
    _, st = call(base, "/state")
    assert {t["name"] for t in st["model"]["tables"]} == {"Customer", "Order"}
    assert {k: tuple(v) for k, v in st["positions"].items()} == before


def test_layout_save_during_errors_keeps_the_sidecar(srv):
    # a drag that lands while the schema has errors posted to a model with no tables and emptied the file (#312)
    base, state, f = srv
    call(base, "/layout", "POST", {"Customer": [900, 900]})
    side = f.with_name("shop.layout.json")
    before = layout.read_sidecar(side)
    assert before["Customer"] == (900, 900)
    f.write_text(SCHEMA + "Broken FK >- Nope.id\n")
    bump_mtime(f)
    poll_once(state)
    code, _ = call(base, "/layout", "POST", {"Customer": [900, 900]})
    assert code == 200
    assert layout.read_sidecar(side) == before
    f.write_text(SCHEMA)
    bump_mtime(f)
    poll_once(state)
    _, st = call(base, "/state")
    assert {k: tuple(v) for k, v in st["positions"].items()} == before


def test_put_file_recompiles_before_answering(srv):
    base, state, f = srv
    _, st = call(base, "/state")
    path, mtime = st["files"][0]["path"], st["files"][0]["mtime"]
    code, _ = call(
        base, "/file", "PUT", {"path": path, "text": SCHEMA + "\nProduct\n-\nProductId PK int\n", "mtime": mtime}
    )
    assert code == 200
    _, after = call(base, "/state")
    assert after["version"] > st["version"] and "Product" in [t["name"] for t in after["model"]["tables"]]
    assert not poll_once(state)  # the watcher has nothing left to do


def test_events_stream_announces_versions(srv):
    base, state, f = srv
    got = []

    def listen():
        with urllib.request.urlopen(base + "/events", timeout=10) as r:
            for line in r:
                line = line.decode().strip()
                if line.startswith("data:"):
                    got.append(int(line[5:]))
                    if len(got) == 2:
                        return

    t = threading.Thread(target=listen, daemon=True)
    t.start()
    time.sleep(0.3)
    f.write_text(SCHEMA + "\n# touch\n")
    bump_mtime(f)
    poll_once(state)
    t.join(timeout=10)
    assert len(got) == 2 and got[1] > got[0]


# ------------------------------------------------------------------ --read-only


@pytest.fixture
def ro(tmp_path):
    f = tmp_path / "shop.txt"
    f.write_text(SCHEMA)
    server, state = make_server(Project.open([f]), port=0, read_only=True)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_address[1]}", state, f
    server.shutdown()
    server.server_close()


def test_read_only_page_has_no_editor_and_reloads_live(ro):
    base, _, _ = ro
    code, page = call(base, "/")
    assert code == 200 and b'id="side"' not in page and b'"serve":false' in page
    assert b"codemirror.min.js" not in page and b"EventSource('events')" in page
    code, st = call(base, "/state")
    assert code == 200 and set(st) == {"version", "model", "positions"}  # no file text


def test_read_only_refuses_writes_and_never_touches_disk(ro):
    base, state, f = ro
    assert not f.with_name("shop.layout.json").exists()
    assert call(base, "/file", "PUT", {"path": display_path(f), "text": "x", "mtime": None})[0] == 403
    assert call(base, "/layout", "POST", {"Customer": [1, 2]})[0] == 403
    assert f.read_text() == SCHEMA
    f.write_text(SCHEMA + "\nProduct\n-\nProductId PK int\n")
    bump_mtime(f)
    assert poll_once(state)
    assert [t["name"] for t in call(base, "/state")[1]["model"]["tables"]] == ["Customer", "Order", "Product"]
    assert not f.with_name("shop.layout.json").exists()


# ------------------------------------------------------------------ --embed (VS Code preview)


@pytest.fixture
def emb(tmp_path):
    f = tmp_path / "shop.txt"
    f.write_text(SCHEMA)
    server, state = make_server(Project.open([f]), port=0, embed=True)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_address[1]}", state, f
    server.shutdown()
    server.server_close()


def test_embed_page_is_the_viewer_with_live_reload(emb):
    base, _, _ = emb
    code, page = call(base, "/?theme=dark")  # the query must not break routing
    assert code == 200 and b'id="side"' not in page and b'"embed":true' in page
    assert b"codemirror.min.js" not in page and b"EventSource('events')" in page
    code, st = call(base, "/state")
    assert code == 200 and set(st) == {"version", "model", "positions"}


def test_embed_saves_layout_but_never_edits_files(emb):
    base, _, f = emb
    assert call(base, "/file", "PUT", {"path": display_path(f), "text": "x", "mtime": None})[0] == 403
    assert f.read_text() == SCHEMA
    assert call(base, "/layout", "POST", {"Customer": [10, 20]})[0] == 200
    assert layout.read_sidecar(f.with_name("shop.layout.json"))["Customer"] == (10, 20)


# ------------------------------------------------------------------ busy ports


def test_busy_port_moves_to_the_next_free_one(tmp_path):
    from quickdbd_cli.serve import PortInUse

    f = tmp_path / "shop.txt"
    f.write_text(SCHEMA)
    first, _ = make_server(Project.open([f]), port=0)
    busy = first.server_address[1]
    try:
        with pytest.raises(PortInUse, match=f"port {busy} is already in use"):
            make_server(Project.open([f]), port=busy)
        second, _ = make_server(Project.open([f]), port=busy, tries=20)
        assert second.server_address[1] > busy
        second.server_close()
    finally:
        first.server_close()


def test_cli_explicit_busy_port_is_a_clean_error(tmp_path, capsys):
    from quickdbd_cli.cli import main

    f = tmp_path / "shop.txt"
    f.write_text(SCHEMA)
    first, _ = make_server(Project.open([f]), port=0)
    try:
        assert main(["serve", str(f), "--no-open", "--port", str(first.server_address[1])]) == 2
        assert "already in use" in capsys.readouterr().err
    finally:
        first.server_close()


DBML = """Table customer {
  id int [pk]
  name varchar
}

Table orders {
  id int [pk]
  customer_id int [ref: > customer.id]
}
"""


@pytest.fixture
def dbml_srv(tmp_path):
    f = tmp_path / "shop.dbml"
    f.write_text(DBML)
    server, state = make_server(Project.open([f]), port=0)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_address[1]}", state, f
    server.shutdown()
    server.server_close()


def test_serve_dbml_round_trip(dbml_srv):
    base, state, f = dbml_srv
    _, st = call(base, "/state")
    (file,) = st["files"]
    assert file["syntax"] == "dbml" and file["text"] == DBML
    assert [t["name"] for t in st["model"]["tables"]] == ["customer", "orders"]
    before = dict(st["positions"])
    code, res = call(base, "/file", "PUT", {"path": file["path"], "text": DBML, "mtime": file["mtime"]})
    assert code == 200 and f.read_bytes() == DBML.encode()
    new = DBML + "\nTable items {\n  id int [pk]\n  order_id int [ref: > orders.id]\n}\n"
    code, _ = call(base, "/file", "PUT", {"path": file["path"], "text": new, "mtime": res["mtime"]})
    assert code == 200
    bump_mtime(f)
    assert poll_once(state)
    _, after = call(base, "/state")
    assert [t["name"] for t in after["model"]["tables"]] == ["customer", "orders", "items"]
    for name in ("customer", "orders"):
        assert after["positions"][name] == before[name]
    assert set(layout.read_sidecar(f.with_name("shop.layout.json"))) == {"customer", "orders", "items"}


def test_serve_by_group_starts_from_a_grouped_layout(tmp_path):
    work = tmp_path / "s"
    shutil.copytree(Path(__file__).parents[1] / "examples" / "synthetic", work)
    project = Project.open([work])
    server, state = make_server(project, port=0, embed=True, by_group=True)
    server.server_close()
    assert state.model["regions"] is True
    grouped = layout.group_layout(state.model["tables"], state.model["rels"])
    assert state.positions == {k: [v[0], v[1]] for k, v in grouped.items()}
    saved = layout.read_sidecar(project.sidecar)  # written, like `qdbd layout --by-group`
    by_id = {t["id"]: t["name"] for t in state.model["tables"]}
    assert saved == {by_id[k]: tuple(v) for k, v in state.positions.items()}
    poll_once(state)  # later reloads keep the positions
    assert state.model["regions"] is True


def _raw(base, method, path, body: bytes, headers=None):
    req = urllib.request.Request(base + path, data=body, method=method, headers=headers or {})
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return r.status
    except urllib.error.HTTPError as e:
        return e.code


@pytest.mark.parametrize(
    "method, path, body",
    [
        ("POST", "/layout", b"notjson"),
        ("POST", "/layout", b"[1]"),
        ("POST", "/layout", b'{"Customer": [1]}'),
        ("POST", "/layout", b'{"Customer": "x"}'),
        ("POST", "/layout", b'{"Customer": [NaN, 1]}'),  # #327
        ("POST", "/layout", b'{"Customer": [1, Infinity]}'),
        ("PUT", "/file", b"notjson"),
        ("PUT", "/file", b'{"path": "x", "text": 5}'),
    ],
)
def test_malformed_body_is_a_400(srv, method, path, body):
    base, _, f = srv
    if path == "/file":
        body = body.replace(b'"x"', json.dumps(display_path(f)).encode())
    assert _raw(base, method, path, body) == 400


def test_bad_content_length_is_a_400(srv):
    base, _, _ = srv
    assert _raw(base, "PUT", "/file", b"", {"Content-Length": "abc"}) == 400


@pytest.mark.parametrize("bad", ["99999", "-5", "abc"])
def test_serve_rejects_out_of_range_port(tmp_path, capsys, bad):
    from quickdbd_cli.cli import main

    with pytest.raises(SystemExit) as e:
        schema = tmp_path / "s.txt"
        schema.write_text("t\n-\nid int PK\n")
        main(["serve", str(schema), "--port", bad, "--no-open"])
    assert e.value.code == 2
    assert "--port" in capsys.readouterr().err


def test_table_removed_for_a_moment_keeps_its_place(srv):
    # deleting a table and undoing it (or a save that empties the file for a moment) lost its position (#316)
    base, state, f = srv
    call(base, "/layout", "POST", {"Order": [900, 900]})
    side = f.with_name("shop.layout.json")
    f.write_text(SCHEMA.split("\nOrder")[0] + "\n")  # Order deleted
    bump_mtime(f)
    poll_once(state)
    call(base, "/layout", "POST", {"Customer": [5, 5]})  # a drag while it's gone
    assert layout.read_sidecar(side)["Order"] == (900, 900)
    f.write_text(SCHEMA)  # and undone
    bump_mtime(f)
    poll_once(state)
    _, st = call(base, "/state")
    assert st["positions"]["Order"] == [900, 900]
    assert st["positions"]["Customer"] == [5, 5]


def test_non_utf8_file_is_an_error_not_a_crash(srv):
    # a file saved as Latin-1 while serving broke /state and retried the reload on every poll (#353)
    base, state, f = srv
    side = f.with_name("shop.layout.json")
    before = layout.read_sidecar(side)
    f.write_bytes("Caf\xe9\n-\nId PK int\n".encode("latin-1"))
    bump_mtime(f)
    assert poll_once(state)
    assert not poll_once(state)  # reported once, not retried until the file changes again
    code, st = call(base, "/state")
    assert code == 200
    assert [d["text"] for d in st["diagnostics"]] == [
        f"{display_path(f)}:1: error: not valid UTF-8 text (save the file as UTF-8)"
    ]
    assert st["model"]["tables"] == [] and st["files"] == []  # no lossy text for the editor to save back
    assert layout.read_sidecar(side) == before
    f.write_text(SCHEMA)
    bump_mtime(f)
    assert poll_once(state)
    _, st = call(base, "/state")
    assert st["diagnostics"] == [] and {t["name"] for t in st["model"]["tables"]} == {"Customer", "Order"}
    assert [x["path"] for x in st["files"]] == [display_path(f)]


def test_stale_save_over_a_non_utf8_file_is_a_conflict(srv):
    base, state, f = srv
    _, st = call(base, "/state")
    old = st["files"][0]["mtime"]
    f.write_bytes("Caf\xe9\n-\nId PK int\n".encode("latin-1"))
    bump_mtime(f)
    poll_once(state)
    code, body = call(base, "/file", "PUT", {"path": display_path(f), "text": SCHEMA, "mtime": old})
    assert code == 409 and body["text"].startswith("Caf\ufffd")
    assert f.read_bytes().startswith(b"Caf\xe9")  # not overwritten


def test_put_file_writes_back_a_file_deleted_on_disk(srv):
    # Save after the file was deleted (a git checkout, a move) writes the editor's text back instead of crashing
    base, state, f = srv
    _, st = call(base, "/state")
    path, mtime = st["files"][0]["path"], st["files"][0]["mtime"]
    f.unlink()
    new = SCHEMA + "\nProduct\n-\nProductId PK int\n"
    code, res = call(base, "/file", "PUT", {"path": path, "text": new, "mtime": mtime})
    assert code == 200 and res["mtime"]
    assert f.read_text() == new
    assert "Product" in [t["name"] for t in state.model["tables"]]


def test_put_file_reports_a_write_that_fails(srv):
    base, _, f = srv
    _, st = call(base, "/state")
    path = st["files"][0]["path"]
    shutil.rmtree(f.parent)  # nowhere to write it back
    code, res = call(base, "/file", "PUT", {"path": path, "text": SCHEMA, "mtime": None})
    assert code == 500 and res["error"].startswith("could not write")
