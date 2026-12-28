// VS Code の代わりに extension.js を動かす。標準入力の設定を受け取り、画面へ送られたメッセージなどをJSON行で出力する
const Module = require('module'), path = require('path'), fs = require('fs');
const opt = JSON.parse(fs.readFileSync(0, 'utf8'));
const out = (kind, value) => process.stdout.write(JSON.stringify({ kind, value }) + '\n');
const d = { dispose() {} }, load = Module._load, cp = require('child_process');
const uri = (s) => ({ fsPath: s, scheme: 'file', toString: () => s });
const handlers = {}, inputs = [...(opt.inputs || [])];
const vs = {
  EventEmitter: class { event() {} }, Uri: { file: uri, parse: uri }, ConfigurationTarget: {},
  commands: { registerCommand: (n, f) => { handlers[n] = f; return d; }, executeCommand: async (n) => out('command', n) },
  workspace: { workspaceFolders: [{ uri: uri(opt.root) }], textDocuments: [], getConfiguration: () => ({ get: (k) => ({ ...opt.config, ...opt.folderConfig })[k],
    inspect: (k) => ({ globalValue: (opt.config || {})[k], workspaceValue: (opt.folderConfig || {})[k] }) }),
    registerTextDocumentContentProvider: () => d, onDidChangeConfiguration: () => d },
  window: { showInputBox: async () => inputs.shift(), showSaveDialog: async () => uri(path.join(opt.root, 'out.csv')),
    showInformationMessage: (t) => out('info', t), showErrorMessage: (t) => out('error', t), activeTextEditor: opt.active && { document: { uri: uri(path.join(opt.root, opt.active)) }, selection: { isEmpty: true } }, createOutputChannel: () => ({ appendLine() {}, append() {} }), registerWebviewViewProvider: (_, p) => { global.provider = p; return d; } },
};
Module._load = function (n, ...a) {
  if (n === 'vscode') return vs;
  if (n === 'child_process') return { ...cp, spawn: (c, a2, o) => { out('spawn', [c, ...a2]); return opt.dry ? Object.assign(new (require('events'))(), {
    stdout: Object.assign(new (require('events'))(), { setEncoding() {} }), stderr: Object.assign(new (require('events'))(), { setEncoding() {} }),
    stdin: { writable: true, write: (s) => out('stdin', JSON.parse(s)) }, kill() {} }) : cp.spawn(c, a2, o); } };
  return load.call(this, n, ...a);
};
const EXT = path.resolve(__dirname, '..', '..');
const ext = require(path.join(EXT, 'extension.js'));
ext.activate({ subscriptions: [], extensionPath: EXT, globalStorageUri: uri(path.join(opt.root, 'storage')) });
const p = global.provider;
const finish = () => { ext.deactivate(); };
p.resolveWebviewView({ show() {}, onDidDispose() {}, webview: {
  onDidReceiveMessage() {},
  postMessage(m) {
    out('post', m);
    const reply = (opt.replies || {})[m.type];
    if (reply) setImmediate(() => p.onWebview({ ...reply, id: m.id }));
    if (m.type === 'result' || m.type === 'error') setImmediate(finish);
  } } });
if (opt.html) out('html', p.html());
for (const c of opt.commands || []) handlers[c]();
for (const m of opt.python || []) p.onPython(m);
for (const m of opt.webview || []) p.onWebview(m);
