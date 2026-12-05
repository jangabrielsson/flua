import * as crypto from "crypto";
import * as fs from "fs";
import * as os from "os";
import * as path from "path";
import * as vscode from "vscode";
import { QaCache } from "./cache";
import { execFlua, fluaExecutable, runFluaTool, runInTerminal } from "./flua";

/** `flua --tool hubList`'s JSON document — the contract the tree renders. */
interface HubInfo {
  url: string;
  reachable: boolean;
  name?: string;
  model?: string;
  firmware?: string;
  error?: string;
}

interface QaInfo {
  id: number;
  name: string;
  type: string;
  room: string | null;
  modified?: number | null;
}

interface HubListDoc {
  hub: HubInfo;
  qas: QaInfo[];
}

type TreeNode =
  | { kind: "hub"; doc: HubListDoc }
  | { kind: "qa"; qa: QaInfo };

class HubProvider implements vscode.TreeDataProvider<TreeNode> {
  private doc?: HubListDoc;
  private resolvedFlua?: string;
  private sortMode: "name" | "id" = "name";
  private filter = "";
  private readonly onChange = new vscode.EventEmitter<void>();
  readonly onDidChangeTreeData = this.onChange.event;
  /** The QA the tree has selected — the fallback for context-menu
   * commands: VS Code does NOT pass the tree item's command.arguments to
   * other menu commands (only to the item's own click command), so the
   * selection is the reliable channel. */
  selectedQa?: QaInfo;

  constructor(
    private readonly context: vscode.ExtensionContext
  ) {}

  refresh(): void {
    this.doc = undefined;
    this.onChange.fire();
    void this.fetch();
  }

  /** Whether the last fetch reached the hub — the guard for the
   * always-online command (update): warn up front instead of failing deep
   * inside a flua call. View/download stay cache-or-fetch and skip it. */
  hubReachable(): boolean {
    return this.doc?.hub?.reachable === true;
  }

  /** The active hub's URL (for workspace provenance files). */
  hubUrl(): string {
    return this.doc?.hub?.url ?? "";
  }

  async fetch(): Promise<void> {
    const flua = fluaExecutable();
    this.resolvedFlua = flua;
    const result = await execFlua(flua, ["--tool", "hubList"]);
    if (result.code === 2) {
      // no HC3 credentials — the tree explains itself, no popup noise
      this.doc = {
        hub: { url: "", reachable: false, error: result.stderr.trim() || "no HC3 credentials" },
        qas: [],
      };
      this.onChange.fire();
      return;
    }
    // exit code 1 means "hub reachable but the house call failed" — the
    // JSON on stdout still carries the hub object and the error; show it
    try {
      const parsed = JSON.parse(result.stdout) as HubListDoc;
      if (parsed.hub) {
        this.doc = parsed;
      } else {
        throw new Error("no hub object");
      }
    } catch {
      if (result.code !== 0) {
        void vscode.window.showWarningMessage(
          `flua: cannot read the hub (flua at ${flua}) — ` +
            `${result.stderr.trim() || result.stdout.trim()}`
        );
        return;
      }
      this.doc = {
        hub: { url: "", reachable: false, error: "cannot parse `flua --tool hubList` output" },
        qas: [],
      };
    }
    this.onChange.fire();
  }

  getTreeItem(node: TreeNode): vscode.TreeItem {
    if (node.kind === "hub") {
      const hub = node.doc.hub;
      const item = new vscode.TreeItem(
        hub.name || "HC3 hub",
        vscode.TreeItemCollapsibleState.Expanded
      );
      item.contextValue = "fluaHub";
      item.iconPath = new vscode.ThemeIcon("home");
      const bits: string[] = [];
      if (hub.reachable) {
        if (hub.model) bits.push(hub.model);
        if (hub.firmware) bits.push(hub.firmware);
        const qas = this.visibleQas(node.doc.qas);
        bits.push(`${qas.length} QAs`);
        if (this.filter) bits.push(`filter "${this.filter}"`);
        if (this.sortMode === "id") bits.push("by id");
      }
      item.description = bits.join(" · ") || hub.error || "";
      item.tooltip = hub.url
        ? `${hub.name ?? "HC3 hub"} — ${hub.url}`
        : hub.error ?? "";
      if (this.resolvedFlua) {
        item.tooltip += `\nflua: ${this.resolvedFlua}`;
      }
      return item;
    }
    const qa = node.qa;
    const item = new vscode.TreeItem(
      qa.name,
      vscode.TreeItemCollapsibleState.None
    );
    item.contextValue = "fluaQa";
    item.description = `${qa.id} · ${qa.type}`;
    // the staleness badge: the project was unpacked from an older hub
    // version than the one hubList now reports — a re-download is due
    const project = projectEntry(this.context, this.hubSerial(), qa.id);
    if (
      project &&
      project.modified !== null &&
      qa.modified !== null &&
      qa.modified !== undefined &&
      qa.modified > project.modified
    ) {
      item.description += " · hub newer";
    }
    item.tooltip = qa.room ? `${qa.name} (${qa.id}) — ${qa.room}` : `${qa.name} (${qa.id})`;
    if (item.description.includes("hub newer")) {
      item.tooltip += "\nThe hub has a newer version than your download — Download again";
    }
    item.command = {
      command: "flua.hub.showActions",
      title: "QA actions",
      arguments: [qa],
    };
    return item;
  }

  /** Sort + filter, applied to the QA children of the hub node. */
  private visibleQas(qas: QaInfo[]): QaInfo[] {
    let out = qas;
    const needle = this.filter.trim().toLowerCase();
    if (needle) {
      out = out.filter(
        (qa) =>
          qa.name.toLowerCase().includes(needle) ||
          String(qa.id).includes(needle)
      );
    }
    return [...out].sort((a, b) =>
      this.sortMode === "id"
        ? (a.id ?? 0) - (b.id ?? 0)
        : a.name.localeCompare(b.name)
    );
  }

  cycleSort(): void {
    this.sortMode = this.sortMode === "name" ? "id" : "name";
    this.onChange.fire();
  }

  /** The cache key: the hub's serial (hcName), else the URL — several
   * hubs must never share one cache directory. */
  hubSerial(): string {
    const hub = this.doc?.hub;
    return (hub?.name || hub?.url || "hub").replace(/[^A-Za-z0-9_.-]+/g, "_");
  }

  async setFilter(): Promise<void> {
    const next = await vscode.window.showInputBox({
      prompt: "Filter QAs by name (or id) — empty clears",
      value: this.filter,
      placeHolder: "e.g. heating",
    });
    if (next === undefined) {
      return; // cancelled
    }
    this.filter = next;
    this.onChange.fire();
  }

  async getChildren(node?: TreeNode): Promise<TreeNode[]> {
    if (node) {
      return node.kind === "hub"
        ? this.visibleQas(node.doc.qas ?? []).map((qa) => ({ kind: "qa", qa }))
        : [];
    }
    if (!this.doc) {
      await this.fetch();
    }
    return this.doc ? [{ kind: "hub", doc: this.doc }] : [];
  }
}

/** The directory a QA downloads into: <workspace>/<sanitized-name>-<id> —
 * deterministic, so Run/Update/Pack find the project again. */
function downloadDir(qa: QaInfo): vscode.Uri | undefined {
  const root = vscode.workspace.workspaceFolders?.[0]?.uri;
  if (!root) {
    void vscode.window.showWarningMessage("flua: open a workspace folder first");
    return undefined;
  }
  const safe = qa.name.replace(/[^A-Za-z0-9_.-]+/g, "_");
  return vscode.Uri.joinPath(root, `${safe}-${qa.id}`);
}

function rememberDir(
  context: vscode.ExtensionContext,
  hubSerial: string,
  id: number,
  dir: string,
  modified?: number | null
): void {
  const dirs = context.workspaceState.get<Record<string, unknown>>("hub.dirs", {});
  dirs[`${hubSerial}:${id}`] = { dir, modified: modified ?? null };
  void context.workspaceState.update("hub.dirs", dirs);
}

/** The unpacked project for a QA, keyed hub-serial:id — QA ids collide
 * across hubs, and the staleness signal must never leak between them. */
function projectEntry(
  context: vscode.ExtensionContext,
  hubSerial: string,
  id: number
): { dir: string; modified: number | null } | undefined {
  const entry = context.workspaceState.get<Record<string, unknown>>("hub.dirs", {})[
    `${hubSerial}:${id}`
  ];
  if (typeof entry === "string") {
    return { dir: entry, modified: null }; // pre-badge entries: dir only
  }
  if (entry && typeof entry === "object" && "dir" in entry) {
    const e = entry as { dir: string; modified?: number | null };
    return { dir: e.dir, modified: e.modified ?? null };
  }
  return undefined;
}

function knownDir(
  context: vscode.ExtensionContext,
  hubSerial: string,
  id: number
): string | undefined {
  return projectEntry(context, hubSerial, id)?.dir;
}

/** The QA's main Lua file in a downloaded project: the first top-level .lua. */
async function findMainLua(dir: vscode.Uri): Promise<vscode.Uri | undefined> {
  const files = await vscode.workspace.findFiles(
    new vscode.RelativePattern(dir, "*.lua"),
    null,
    50
  );
  return files[0];
}

async function mainLuaFor(
  context: vscode.ExtensionContext,
  provider: HubProvider,
  qa: QaInfo
): Promise<vscode.Uri | undefined> {
  const known = knownDir(context, provider.hubSerial(), qa.id);
  if (known) {
    return findMainLua(vscode.Uri.file(known));
  }
  const picked = await vscode.window.showOpenDialog({
    canSelectFolders: true,
    canSelectFiles: false,
    canSelectMany: false,
    openLabel: "Select the QA's project folder",
    title: `flua: where is ${qa.name} (${qa.id}) unpacked?`,
    defaultUri: vscode.workspace.workspaceFolders?.[0]?.uri,
  });
  if (!picked?.[0]) {
    return undefined;
  }
  rememberDir(context, provider.hubSerial(), qa.id, picked[0].fsPath);
  return findMainLua(picked[0]);
}

// -- the editor loop: open in editor / save to HC3 ------------------------------

/** Where "Open in editor" puts a QA: <root>/<sanitized-name>-<id>. A
 * user-visible folder (NOT the globalStorage cache): it must survive for
 * edit->push loops, and it is the git-able local copy. Deterministic, so
 * a second open continues where the first left off. */
function qaWorkspaceRoot(): string {
  const configured = vscode.workspace
    .getConfiguration("flua")
    .get<string>("qaWorkspaceRoot", "");
  if (configured) {
    return configured.replace(/^~(?=$|[\/\\])/, os.homedir());
  }
  return path.join(os.homedir(), "flua-workspaces");
}

function editorWorkspaceDir(qa: QaInfo): vscode.Uri {
  const safe = qa.name.replace(/[^A-Za-z0-9_.-]+/g, "_");
  return vscode.Uri.file(path.join(qaWorkspaceRoot(), `${safe}-${qa.id}`));
}

interface QaProvenance {
  hubSerial: string;
  hubUrl: string;
  deviceId: number;
  name: string;
  downloadedAt: string;
  /** sha256 of the local main file (may include the injected
   * --%%deviceId directive). */
  mainHash: string | null;
  /** sha256 of the controller's main AT DOWNLOAD TIME (before any local
   * injection) — the conflict check compares against this. */
  controllerMainHash: string | null;
  pushedAt?: string;
}

function provenanceFile(dir: string): string {
  return path.join(dir, ".flua", "qa.json");
}

function readProvenance(dir: string): QaProvenance | undefined {
  try {
    const doc = JSON.parse(fs.readFileSync(provenanceFile(dir), "utf-8")) as QaProvenance;
    if (
      typeof doc.deviceId === "number" &&
      typeof doc.name === "string" &&
      typeof doc.hubSerial === "string"
    ) {
      return doc;
    }
  } catch {
    /* not a downloaded QA project */
  }
  return undefined;
}

function writeProvenance(dir: string, doc: QaProvenance): void {
  fs.mkdirSync(path.join(dir, ".flua"), { recursive: true });
  fs.writeFileSync(provenanceFile(dir), JSON.stringify(doc, null, 2) + "\n");
}

function sha256File(file: string): string {
  return sha256Text(fs.readFileSync(file, "utf-8"));
}

function sha256Text(text: string): string {
  return crypto.createHash("sha256").update(text).digest("hex");
}

/** The controller's file content: everything below the first EOH divider
 * (minus following blank lines) — exactly what qa_export uploads (the
 * envelope is local run-config and is stripped back off). Without an EOH
 * divider the whole file is the content. */
function controllerContent(file: string): string {
  const text = fs.readFileSync(file, "utf-8");
  const match = text.match(/^--\s+-+\s*EOH\s*-+\s*$/m);
  if (!match || match.index === undefined) {
    return text;
  }
  const rest = text.slice(match.index + match[0].length);
  return rest.replace(/^(?:[ \t]*\r?\n)+/, "");
}

/** The line index where the EOH divider starts (flua parses --%%
 * directives ONLY above it — below it they are inert for the tooling). */
function eohIndex(text: string): number {
  const match = text.match(/^--\s+-+\s*EOH\s*-+\s*$/m);
  return match?.index ?? text.length;
}

/** The downloaded main gets a --%%deviceId directive in its HEADER (above
 * the EOH divider — the only place flua parses directives), when the
 * header lacks one. A deviceId in the QA's own file header below EOH is
 * inert for flua and does not count; the directive is a Lua comment, so
 * the HC3 ignores it. */
function ensureDeviceIdDirective(main: vscode.Uri, id: number): void {
  const text = fs.readFileSync(main.fsPath, "utf-8");
  const header = text.slice(0, eohIndex(text));
  if (/^--%%\s*deviceId\s*:/m.test(header)) {
    return;
  }
  fs.writeFileSync(main.fsPath, `--%%deviceId:${id}\n${text}`, "utf-8");
}

/** Open in editor: cache-or-fetch the .fqa, unpack into the deterministic
 * workspace dir, scaffold the agent/editor surface (--tool setup), record
 * the provenance (hub, device id, downloaded main hash) and open the folder
 * in a new VS Code window. */
async function actionOpenInEditor(
  context: vscode.ExtensionContext,
  provider: HubProvider,
  qa: QaInfo
): Promise<void> {
  const target = editorWorkspaceDir(qa);
  const fqa = await new QaCache(context).ensure(provider.hubSerial(), qa);
  if (!fqa) {
    return;
  }
  const flua = fluaExecutable();
  const unpack = await execFlua(flua, ["--tool", "unpack", fqa.fsPath, "-d", target.fsPath]);
  if (unpack.code !== 0) {
    void vscode.window.showWarningMessage(
      `flua: cannot unpack ${qa.name} — ${unpack.stderr.trim() || unpack.stdout.trim()}`
    );
    return;
  }
  // scaffold .vscode/.luarc.json/AGENTS.md/skills — the agent surface ships
  // inside the flua package (per-file update policies; never clobbers user edits)
  const setup = await execFlua(flua, ["--tool", "setup", target.fsPath]);
  if (setup.code !== 0) {
    void vscode.window.showWarningMessage(
      `flua: unpacked ${qa.name}, but the workspace scaffold failed — ${setup.stderr.trim()}`
    );
  }
  const main = await findMainLua(target);
  if (main) {
    const controllerHash = sha256Text(controllerContent(main.fsPath));
    ensureDeviceIdDirective(main, qa.id);
    writeProvenance(target.fsPath, {
      hubSerial: provider.hubSerial(),
      hubUrl: provider.hubUrl(),
      deviceId: qa.id,
      name: qa.name,
      downloadedAt: new Date().toISOString(),
      mainHash: sha256File(main.fsPath),
      controllerMainHash: controllerHash,
    });
  } else {
    writeProvenance(target.fsPath, {
      hubSerial: provider.hubSerial(),
      hubUrl: provider.hubUrl(),
      deviceId: qa.id,
      name: qa.name,
      downloadedAt: new Date().toISOString(),
      mainHash: null,
      controllerMainHash: null,
    });
  }
  rememberDir(context, provider.hubSerial(), qa.id, target.fsPath, qa.modified);
  await vscode.commands.executeCommand("vscode.openFolder", target, {
    forceNewWindow: true,
  });
}

/** Save to HC3 (workspace-scoped): the open folder must be a downloaded
 * QA (.flua/qa.json provenance). Conflict check: when the controller's main
 * hash differs from the downloaded one, someone edited the controller — ask
 * before overwriting (skip via flua.confirmControllerEdits). A successful
 * push refreshes the stored hash, so the NEXT push warns only about edits
 * the user did not make. */
async function actionPushToHc3(): Promise<void> {
  const root = vscode.workspace.workspaceFolders?.[0];
  if (!root) {
    void vscode.window.showWarningMessage("flua: open the downloaded QA folder first");
    return;
  }
  const prov = readProvenance(root.uri.fsPath);
  if (!prov) {
    void vscode.window.showWarningMessage(
      "flua: this folder was not opened from the hub explorer (no .flua/qa.json) — " +
        "use the QA's 'Open in editor' action, or 'Update QA on HC3' from the hub tree"
    );
    return;
  }
  const main = await findMainLua(root.uri);
  if (!main) {
    void vscode.window.showWarningMessage(`flua: no Lua files found for ${prov.name}`);
    return;
  }
  const flua = fluaExecutable();
  const confirm = vscode.workspace
    .getConfiguration("flua")
    .get<boolean>("confirmControllerEdits", true);
  if (confirm && prov.controllerMainHash) {
    const status = await execFlua(flua, ["--tool", "qaStatus", String(prov.deviceId)]);
    if (status.code === 0) {
      try {
        const doc = JSON.parse(status.stdout) as { mainHash?: string; ok?: boolean };
        if (doc.ok && doc.mainHash && doc.mainHash !== prov.controllerMainHash) {
          const pick = await vscode.window.showWarningMessage(
            `The controller copy of ${prov.name} (${prov.deviceId}) changed since download — ` +
              "overwrite it with the local version?",
            { modal: true },
            "Overwrite",
            "Cancel"
          );
          if (pick !== "Overwrite") {
            return;
          }
        }
      } catch {
        /* unparseable qaStatus output: proceed, updateQA reports the truth */
      }
    }
  }
  const res = await execFlua(
    flua,
    ["--tool", "updateQA", String(prov.deviceId), main.fsPath],
    root.uri.fsPath
  );
  if (res.code !== 0) {
    const tail = (res.stderr.trim() || res.stdout.trim()).split("\n").slice(-3).join(" ");
    void vscode.window.showWarningMessage(`flua: update failed — ${tail}`);
    return;
  }
  // the controller now matches the uploaded content (the file below EOH):
  // refresh the stored hashes so the next push warns only about edits the
  // user did not make
  const localHash = sha256File(main.fsPath);
  writeProvenance(root.uri.fsPath, {
    ...prov,
    mainHash: localHash,
    controllerMainHash: sha256Text(controllerContent(main.fsPath)),
    pushedAt: new Date().toISOString(),
  });
  void vscode.window.showInformationMessage(
    `flua: ${prov.name} (${prov.deviceId}) updated on the HC3`
  );
}

function viewerPort(): number {
  return vscode.workspace.getConfiguration("flua").get<number>("viewerPort", 8090);
}

async function actionRunUi(
  context: vscode.ExtensionContext,
  provider: HubProvider,
  qa: QaInfo
): Promise<void> {
  const main = await mainLuaFor(context, provider, qa);
  if (!main) {
    void vscode.window.showWarningMessage(
      `flua: no Lua files found for ${qa.name} — download it first`
    );
    return;
  }
  runInTerminal(fluaExecutable(), ["--ui", String(viewerPort()), main.fsPath],
    path.dirname(main.fsPath), { reuse: false });
}

async function actionUpdate(
  context: vscode.ExtensionContext,
  provider: HubProvider,
  qa: QaInfo
): Promise<void> {
  if (!provider.hubReachable()) {
    void vscode.window.showWarningMessage(
      "flua: the HC3 hub is not reachable — check the connection, then refresh the hub view"
    );
    return;
  }
  const main = await mainLuaFor(context, provider, qa);
  if (!main) {
    return;
  }
  runFluaTool(["--tool", "updateQA", String(qa.id), main.fsPath]);
}

async function actionPack(
  context: vscode.ExtensionContext,
  provider: HubProvider,
  qa: QaInfo
): Promise<void> {
  const main = await mainLuaFor(context, provider, qa);
  if (!main) {
    return;
  }
  runFluaTool(["--tool", "pack", main.fsPath]);
}

/** Download for editing: cache-or-fetch the .fqa (one export call at
 * most), then unpack the cached package into the workspace project dir. */
async function downloadForEdit(
  context: vscode.ExtensionContext,
  provider: HubProvider,
  qa: QaInfo
): Promise<void> {
  // cache-or-fetch, like view: the unpack works offline when the cache is
  // fresh; a stale cache warns with the connection error from ensure
  const target = downloadDir(qa);
  if (!target) {
    return;
  }
  rememberDir(context, provider.hubSerial(), qa.id, target.fsPath, qa.modified);
  const fqa = await new QaCache(context).ensure(provider.hubSerial(), qa);
  if (!fqa) {
    return;
  }
  runFluaTool(["--tool", "unpack", fqa.fsPath, "-d", target.fsPath]);
}

/** View: open the (cached) .fqa in the flua package editor, no unpacking. */
async function viewFqa(
  context: vscode.ExtensionContext,
  provider: HubProvider,
  qa: QaInfo
): Promise<void> {
  // cache-or-fetch: a fresh cache opens offline; a stale one warns with
  // the connection error from QaCache.ensure — no reachability pre-check
  // here, the cached view must not require the hub
  const fqa = await new QaCache(context).ensure(provider.hubSerial(), qa);
  if (!fqa) {
    return;
  }
  await vscode.commands.executeCommand("vscode.openWith", fqa, "flua.fqaViewer");
}

/** Switch the active hub: the extension reads the password-free profile
 * list (`--tool hub list --json`), and the switch itself is one awaited
 * CLI call — the extension never sees a password. */
async function switchHub(
  context: vscode.ExtensionContext,
  provider: HubProvider
): Promise<void> {
  const result = await execFlua(fluaExecutable(), ["--tool", "hub", "list", "--json"]);
  let profiles: Record<string, { url: string; serial?: string; active?: boolean }> = {};
  try {
    profiles = JSON.parse(result.stdout);
  } catch {
    profiles = {};
  }
  const names = Object.keys(profiles);
  if (!names.length) {
    void vscode.window.showInformationMessage(
      "flua: no hub profiles — add one with `flua --tool hub add <name> <url> <user>`"
    );
    return;
  }
  const picked = await vscode.window.showQuickPick(
    names.sort().map((name) => ({
      label: profiles[name].active ? `$(check) ${name}` : name,
      description: `${profiles[name].url}` +
        (profiles[name].serial ? ` · ${profiles[name].serial}` : ""),
      name,
    })),
    { placeHolder: "Switch the hub (writes the .env chain)" }
  );
  if (!picked) {
    return;
  }
  const switched = await execFlua(fluaExecutable(), ["--tool", "hub", "switch", picked.name]);
  if (switched.code !== 0) {
    void vscode.window.showWarningMessage(
      `flua: cannot switch to ${picked.name} — ${switched.stderr.trim() || switched.stdout.trim()}`
    );
    return;
  }
  provider.refresh();
}

/** What VS Code hands a view/item/context command is the provider's TREE
 * NODE ({kind: "qa", qa}), not the declared command.arguments — unwrap it
 * and validate, so a bogus shape can never slip through. */
function asQaInfo(value: unknown): QaInfo | undefined {
  if (!value || typeof value !== "object") {
    return undefined;
  }
  const node = value as { kind?: string; qa?: QaInfo };
  if (node.kind === "qa" && node.qa && typeof node.qa.id === "number") {
    return node.qa;
  }
  const qa = value as Partial<QaInfo>;
  if (typeof qa.id === "number" && typeof qa.name === "string") {
    return qa as QaInfo;
  }
  return undefined;
}

async function withQa(
  provider: HubProvider,
  qa: unknown,
  fn: (qa: QaInfo) => Promise<void> | void
): Promise<void> {
  // the click command passes the declared QaInfo; context-menu commands
  // pass the tree node (unwrapped above) — the selection is the fallback
  const resolved = asQaInfo(qa) ?? provider.selectedQa;
  if (!resolved) {
    void vscode.window.showErrorMessage("flua: no QA selected");
    return;
  }
  try {
    await fn(resolved);
  } catch (err) {
    void vscode.window.showErrorMessage(
      `flua: ${err instanceof Error ? err.message : String(err)}`
    );
  }
}

function registerCommands(
  context: vscode.ExtensionContext,
  provider: HubProvider
): void {
  context.subscriptions.push(
    vscode.commands.registerCommand("flua.hub.refresh", () => provider.refresh()),

    vscode.commands.registerCommand("flua.hub.switch", () => void switchHub(context, provider)),

    vscode.commands.registerCommand("flua.hub.sort", () => provider.cycleSort()),

    vscode.commands.registerCommand("flua.hub.filter", () => void provider.setFilter()),

    vscode.commands.registerCommand("flua.hub.showActions", (qa?: QaInfo) =>
      void withQa(provider, qa, async (q) => {
        const dir = knownDir(context, provider.hubSerial(), q.id);
        const labels = [
          { label: "Open in editor (new window)", detail: dir ? `reopen ${dir}` : "download + unpack + scaffold, then open" },
          { label: "View (.fqa)", detail: "open in the flua package editor (cached)" },
          { label: "Download", detail: dir ? `into ${dir}` : "download + unpack into the open workspace" },
          { label: "Save to HC3 (push)", detail: "upload the local copy back to the controller" },
          { label: "Update (upload local changes)" },
          { label: "Run (UI)" },
          { label: "Pack into .fqa" },
          { label: "Copy id" },
        ];
        const picked = await vscode.window.showQuickPick(labels, {
          placeHolder: `${q.name} (${q.id})`,
        });
        if (!picked) {
          return;
        }
        if (picked.label === "View (.fqa)") {
          await viewFqa(context, provider, q);
        } else if (picked.label.startsWith("Open in editor")) {
          await actionOpenInEditor(context, provider, q);
        } else if (picked.label === "Download") {
          await downloadForEdit(context, provider, q);
        } else if (picked.label.startsWith("Save to HC3")) {
          await actionPushToHc3();
        } else if (picked.label.startsWith("Update")) {
          await actionUpdate(context, provider, q);
        } else if (picked.label === "Run (UI)") {
          await actionRunUi(context, provider, q);
        } else if (picked.label === "Pack into .fqa") {
          await actionPack(context, provider, q);
        } else if (picked.label === "Copy id") {
          await vscode.env.clipboard.writeText(String(q.id));
          void vscode.window.showInformationMessage(`flua: copied QA id ${q.id}`);
        }
      })
    ),

    vscode.commands.registerCommand("flua.hub.download", (qa?: QaInfo) =>
      void withQa(provider, qa, (q) => downloadForEdit(context, provider, q))
    ),

    vscode.commands.registerCommand("flua.hub.openInEditor", (qa?: QaInfo) =>
      void withQa(provider, qa, (q) => actionOpenInEditor(context, provider, q))
    ),

    vscode.commands.registerCommand("flua.hub.push", () => void actionPushToHc3()),

    vscode.commands.registerCommand("flua.hub.view", (qa?: QaInfo) =>
      void withQa(provider, qa, (q) => viewFqa(context, provider, q))
    ),

    vscode.commands.registerCommand("flua.hub.update", (qa?: QaInfo) =>
      void withQa(provider, qa, (q) => actionUpdate(context, provider, q))
    ),

    vscode.commands.registerCommand("flua.hub.runUi", (qa?: QaInfo) =>
      void withQa(provider, qa, (q) => actionRunUi(context, provider, q))
    ),

    vscode.commands.registerCommand("flua.hub.pack", (qa?: QaInfo) =>
      void withQa(provider, qa, (q) => actionPack(context, provider, q))
    ),

    vscode.commands.registerCommand("flua.hub.copyId", (qa?: QaInfo) =>
      void withQa(provider, qa, async (q) => {
        await vscode.env.clipboard.writeText(String(q.id));
        void vscode.window.showInformationMessage(`flua: copied QA id ${q.id}`);
      })
    )
  );
}

export function registerHub(context: vscode.ExtensionContext): void {
  const provider = new HubProvider(context);
  const treeView = vscode.window.createTreeView("flua.hub", {
    treeDataProvider: provider,
  });
  context.subscriptions.push(treeView);
  // right-click selects the item, so the selection tracks the QA the
  // context-menu command should act on
  treeView.onDidChangeSelection((event) => {
    const first = event.selection[0];
    provider.selectedQa = first?.kind === "qa" ? first.qa : undefined;
  });
  registerCommands(context, provider);
  void provider.fetch();
  void new QaCache(context).prune(); // old cache entries: fire-and-forget
}
