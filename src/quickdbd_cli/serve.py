"""`qdbd serve`: local live editor.

Watches the schema files and the dbt project a `# @dbt:` line names (mtime polling), recompiles on
change and pushes a reload event to the page over Server-Sent Events. Dragged table positions are
saved to the layout sidecar; the browser editor pane writes the .txt/.dbml files when the user saves,
refusing to overwrite a file changed on disk since the browser last loaded it, and recompiles before
answering, so the file, the problems and the diagram agree. A schema with errors draws no tables,
only the errors. With ``read_only`` the page is
the plain viewer plus live reload, and the server never writes anything. With ``embed`` (the VS Code
extension's preview) the page is the viewer plus live reload; dragging still saves the layout, but
files are only edited in VS Code. With ``diff_base`` every reload is coloured by its changes since
that git ref, like ``build --diff-base``.
"""

from __future__ import annotations

import errno
import json
import socket
import sys
import threading
import time
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit

from . import dbtyml, diff, layout
from .html import render_page
from .measure import model_json
from .model import Diagnostic, Schema
from .parser import syntax_of
from .project import Project, SourceError, discover, display_path


class State:
    def __init__(
        self,
        project: Project,
        read_only: bool = False,
        embed: bool = False,
        diff_base: str | None = None,
        by_group: bool = False,
    ):
        self.project = project
        self.by_group = by_group  # start from a fresh grouped layout, regions on
        self.read_only = read_only  # never write to disk: no editor saves, no layout file
        self.embed = embed  # an editor owns the files: layout saves only
        self.diff_base = diff_base
        self.base = diff.schema_at_ref(diff_base, project.inputs) if diff_base else None  # read once
        self.lock = threading.Condition()
        self.reloading = threading.Lock()  # one reload at a time: the watcher and saves both reload
        self.version = 0
        self.model: dict = {"style": {}, "tables": [], "rels": [], "zoom": None, "position": None}
        self.positions: dict = {}
        self.diagnostics: list[dict] = []
        self.has_errors = False  # the last compile failed: nothing is drawn, so layout saves are skipped
        self.files: list[Path] = []
        # mtimes are strings: nanosecond integers exceed JavaScript's safe integer range.
        self.mtimes: dict[str, str] = {}
        self.dbt_root: Path | None = None
        self.reload(initial=True)

    def _scan(self) -> dict[str, str]:
        self.files = discover(self.project.inputs)
        self.project.files = self.files
        out = {display_path(f): str(f.stat().st_mtime_ns) for f in self.files}
        if self.dbt_root:
            try:
                out.update({f"dbt:{f}": str(f.stat().st_mtime_ns) for f in dbtyml.watched_files(self.dbt_root)})
            except (dbtyml.DbtError, OSError):
                out["dbt:"] = "unreadable"
        return out

    def reload(self, initial: bool = False) -> None:
        with self.reloading:
            self._reload(initial)

    def _reload(self, initial: bool) -> None:
        mtimes = self._scan()
        try:
            schema = self.project.compile()
        except SourceError as e:  # a file saved in another encoding: an error to fix, like a syntax error (#353)
            if e.path is None:
                raise
            schema = Schema(diagnostics=[Diagnostic(e.path, 1, e.reason or str(e))])
        if schema.dbt_root != self.dbt_root:  # a `# @dbt:` line was added, removed or changed
            self.dbt_root = schema.dbt_root
            mtimes = self._scan()
        diags = [
            {"path": d.path, "line": d.line, "message": d.message, "severity": d.severity, "text": d.format()}
            for d in schema.diagnostics
        ]
        model = model_json(schema)
        if schema.errors:  # no diagram until the errors are fixed
            model["tables"], model["rels"] = [], []
        with self.lock:
            self.mtimes = mtimes
            self.diagnostics = diags
            self.has_errors = bool(schema.errors)
            if self.base is not None and not schema.errors:
                diff.annotate_model(model, self.base, diff.diff_schemas(self.base, schema), self.diff_base)
            if self.by_group:
                model["regions"] = True
            if initial and self.by_group and model["tables"]:  # replaces the saved positions, like `layout --by-group`
                pos = layout.group_layout(model["tables"], model["rels"])
            else:
                base = layout.read_sidecar(self.project.sidecar)
                current = {
                    t["name"]: tuple(self.positions[t["id"]]) for t in self.model["tables"] if t["id"] in self.positions
                }
                base.update(current)
                pos = layout.resolve_positions(model, base, schema.layout)
            self.model = model
            self.positions = {k: [v[0], v[1]] for k, v in pos.items()}
            if not self.read_only and not schema.errors:  # the sidecar keeps every table's place
                self.project.save_positions(model, self.positions, keep_missing=True)
            self.version += 1
            self.lock.notify_all()
        if not initial:
            n = len(schema.errors)
            print(f"[qdbd] reloaded: {len(self.model['tables'])} tables" + (f", {n} error(s)" if n else ""), flush=True)

    def changed(self) -> bool:
        try:
            return self._scan() != self.mtimes
        except FileNotFoundError:
            return True

    def snapshot(self) -> dict:
        with self.lock:
            if self.read_only or self.embed:  # the model only: no file text, no diagnostics
                return {"version": self.version, "model": self.model, "positions": self.positions}
            files = []
            for f in self.files:
                p = display_path(f)
                try:
                    text = f.read_text(encoding="utf-8")
                except (FileNotFoundError, UnicodeDecodeError):  # gone, or not UTF-8 (a diagnostic says so)
                    continue
                files.append({"path": p, "text": text, "mtime": self.mtimes.get(p), "syntax": syntax_of(p, text)})
            return {
                "version": self.version,
                "model": self.model,
                "positions": self.positions,
                "diagnostics": self.diagnostics,
                "files": files,
            }

    def save_layout(self, body: dict) -> None:
        with self.lock:
            by_name = {t["name"]: t["id"] for t in self.model["tables"]}
            for name, xy in body.items():
                if name in by_name:
                    self.positions[by_name[name]] = [int(xy[0]), int(xy[1])]
            if not self.has_errors:  # no tables are drawn then: writing would empty the sidecar (#312)
                self.project.save_positions(self.model, self.positions, keep_missing=True)

    def write_file(self, path: str, text: str, base_mtime: str | None) -> tuple[int, dict]:
        target = next((f for f in self.files if display_path(f) == path), None)
        if target is None:
            return 404, {"error": "unknown file"}
        with self.lock:  # check and write as one step, so two tabs saving one revision can't both succeed
            try:
                current = str(target.stat().st_mtime_ns)
            except FileNotFoundError:  # deleted or moved on disk: Save writes the editor's text back (#367)
                current = None
            if current is not None and base_mtime is not None and current != str(base_mtime):
                text = target.read_text(encoding="utf-8", errors="replace")  # shown in the conflict banner only
                return 409, {"error": "changed on disk", "text": text, "mtime": current}
            try:
                target.write_text(text, encoding="utf-8", newline="")  # as sent: no CRLF on Windows
                mtime = str(target.stat().st_mtime_ns)
            except OSError as e:  # its folder is gone, or it can't be written: an answer, not a dropped connection
                return 500, {"error": f"could not write {path}: {e.strerror or e}"}
        try:
            self.reload()  # before answering, so the page's next /state matches what was saved
        except Exception as e:  # the file is saved; the watcher retries
            print(f"[qdbd] reload failed: {e}", file=sys.stderr, flush=True)
        return 200, {"mtime": mtime}


def _handler(state: State, title: str):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args) -> None:  # quiet
            pass

        def _send(self, code: int, body: bytes, ctype: str) -> None:
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def _json(self, code: int, obj) -> None:
            self._send(code, json.dumps(obj).encode(), "application/json")

        def _body(self) -> dict:
            """The JSON object sent, or ValueError for anything else (the caller answers 400)."""
            n = int(self.headers.get("Content-Length") or 0)
            body = json.loads(self.rfile.read(n) or b"{}")
            if not isinstance(body, dict):
                raise ValueError("expected a JSON object")
            return body

        def do_GET(self) -> None:
            path = urlsplit(self.path).path  # the page may carry ?theme=
            if path == "/":
                with state.lock:
                    if state.read_only:
                        page = render_page(state.model, state.positions, title, live=True)
                    elif state.embed:
                        page = render_page(state.model, state.positions, title, embed=True)
                    else:
                        page = render_page(state.model, state.positions, title, serve=True)
                self._send(200, page.encode(), "text/html; charset=utf-8")
            elif path == "/state":
                self._json(200, state.snapshot())
            elif path == "/events":
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                seen = -1
                try:
                    while True:
                        with state.lock:
                            state.lock.wait_for(lambda s=seen: state.version != s, timeout=15)
                            v = state.version
                        msg = f"data: {v}\n\n" if v != seen else ": ping\n\n"
                        seen = v
                        self.wfile.write(msg.encode())
                        self.wfile.flush()
                except (BrokenPipeError, ConnectionResetError, OSError):
                    return
            elif path == "/favicon.ico":
                self._send(204, b"", "image/x-icon")
            else:
                self._send(404, b"not found", "text/plain")

        def do_POST(self) -> None:
            if state.read_only:
                self._json(403, {"error": "read-only"})
            elif self.path == "/layout":
                try:
                    body = self._body()
                    for xy in body.values():
                        if not (isinstance(xy, list) and len(xy) == 2 and all(layout.is_coord(v) for v in xy)):
                            raise ValueError("positions are [x, y]")
                except ValueError as e:
                    return self._json(400, {"error": f"bad request: {e}"})
                state.save_layout(body)
                self._json(200, {"ok": True})
            else:
                self._send(404, b"not found", "text/plain")

        def do_PUT(self) -> None:
            if state.read_only or state.embed:
                self._json(403, {"error": "read-only"})
            elif self.path == "/file":
                try:
                    b = self._body()
                    path, text, mtime = b.get("path", ""), b.get("text", ""), b.get("mtime")
                    if not (
                        isinstance(path, str) and isinstance(text, str) and (mtime is None or isinstance(mtime, str))
                    ):
                        raise ValueError("path and text must be strings")
                except ValueError as e:
                    return self._json(400, {"error": f"bad request: {e}"})
                code, obj = state.write_file(path, text, mtime)
                self._json(code, obj)
            else:
                self._send(404, b"not found", "text/plain")

    return Handler


class PortInUse(OSError):
    pass


class _Server(ThreadingHTTPServer):
    # On Windows, SO_REUSEADDR lets a second server bind a port that's already in use; ask for it exclusively.
    allow_reuse_address = sys.platform != "win32"

    def server_bind(self) -> None:
        if sys.platform == "win32":
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        super().server_bind()


def make_server(
    project: Project,
    port: int = 8765,
    read_only: bool = False,
    tries: int = 1,
    embed: bool = False,
    diff_base: str | None = None,
    by_group: bool = False,
) -> tuple[ThreadingHTTPServer, State]:
    """Bind the HTTP server without starting it. Port 0 picks a free port; with ``tries`` > 1, a busy port
    moves on to the next one (port, port+1, ...). Raises ``diff.DiffError`` for a ``diff_base`` git can't read."""
    state = State(project, read_only=read_only, embed=embed, diff_base=diff_base, by_group=by_group)
    title = project.inputs[0].stem if len(project.inputs) == 1 else "diagram"
    server = None
    for p in range(port, port + max(tries, 1)) if port else [0]:
        try:
            server = _Server(("127.0.0.1", p), _handler(state, title))
            break
        except OSError as e:
            if e.errno != errno.EADDRINUSE:
                raise
    if server is None:
        last = port + max(tries, 1) - 1
        span = f"ports {port}-{last} are" if last > port else f"port {port} is"
        raise PortInUse(f"{span} already in use (another qdbd serve?); pick one with --port")
    server.daemon_threads = True
    return server, state


def poll_once(state: State) -> bool:
    """Reload if any schema file changed; returns True when a reload happened."""
    if not state.changed():
        return False
    try:
        state.reload()
    except Exception as e:  # keep serving on unexpected errors
        print(f"[qdbd] reload failed: {e}", file=sys.stderr, flush=True)
    return True


def serve(
    project: Project,
    port: int = 8765,
    open_browser: bool = True,
    read_only: bool = False,
    tries: int = 1,
    embed: bool = False,
    diff_base: str | None = None,
    by_group: bool = False,
) -> int:
    try:
        server, state = make_server(
            project, port, read_only=read_only, tries=tries, embed=embed, diff_base=diff_base, by_group=by_group
        )
    except (PortInUse, diff.DiffError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    for d in state.diagnostics:
        print(d["text"], file=sys.stderr)
    url = f"http://127.0.0.1:{server.server_address[1]}/"
    if read_only:
        print(f"[qdbd] serving {len(state.files)} file(s) read-only at {url}")
        print(f"[qdbd] nothing is written to disk. To share it: cloudflared tunnel --url {url}")
    else:
        print(f"[qdbd] serving {len(state.files)} file(s) at {url}  (layout: {display_path(project.sidecar)})")
    print("[qdbd] Ctrl+C to stop", flush=True)

    def watch() -> None:
        while True:
            time.sleep(0.3)
            poll_once(state)

    threading.Thread(target=watch, daemon=True).start()
    if open_browser:
        threading.Timer(0.3, lambda: webbrowser.open(url)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n[qdbd] stopped")
    finally:
        server.server_close()
    return 0
