/* Pure helpers over `qdbd check --format json --symbols` output and schema text. No vscode import, so
 * they run under `node --test`. The Python parser stays the only parser: these only look things up in
 * its report, or make cheap guesses about plain text (is this a QuickDBD file? which word is under the cursor?). */

export interface Diag {
  path: string;
  line: number;
  message: string;
  severity: "error" | "warning";
}

export interface Column {
  name: string;
  line: number;
  // qdbd 0.1.18+: shown in the sidebar when present
  type?: string | null;
  pk?: boolean;
  fk?: boolean;
}

export interface Table {
  name: string;
  aliases: string[];
  file: string;
  line: number;
  endLine: number;
  columns: Column[];
  doc?: string; // qdbd 0.1.18+: the table's `#` comments
}

export interface Report {
  ok: boolean;
  errors: number;
  warnings: number;
  diagnostics: Diag[];
  tables?: Table[];
}

/** What `qdbd` is run on: `paths` relative to `cwd`, so report paths come back relative to `cwd` too. */
export interface Target {
  cwd: string;
  paths: string[];
}

export function targetKey(t: Target): string {
  return t.cwd + "\0" + t.paths.join("\0");
}

const SEPARATOR = /^\s*-+\s*$/;
const KEYED = /(^|\s)(PK|FK)(\s|$)|^\s*rel\s/i;

/** A header line followed by a `---` separator, i.e. at least one table. */
export function hasTable(text: string): boolean {
  const lines = text.split(/\r?\n/, 5000);
  for (let i = 1; i < lines.length; i++) {
    const prev = lines[i - 1].trim();
    if (SEPARATOR.test(lines[i]) && prev && !prev.startsWith("#")) return true;
  }
  return false;
}

/** Strict enough to switch a plain .txt to QuickDBD: a table plus a PK/FK/rel line. */
export function looksLikeQuickdbd(text: string): boolean {
  if (!hasTable(text)) return false;
  return text.split(/\r?\n/, 5000).some((l) => !l.trimStart().startsWith("#") && KEYED.test(l));
}

// A DBML top-level declaration, as `parser.syntax_of` tests it: `Table name [as alias] [settings] {` (the `{` may be on
// the next line), or `Ref:` with a relationship. No valid QuickDBD file has one: a QuickDBD table header can't hold
// `{`, a column line can't be a keyword, a name and then `{`, and a `Ref:` column has no relationship operator.
// A name: plain dotted parts, or parts with quoted pieces (`"sales"."customers"`); each repeat starts at a quote.
const NAME = String.raw`([\p{L}\p{N}_.]*(?:"[^"]*"[\p{L}\p{N}_.]*)+|[\p{L}\p{N}_.]+)`;
const DBML_HEAD = new RegExp(
  String.raw`^\s*((table|enum|tablegroup|tablepartial|records)\s+${NAME}(\s*\([^)]*\))?|project(\s+${NAME})?)` +
    String.raw`(\s+as\s+${NAME})?\s*(\[[^\]]*\])?\s*(?<brace>\{.*)?(\/\/.*)?$`,
  "iu",
);
const DBML_REF =
  /^\s*ref(\s+("[^"]*"|[\p{L}\p{N}_]+))?\s*(\{\s*(\/\/.*)?$|:\s*[\p{L}\p{N}_"]+[\p{L}\p{N}_".()\s,]*?\s*\??(<>|<|>|-)\??\s*[\p{L}\p{N}_"])/iu;

function stripBlockComments(text: string): string {
  let out = "";
  let i = 0;
  for (let start = text.indexOf("/*"); start !== -1; start = text.indexOf("/*", i)) {
    out += text.slice(i, start);
    const end = text.indexOf("*/", start + 2);
    if (end === -1) return out;
    i = end + 2;
  }
  return out + text.slice(i);
}

/** A DBML schema (dbdiagram.io's syntax), which qdbd reads too. */
export function looksLikeDbml(text: string): boolean {
  const lines = stripBlockComments(text).split(/\r?\n/, 5000);
  return lines.some((line, k) => {
    if (DBML_REF.test(line)) return true;
    const m = DBML_HEAD.exec(line);
    if (!m) return false;
    if (m.groups?.brace) return true;
    const next = lines.slice(k + 1).find((x) => x.trim());
    return next?.trimStart().startsWith("{") ?? false;
  });
}

/** "int · PK" for the sidebar: the type, then the keys. */
export function columnDetail(c: Column): string {
  const keys = [c.pk && "PK", c.fk && "FK"].filter(Boolean).join(", ");
  return [c.type, keys].filter(Boolean).join(" · ");
}

/** The report's tables grouped by file, files in path order and tables by name. */
export function tablesByFile(report: Report): { file: string; tables: Table[] }[] {
  const byFile = new Map<string, Table[]>();
  for (const t of report.tables ?? []) byFile.set(t.file, [...(byFile.get(t.file) ?? []), t]);
  const name = (a: Table, b: Table) => a.name.localeCompare(b.name, undefined, { sensitivity: "base" });
  return [...byFile.keys()].sort().map((file) => ({ file, tables: byFile.get(file)!.sort(name) }));
}

/** The table whose lines include `line` (1-based) in `file` (a report path). */
export function tableAt(report: Report, file: string, line: number): Table | undefined {
  return (report.tables ?? []).find((t) => t.file === file && line >= t.line && line <= t.endLine);
}

/** A table by name or alias: exact first, then case-insensitive (QuickDBD's default). */
export function findTable(report: Report, name: string): Table | undefined {
  const tables = report.tables ?? [];
  const lower = name.toLowerCase();
  return (
    tables.find((t) => t.name === name || t.aliases.includes(name)) ??
    tables.find((t) => t.name.toLowerCase() === lower || t.aliases.some((a) => a.toLowerCase() === lower))
  );
}

export function findColumn(table: Table, name: string): Column | undefined {
  const lower = name.toLowerCase();
  return table.columns.find((c) => c.name === name) ?? table.columns.find((c) => c.name.toLowerCase() === lower);
}

const REF = /("[^"]*"|[^\s".#]+)(?:\.("[^"]*"|[^\s".#]+))?/g;
// DBML: an unquoted name is letters, digits and _, so `[ref: > users.id, not null]` ends at `,` / `]`.
const DBML_NAMES = /("[^"]*"|[\p{L}\p{N}_]+)(?:\.("[^"]*"|[\p{L}\p{N}_]+))?/gu;

/** The `Table` or `Table.Column` reference under character `ch` of a line, quotes removed. */
export function refAt(text: string, ch: number, dbml = false): { table: string; column?: string } | undefined {
  const hash = commentStart(text, dbml);
  if (hash >= 0 && ch >= hash) return undefined;
  for (const m of text.slice(0, hash >= 0 ? hash : undefined).matchAll(dbml ? DBML_NAMES : REF)) {
    const start = m.index ?? 0;
    if (ch < start || ch > start + m[0].length) continue;
    const unquote = (s: string) => s.replace(/^"|"$/g, "");
    return m[2] === undefined ? { table: unquote(m[1]) } : { table: unquote(m[1]), column: unquote(m[2]) };
  }
  return undefined;
}

/** Where a line's comment starts: `#` in QuickDBD, `//` in DBML (whose '…' strings are skipped too); -1 if none. */
function commentStart(text: string, dbml = false): number {
  let quote = "";
  for (let i = 0; i < text.length; i++) {
    if (quote) {
      if (text[i] === quote) quote = "";
    } else if (text[i] === '"' || (dbml && text[i] === "'")) quote = text[i];
    else if (dbml ? text.startsWith("//", i) : text[i] === "#") return i;
  }
  return -1;
}

/** "qdbd 0.1.16" -> [0, 1, 16] */
export function parseVersion(out: string): number[] | undefined {
  const m = /(\d+)\.(\d+)\.(\d+)/.exec(out);
  return m ? [Number(m[1]), Number(m[2]), Number(m[3])] : undefined;
}

export function atLeast(v: number[], min: number[]): boolean {
  for (let i = 0; i < min.length; i++) {
    if ((v[i] ?? 0) !== min[i]) return (v[i] ?? 0) > min[i];
  }
  return true;
}

/** The first http(s) URL in some CLI output (`qdbd serve`'s "serving … at URL", `qdbd share`'s link). */
export function firstUrl(out: string): string | undefined {
  return /https?:\/\/[^\s)]+/.exec(out)?.[0];
}

/** `firstUrl` over complete lines only: a chunk can end mid-URL ("http://127.0.0.1:54"), which would match. */
export function firstUrlInLines(out: string): string | undefined {
  return firstUrl(out.slice(0, out.lastIndexOf("\n") + 1));
}
