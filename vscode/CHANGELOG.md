# Changelog

## Unreleased

- A failed install or update of qdbd no longer deletes the working copy: the old environment is put back.
- The preview and **Open in Browser** no longer open a half-read server address (`http://127.0.0.1:54`) when `qdbd serve`'s startup line arrives in pieces.
- Creating or deleting a schema file next to an open one no longer drops the Problems and outline of unsaved edits when another file of the same project is open and saved.

## 0.7.1

- **Cmd+K V** / **Ctrl+K V** opens the diagram in DBML files too.
- The sidebar offers only the conversion to the other syntax: no more **Convert to DBML** on a DBML schema.
- **Go to Definition** (F12) on a DBML inline ref such as `[ref: > users.id, not null]` lands on the column, and text after `//` is no longer read as a reference.
- **Import dbt Project** and converting a folder schema ask before replacing schema files already in the output folder, so hand edits aren't lost.

## 0.7.0

- Schemas with a `# @dbt: PATH` line (qdbd 0.6.0+) take descriptions, tags and types from that dbt project's yml, and show drift warnings where the schema and dbt disagree. Saving a `.yml` or `.md` file now re-checks open schemas and the sidebar, so those stay current. See [dbt descriptions](https://qdbd.dev/dbt/#descriptions-from-dbt-yml).

## 0.6.1

- The description links the [60-second demo video](https://qdbd.dev/#demo).

## 0.6.0

- **Share as a Gist Link** is off by default, and hidden until you turn on the user setting **QuickDBD: Allow Sharing** (`quickdbd.allowSharing`). Sharing uploads the whole diagram to GitHub, which a client's data agreements may not allow; turning it on means you accept the [disclaimer](https://qdbd.dev/sharing/#disclaimer). A workspace can't turn it on.
- Each share then opens a dialog with a short disclaimer, and uploads nothing until you press **Share**.

## 0.5.0

- New: **AI agent tools**. In VS Code 1.101 or later, Copilot's agent mode (and any chat that uses MCP servers) gets QuickDBD's schema tools with no setup: list and describe tables, search, join paths with SQL, check edits, diff against git, render a diagram. The extension offers `qdbd mcp` for each workspace folder with a schema or a dbt project. See [AI Agents (MCP)](https://qdbd.dev/mcp/).
- The AI tools need qdbd 0.3.0 or later; everything else still works with 0.2.0.

## 0.4.3

- New: **Open in Browser** runs `qdbd serve` for the schema and opens it on localhost in your browser, with the diagram and an editor side by side. It's in **Actions**, a schema's right-click menu and the Command Palette.

## 0.4.2

- **Convert to DBML** and **Convert to QuickDBD Syntax** are in the sidebar's **Actions** too, for the schema in its header.

## 0.4.1

- Fix: 0.4.0 shipped without DBML's language settings, so in `.dbml` files **Toggle Line Comment**, bracket matching and auto-closing quotes didn't work.

## 0.4.0

- **DBML**: schemas written for [dbdiagram.io](https://dbdiagram.io) (`.dbml`, or DBML saved as `.txt`) get everything QuickDBD files do: highlighting, errors as you type, outline, go to definition, the diagram, export, share and compare. A folder can mix both syntaxes, with links between them.
- New: **Convert to DBML** and **Convert to QuickDBD Syntax**, from the editor or a schema's row in the sidebar. What the other syntax can't express is listed in the QuickDBD output channel.
- Needs qdbd 0.2.0 or later; the extension offers to install it.

## 0.3.1

- Fix: the sidebar listed schema files inside hidden folders, such as an editor's local-history copies or a `.vscode-test` sandbox, as broken schemas. Hidden folders are skipped now, as dependency and build folders already were.

## 0.3.0

- **The QuickDBD sidebar**: an Activity Bar icon opens **Schemas**, every schema in the workspace down to its tables and columns (types and keys with qdbd 0.1.18+), and **Actions**, every command one click away, including **Export…** and the new **New Schema File…**. With no qdbd or no schema yet, it shows the install or create buttons instead.
- Commands work without an open editor: from a sidebar row, the current schema, or a picker.

## 0.2.0

Everything works without a terminal:

- **Install qdbd** from the extension: when the CLI is missing or too old, one click installs it into a Python environment of the extension's own (Python 3.11+ or uv needed). **QuickDBD: Install or Update qdbd** does it any time.
- **Share as a Gist Link** signs in with VS Code's GitHub account instead of the gh CLI. It updates the same gist as before, so existing links keep working.
- New: **Compare with Git Ref…** opens the diagram coloured by what changed since a branch, tag or commit, and updates as you save.
- New: **Import dbt Project…** turns a dbt `target/manifest.json` into schema files and opens their diagram.
- New: **Export HTML Page** writes the interactive diagram as one file.

Needs qdbd 0.1.17+.

## 0.1.1

- Fix: a schema file next to a folder that is its own project (has a layout file) was checked together with that project, giving "Table already defined" errors and an empty diagram. It's now checked on its own.

## 0.1.0

First release: highlighting, live diagnostics, outline, workspace symbols, go to definition, the diagram preview with cursor sync, and export / share commands. Needs qdbd 0.1.16+.
