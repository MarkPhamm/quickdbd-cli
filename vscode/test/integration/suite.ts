/* End-to-end checks inside VS Code (see run.mjs): detection, outline, go-to-definition across files,
 * diagnostics on unsaved edits, the preview panel, HTML export, comparing with a git ref, dbt import, sharing (off by
 * default, disclaimer first), and (with QDBD_TEST_INSTALL) installing qdbd. */
import assert from "node:assert/strict";
import { execFileSync } from "node:child_process";
import * as fs from "node:fs";
import * as path from "node:path";
import * as vscode from "vscode";
import type { Api } from "../../src/extension.ts";

async function until<T>(what: string, probe: () => T | undefined | Promise<T | undefined>, ms = 30000): Promise<T> {
  const end = Date.now() + ms;
  for (;;) {
    const v = await probe();
    if (v) return v;
    if (Date.now() > end) throw new Error(`timed out waiting for: ${what}`);
    await new Promise((r) => setTimeout(r, 100));
  }
}

function step(name: string): void {
  console.log(`  ✓ ${name}`);
}

/** Put a document back to `text` and save it. Not the undo command: that acts on the focused editor, and nothing in
 * the test window has focus while another app is in front, so it would quietly do nothing. */
async function restore(editor: vscode.TextEditor, text: string): Promise<void> {
  const doc = editor.document;
  await editor.edit((e) => e.replace(new vscode.Range(doc.positionAt(0), doc.positionAt(doc.getText().length)), text));
  await doc.save();
}

export async function run(): Promise<void> {
  const ws = vscode.workspace.workspaceFolders![0].uri.fsPath;
  const file = path.join(ws, "examples", "synthetic", "finance.txt");
  await vscode.window.showTextDocument(await vscode.workspace.openTextDocument(file));
  const doc = await until("finance.txt detected as QuickDBD", () =>
    vscode.workspace.textDocuments.find((d) => d.uri.fsPath === file && d.languageId === "quickdbd"),
  );
  const editor = await vscode.window.showTextDocument(doc);
  step("plain .txt detected as QuickDBD");

  const symbols = await until("outline", async () => {
    const s = await vscode.commands.executeCommand<vscode.DocumentSymbol[]>("vscode.executeDocumentSymbolProvider", doc.uri);
    return s?.length ? s : undefined;
  });
  const ledger = symbols.find((s) => s.name === "Ledger");
  assert.ok(ledger && ledger.children.some((c) => c.name === "LedgerId"), "Ledger with its columns");
  step(`outline: ${symbols.length} tables`);

  const local = new Set(symbols.map((s) => s.name));
  const lines = doc.getText().split("\n");
  const at = lines.findIndex((l) => {
    const m = /FK [<>0-]+ (\w+)\./.exec(l);
    return m && !local.has(m[1]);
  });
  assert.ok(at >= 0, "a foreign key into another file");
  const target = /FK [<>0-]+ (\w+)\./.exec(lines[at])!;
  const pos = new vscode.Position(at, lines[at].indexOf(target[1], target.index + 3) + 1);
  const defs = await vscode.commands.executeCommand<(vscode.Location | vscode.LocationLink)[]>(
    "vscode.executeDefinitionProvider",
    doc.uri,
    pos,
  );
  const uri = defs[0] && ("uri" in defs[0] ? defs[0].uri : defs[0].targetUri);
  assert.ok(uri && uri.fsPath !== file, `F12 on ${target[1]} jumps to another file`);
  step(`go to definition: ${target[1]} -> ${path.basename(uri.fsPath)}`);

  const original = doc.getText();
  await editor.edit((e) => e.insert(new vscode.Position(doc.lineCount, 0), "\nBroken\n-\nId int FK >- Nope.Id\n"));
  await until("error for the unsaved edit", () =>
    vscode.languages.getDiagnostics(doc.uri).find((d) => d.message.includes("Nope")),
  );
  step("diagnostics for unsaved text");
  await restore(editor, original);
  await until("error cleared", () => (vscode.languages.getDiagnostics(doc.uri).length === 0 ? true : undefined));
  step("diagnostics cleared");

  // A standalone file next to another project is checked on its own, not merged with it.
  const sample = path.join(ws, "examples", "quickdbd-sample.txt");
  await vscode.window.showTextDocument(await vscode.workspace.openTextDocument(sample));
  const sampleDoc = await until("quickdbd-sample.txt detected as QuickDBD", () =>
    vscode.workspace.textDocuments.find((d) => d.uri.fsPath === sample && d.languageId === "quickdbd"),
  );
  const sampleSymbols = await vscode.commands.executeCommand<vscode.DocumentSymbol[]>(
    "vscode.executeDocumentSymbolProvider",
    sampleDoc.uri,
  );
  assert.ok(sampleSymbols?.some((s) => s.name === "Customer"), "the sample's own outline");
  const stray = vscode.languages.getDiagnostics().filter(([, d]) => d.length);
  assert.deepEqual(stray.map(([u, d]) => `${path.basename(u.fsPath)}: ${d[0].message}`), [], "no errors anywhere");
  step(`standalone file next to another project: ${sampleSymbols.length} tables, no errors`);
  await vscode.window.showTextDocument(doc);

  await vscode.commands.executeCommand("quickdbd.openPreview");
  const tab = await until("preview panel", () =>
    vscode.window.tabGroups.all
      .flatMap((g) => g.tabs)
      .find((t) => t.input instanceof vscode.TabInputWebview && t.label.startsWith("ERD")),
  );
  step(`preview opened: ${tab.label}`);

  const webviewTab = (label: string) => () =>
    vscode.window.tabGroups.all
      .flatMap((g) => g.tabs)
      .find((t) => t.input instanceof vscode.TabInputWebview && t.label === label);

  await vscode.window.showTextDocument(doc);
  // Not awaited: the command ends on a "Wrote …" notification that waits to be dismissed.
  void vscode.commands.executeCommand("quickdbd.exportHtml", { output: "synthetic.html" });
  const page = path.join(ws, "examples", "synthetic", "synthetic.html");
  await until("synthetic.html", () => fs.existsSync(page) && fs.readFileSync(page, "utf8").includes('id="qdbd-data"'));
  step("export HTML page");

  await vscode.commands.executeCommand("quickdbd.compare", { ref: "HEAD" });
  await until("compare panel", webviewTab("ERD: synthetic vs HEAD"));
  step("compare with HEAD");

  await vscode.commands.executeCommand("quickdbd.importDbt", {
    manifest: path.join(ws, "jaffle", "target", "manifest.json"),
    output: "erd",
  });
  const imported = fs.readdirSync(path.join(ws, "jaffle", "erd")).filter((f) => f.endsWith(".txt"));
  assert.ok(imported.length > 0, "schema files written");
  await until("imported schema's diagram", webviewTab("ERD: erd"));
  assert.equal(vscode.window.activeTextEditor?.document.languageId, "quickdbd");
  step(`dbt import: ${imported.join(", ")}, opened with its diagram`);

  // Importing again into the same folder asks first; dismissing the dialog keeps a hand edit.
  const edited = path.join(ws, "jaffle", "erd", imported[0]);
  fs.appendFileSync(edited, "# HAND EDIT\n");
  const win = vscode.window as { showWarningMessage: unknown };
  const realWarning = win.showWarningMessage;
  const asked: string[] = [];
  win.showWarningMessage = async (message: string, opts: vscode.MessageOptions) => {
    if (opts?.modal) asked.push(message);
    return undefined; // dismissed
  };
  try {
    await vscode.commands.executeCommand("quickdbd.importDbt", { manifest: path.join(ws, "jaffle", "target", "manifest.json"), output: "erd" });
  } finally {
    win.showWarningMessage = realWarning;
  }
  assert.match(asked[0] ?? "", new RegExp(`^erd/ already has ${imported.length} schema files: ${imported[0]}`));
  assert.match(fs.readFileSync(edited, "utf8"), /# HAND EDIT\n$/, "nothing written");
  step("dbt import into a folder with schema files asks first");

  // DBML: a .dbml file opens as DBML, with an outline, live errors and its diagram.
  const team = path.join(ws, "dbml", "team.dbml");
  await vscode.window.showTextDocument(await vscode.workspace.openTextDocument(team));
  const teamDoc = await until("team.dbml opened as DBML", () =>
    vscode.workspace.textDocuments.find((d) => d.uri.fsPath === team && d.languageId === "dbml"),
  );
  const teamSymbols = await until("DBML outline", async () => {
    const s = await vscode.commands.executeCommand<vscode.DocumentSymbol[]>("vscode.executeDocumentSymbolProvider", teamDoc.uri);
    return s?.length ? s : undefined;
  });
  assert.equal(teamSymbols.length, 10);
  const teamEditor = await vscode.window.showTextDocument(teamDoc);
  const teamText = teamDoc.getText();
  await teamEditor.edit((e) => e.insert(new vscode.Position(teamDoc.lineCount, 0), "\nRef: visits.guest_sk > nowhere.id\n"));
  await until("DBML error for the unsaved edit", () =>
    vscode.languages.getDiagnostics(teamDoc.uri).find((d) => d.message.includes("nowhere")),
  );
  await restore(teamEditor, teamText);
  await until("DBML error cleared", () => (vscode.languages.getDiagnostics(teamDoc.uri).length === 0 ? true : undefined));
  // F12 on an inline ref's column lands on the column (line 3), not the table header.
  await teamEditor.edit((e) => e.insert(new vscode.Position(teamDoc.lineCount, 0), "\nTable probe {\n  g integer [ref: > guests.guest_sk, not null]\n}\n"));
  const inline = teamDoc.lineCount - 3;
  const inlineDefs = await until("F12 on an inline DBML ref", async () => {
    const at = new vscode.Position(inline, teamDoc.lineAt(inline).text.indexOf("guest_sk,") + 2);
    const d = await vscode.commands.executeCommand<(vscode.Location | vscode.LocationLink)[]>("vscode.executeDefinitionProvider", teamDoc.uri, at);
    return d?.length ? d : undefined;
  });
  const inlineRange = "range" in inlineDefs[0] ? inlineDefs[0].range : inlineDefs[0].targetRange;
  assert.equal(inlineRange.start.line, 2, "the guest_sk column of guests");
  await restore(teamEditor, teamText);
  await vscode.commands.executeCommand("quickdbd.openPreview");
  await until("DBML diagram", webviewTab("ERD: dbml"));
  step(`DBML: detected, outline (${teamSymbols.length} tables), live errors, diagram`);

  await vscode.window.showTextDocument(teamDoc);
  await vscode.commands.executeCommand("quickdbd.convertToQuickdbd", { output: "../dbml-quickdbd" });
  const converted = path.join(ws, "dbml-quickdbd", "team.txt");
  const convertedDoc = await until("converted schema opened as QuickDBD", () =>
    vscode.workspace.textDocuments.find((d) => d.uri.fsPath === converted && d.languageId === "quickdbd"),
  );
  await new Promise((r) => setTimeout(r, 1500));
  assert.deepEqual(vscode.languages.getDiagnostics(convertedDoc.uri), [], "the converted schema has no errors");
  step("convert DBML to QuickDBD");

  const extra = path.join(ws, "mixed", "extra.txt");
  const extraDoc = await vscode.workspace.openTextDocument(extra);
  await vscode.window.showTextDocument(extraDoc);
  const mixedSymbols = await until("mixed folder outline", async () => {
    const s = await vscode.commands.executeCommand<vscode.DocumentSymbol[]>("vscode.executeDocumentSymbolProvider", extraDoc.uri);
    return s?.length ? s : undefined;
  });
  assert.ok(mixedSymbols.some((s) => s.name === "visit_notes"));
  assert.deepEqual(vscode.languages.getDiagnostics(extraDoc.uri), [], "a QuickDBD FK into a DBML table resolves");
  step("mixed folder: QuickDBD file linking to a DBML table");

  // The sidebar lists every schema in the workspace, checked, without opening their files.
  const api = vscode.extensions.getExtension("MarkPhamm.quickdbd")!.exports as Api;
  await vscode.commands.executeCommand("workbench.view.extension.quickdbd");
  const listed = await until("sidebar schemas, checked", async () => {
    const all = await api.schemas();
    const titles = ["synthetic", "quickdbd-sample", "erd", "dbml", "mixed"];
    return titles.every((t) => all.some((x) => x.title === t && x.tables)) ? all : undefined;
  });
  const hidden = listed.filter((x) => path.relative(ws, x.file).split(path.sep).some((part) => part.startsWith(".")));
  assert.deepEqual(hidden.map((x) => x.file), [], "nothing from hidden folders (.history, .vscode-test, …)");
  step(`sidebar: ${listed.map((x) => `${x.title} (${x.tables} tables)`).join(", ")}`);
  const language = (title: string) => listed.find((x) => x.title === title)?.language;
  assert.deepEqual(["dbml", "quickdbd-sample", "mixed"].map(language), ["dbml", "quickdbd", undefined], "row menus convert to the other syntax");
  step("sidebar: each schema knows its syntax (a mixed folder has none)");

  // run.mjs allows sharing in the workspace's settings.json; only a user setting may turn it on.
  assert.equal(vscode.workspace.getConfiguration("quickdbd").get("allowSharing"), false, "a workspace can't allow sharing");
  step("sharing is off, and a workspace setting can't turn it on");

  // A .dbml file created on disk (a git pull, another tool) shows up without a manual refresh.
  fs.writeFileSync(path.join(ws, "fresh", "new.dbml"), "Table a {\n  id int [pk]\n}\n"); // fresh/ made by run.mjs
  await until("new .dbml file in the sidebar", async () => (await api.schemas()).some((x) => x.title === "fresh" && x.tables === 1));
  step("sidebar picks up a .dbml file created on disk");

  // A file deleted or restored on disk (git checkout, git pull) re-checks the rest of its project.
  const ySchema = path.join(ws, "gone", "y.txt");
  const yDoc = await vscode.workspace.openTextDocument(ySchema);
  await vscode.window.showTextDocument(yDoc);
  await until("gone/ checked", async () => (await api.schemas()).find((x) => x.title === "gone" && x.tables === 2));
  assert.deepEqual(vscode.languages.getDiagnostics(yDoc.uri), []);
  const xSchema = path.join(ws, "gone", "x.txt");
  const xText = fs.readFileSync(xSchema, "utf8");
  fs.unlinkSync(xSchema);
  await until("y.txt's FK breaks once x.txt is deleted", () =>
    vscode.languages.getDiagnostics(yDoc.uri).find((d) => d.message.includes("'X'")),
  );
  await until("gone/ down to 1 table", async () => (await api.schemas()).find((x) => x.title === "gone" && x.tables === 1));
  fs.writeFileSync(xSchema, xText);
  await until("y.txt clean once x.txt is back", () => (vscode.languages.getDiagnostics(yDoc.uri).length === 0 ? true : undefined));
  // With no editor on the project, a file added on disk shows up in the sidebar's count.
  await vscode.window.showTextDocument(yDoc);
  await vscode.commands.executeCommand("workbench.action.closeActiveEditor");
  fs.writeFileSync(path.join(ws, "gone", "z.txt"), "Z\n-\nId PK int\n");
  await until("gone/ up to 3 tables", async () => (await api.schemas()).find((x) => x.title === "gone" && x.tables === 3));
  await vscode.commands.executeCommand("quickdbd.refreshSchemas");
  await until("gone/ still 3 tables after Refresh", async () => (await api.schemas()).find((x) => x.title === "gone" && x.tables === 3));
  step("a file deleted, restored or added on disk re-checks the rest of its project");

  // With unsaved text in one editor and a clean sibling open, a file created or deleted beside them must not make the
  // check forget the unsaved text. The document opened first is dirty in one round, the other in the next.
  const goneTables = async () => (await api.schemas()).find((x) => x.title === "gone")?.tables;
  const nopeErrors = (d: vscode.TextDocument) => vscode.languages.getDiagnostics(d.uri).filter((x) => x.message.includes("'Nope'"));
  const wSchema = path.join(ws, "gone", "w.txt");
  const gone = [xSchema, ySchema].map((f) => vscode.workspace.openTextDocument(f));
  for (const [dirtyDoc, cleanDoc] of [
    [await gone[0], await gone[1]],
    [await gone[1], await gone[0]],
  ]) {
    await vscode.window.showTextDocument(cleanDoc);
    const dirtyEditor = await vscode.window.showTextDocument(dirtyDoc);
    await dirtyEditor.edit((e) => e.insert(new vscode.Position(3, 0), "Bad int FK >- Nope.Id\n"));
    assert.ok(dirtyDoc.isDirty && !cleanDoc.isDirty);
    await until("the unsaved error shows", () => nopeErrors(dirtyDoc).length || undefined);
    const tables = await until("gone/ counted", goneTables);
    fs.writeFileSync(wSchema, "W\n-\nId PK int\n");
    await until("gone/ has w.txt", async () => ((await goneTables()) === tables + 1 ? true : undefined));
    assert.equal(nopeErrors(dirtyDoc).length, 1, `${path.basename(dirtyDoc.fileName)}: unsaved error kept after a file is created`);
    fs.unlinkSync(wSchema);
    await until("gone/ without w.txt", async () => ((await goneTables()) === tables ? true : undefined));
    assert.equal(nopeErrors(dirtyDoc).length, 1, `${path.basename(dirtyDoc.fileName)}: unsaved error kept after a file is deleted`);
    await restore(await vscode.window.showTextDocument(dirtyDoc), fs.readFileSync(dirtyDoc.fileName, "utf8"));
    await until("unsaved error gone once reverted", () => (nopeErrors(dirtyDoc).length ? undefined : true));
  }
  step("a file created or deleted beside a dirty editor and a clean sibling keeps the unsaved diagnostics");

  // A schema row's button acts on that schema, not the active editor's.
  const sampleRow = listed.find((x) => x.title === "quickdbd-sample")!;
  await vscode.commands.executeCommand("quickdbd.openPreview", { kind: "schema", target: sampleRow.target, file: sampleRow.file });
  await until("sample diagram from its sidebar row", webviewTab("ERD: quickdbd-sample"));
  step("open diagram from a sidebar row");

  await testShareDisclaimer({ kind: "schema", target: sampleRow.target, file: sampleRow.file });

  // Open in Browser: plain `qdbd serve` (with the editor pane), reused when opened again.
  await vscode.window.showTextDocument(await vscode.workspace.openTextDocument(sampleRow.file));
  const url = (await vscode.commands.executeCommand("quickdbd.openInBrowser", { open: false })) as string | undefined;
  assert.ok(typeof url === "string" && url.startsWith("http://127.0.0.1:"), `a localhost URL, got ${url}`);
  assert.match(await (await fetch(url)).text(), /id="side"/, "the page has the editor pane");
  assert.equal(await vscode.commands.executeCommand("quickdbd.openInBrowser", { open: false }), url, "the server is reused");
  step(`open in browser: ${url}`);

  // New Schema File writes a starter, opens it with its diagram, and the sidebar picks it up from the file watcher.
  await vscode.commands.executeCommand("quickdbd.newSchema", { output: "starter/schema.txt" });
  // Alone in its folder, the schema is the folder's: "starter".
  await until("starter's diagram", webviewTab("ERD: starter"));
  await until("starter in the sidebar", async () => (await api.schemas()).some((x) => x.title === "starter" && x.tables === 2));
  step("new schema file: opened with its diagram, listed in the sidebar");

  await testUntitled();
  await testUnsavedExport(ws);
  await testMcp(api, ws);
  if (process.env.QDBD_TEST_INSTALL) await testInstall(doc);

  // QDBD_HOLD=ms keeps the window open (cursor on Ledger, so the preview should select it) for a screenshot.
  const hold = Number(process.env.QDBD_HOLD || 0);
  if (hold) {
    for (const cmd of ["workbench.action.closeAuxiliaryBar", "notifications.clearAll"]) {
      await vscode.commands.executeCommand(cmd).then(undefined, () => undefined);
    }
    await vscode.window.showTextDocument(doc, vscode.ViewColumn.One);
    const line = new vscode.Position(ledger.selectionRange.start.line + 2, 0);
    vscode.window.activeTextEditor!.selection = new vscode.Selection(line, line);
    await new Promise((r) => setTimeout(r, hold));
  }
}

/** Share asks before anything else: off, a warning pointing at the setting; on, the disclaimer dialog, and
 * dismissing it signs in to nothing and uploads nothing. The dialogs are answered by replacing showWarningMessage:
 * this suite shares the extension's `vscode` API object. */
async function testShareDisclaimer(row: unknown): Promise<void> {
  const asked: { message: string; modal: boolean; detail: string }[] = [];
  const win = vscode.window as { showWarningMessage: unknown };
  const auth = vscode.authentication as { getSession: unknown };
  const realWarning = win.showWarningMessage;
  const realSession = auth.getSession;
  let signIns = 0;
  win.showWarningMessage = async (message: string, ...rest: unknown[]) => {
    const opts = typeof rest[0] === "object" ? (rest[0] as vscode.MessageOptions) : {};
    asked.push({ message, modal: !!opts.modal, detail: opts.detail ?? "" });
    return undefined; // dismissed
  };
  auth.getSession = async () => {
    signIns++;
    throw new Error("no sign-in in tests");
  };
  const config = vscode.workspace.getConfiguration("quickdbd");
  try {
    await vscode.commands.executeCommand("quickdbd.share", row);
    assert.equal(asked.length, 1);
    assert.match(asked[0].message, /^Sharing is off/);
    await config.update("allowSharing", true, vscode.ConfigurationTarget.Global);
    await vscode.commands.executeCommand("quickdbd.share", row);
    assert.equal(asked.length, 2);
    assert.ok(asked[1].modal, "the disclaimer is a modal dialog");
    assert.match(asked[1].message, /^Share quickdbd-sample as a secret gist\?/);
    assert.match(asked[1].detail, /not liable/);
    assert.equal(signIns, 0, "nothing happens until Share is pressed");
  } finally {
    win.showWarningMessage = realWarning;
    auth.getSession = realSession;
    await config.update("allowSharing", undefined, vscode.ConfigurationTarget.Global);
  }
  step("share: off shows a warning; on, the disclaimer dialog comes first and dismissing it uploads nothing");
}

/** The MCP server offered to AI chat, then `qdbd mcp` itself: discover, and a tool call that sees the projects. */
async function testMcp(api: Api, ws: string): Promise<void> {
  const defs = await api.mcpServers();
  assert.deepEqual(defs.map((d) => [d.label, d.args]), [["QuickDBD", ["mcp", "--root", ws]]]);
  const exe = vscode.workspace.getConfiguration("quickdbd").get<string>("qdbdPath")!;
  const meta = { "io.modelcontextprotocol/protocolVersion": "2026-07-28", "io.modelcontextprotocol/clientCapabilities": {} };
  const input = [
    { jsonrpc: "2.0", id: 1, method: "server/discover", params: { _meta: meta } },
    { jsonrpc: "2.0", id: 2, method: "tools/call", params: { name: "list_projects", arguments: {}, _meta: meta } },
  ].map((m) => JSON.stringify(m) + "\n").join("");
  const out = execFileSync(exe, defs[0].args, { cwd: defs[0].cwd, input, timeout: 60000 }).toString();
  const [discover, projects] = out.trim().split("\n").map((l) => JSON.parse(l));
  assert.equal(discover.result.resultType, "complete");
  assert.ok(discover.result.ttlMs >= 0 && discover.result.cacheScope, "caching hints");
  assert.equal(discover.result._meta["io.modelcontextprotocol/serverInfo"].name, "qdbd");
  const text: string = projects.result.content[0].text;
  assert.ok(text.includes("synthetic") && text.includes("jaffle (dbt)"), text);
  step("MCP server for AI chat: qdbd mcp answers discover and list_projects");
}

/** Without quickdbd.qdbdPath, install qdbd (from this checkout, QDBD_PIP_SPEC) into the extension's own virtualenv,
 * then check that errors are reported again. Only meaningful where no new-enough qdbd is on PATH. */
async function testInstall(doc: vscode.TextDocument): Promise<void> {
  await vscode.workspace.getConfiguration("quickdbd").update("qdbdPath", undefined, vscode.ConfigurationTarget.Workspace);
  const ok = await vscode.commands.executeCommand<boolean>("quickdbd.installCli");
  assert.equal(ok, true, "installCli reports success");
  const editor = await vscode.window.showTextDocument(doc);
  const original = doc.getText();
  await editor.edit((e) => e.insert(new vscode.Position(doc.lineCount, 0), "\nBroken\n-\nId int FK >- Nowhere.Id\n"));
  await until("error from the installed qdbd", () =>
    vscode.languages.getDiagnostics(doc.uri).find((d) => d.message.includes("Nowhere")),
  120000);
  await restore(editor, original);
  step("installed qdbd into the extension's own virtualenv");
}

/** A schema pasted into a new untitled editor: live errors and an outline like a saved file, and the diagram commands
 * ask to save it rather than offering the workspace's other schemas. */
async function testUntitled(): Promise<void> {
  const doc = await vscode.workspace.openTextDocument({ language: "quickdbd", content: "T\n-\nId PK int\nX int FK >- Nope.Id\n" });
  const editor = await vscode.window.showTextDocument(doc);
  const err = await until("error in an untitled buffer", () => vscode.languages.getDiagnostics(doc.uri).find((d) => d.message.includes("Nope")));
  assert.equal(err.range.start.line, 3);
  const symbols = await until("untitled outline", async () => {
    const s = await vscode.commands.executeCommand<vscode.DocumentSymbol[]>("vscode.executeDocumentSymbolProvider", doc.uri);
    return s?.length ? s : undefined;
  });
  assert.deepEqual(symbols.map((s) => s.name), ["T"]);
  await editor.edit((e) => e.replace(new vscode.Range(3, 0, 3, 99), "X int"));
  await until("untitled error cleared", () => (vscode.languages.getDiagnostics(doc.uri).length === 0 ? true : undefined));
  const dbml = await vscode.workspace.openTextDocument({ language: "dbml", content: "Table a {\n  id int [ref: > nowhere.id]\n}\n" });
  await vscode.window.showTextDocument(dbml);
  await until("error in an untitled DBML buffer", () => vscode.languages.getDiagnostics(dbml.uri).find((d) => d.message.includes("nowhere")));
  await vscode.window.showTextDocument(doc);

  const win = vscode.window as { showQuickPick: unknown; showInformationMessage: unknown };
  const [realPick, realInfo] = [win.showQuickPick, win.showInformationMessage];
  const shown: string[] = [];
  win.showQuickPick = async (_items: unknown, opts?: vscode.QuickPickOptions) => {
    shown.push(`picker: ${opts?.title}`);
    return undefined;
  };
  win.showInformationMessage = async (message: string) => {
    shown.push(message);
    return undefined;
  };
  try {
    await vscode.commands.executeCommand("quickdbd.openPreview");
  } finally {
    win.showQuickPick = realPick;
    win.showInformationMessage = realInfo;
  }
  assert.equal(shown.length, 1, JSON.stringify(shown));
  assert.match(shown[0], /^Save this schema/, "asks to save, not which other schema");
  await vscode.commands.executeCommand("workbench.action.revertAndCloseActiveEditor");
  await vscode.window.showTextDocument(dbml);
  await vscode.commands.executeCommand("workbench.action.revertAndCloseActiveEditor");
  await until("diagnostics of closed untitled buffers dropped", () =>
    vscode.languages.getDiagnostics().some(([u]) => u.scheme === "untitled") ? undefined : true,
  );
  step("untitled schema: live errors, outline, and Open Diagram asks to save it");
}

/** Export and Convert run qdbd on files: with unsaved edits they save first, so the output has what the editor shows. */
async function testUnsavedExport(ws: string): Promise<void> {
  const file = path.join(ws, "dirty", "shop.txt");
  const doc = await vscode.workspace.openTextDocument(file);
  const editor = await vscode.window.showTextDocument(doc);
  await editor.edit((e) => e.insert(new vscode.Position(doc.lineCount, 0), "\nUnsavedTable\n-\nId PK int\n"));
  assert.ok(doc.isDirty);
  void vscode.commands.executeCommand("quickdbd.exportHtml", { output: "shop.html" });
  const page = path.join(ws, "dirty", "shop.html");
  const html = await until("shop.html", () => (fs.existsSync(page) ? fs.readFileSync(page, "utf8") : undefined));
  assert.ok(html.includes("UnsavedTable"), "the exported page has the unsaved table");
  assert.equal(doc.isDirty, false, "saved first");
  await editor.edit((e) => e.insert(new vscode.Position(doc.lineCount, 0), "\nAnother\n-\nId PK int\n"));
  await vscode.commands.executeCommand("quickdbd.convertToDbml", { output: "../dirty-dbml" });
  const dbml = await until("shop.dbml", () => {
    const f = path.join(ws, "dirty-dbml", "shop.dbml");
    return fs.existsSync(f) ? fs.readFileSync(f, "utf8") : undefined;
  });
  assert.match(dbml, /Table Another/, "the converted file has the unsaved table");
  step("export and convert save unsaved edits first");
}
