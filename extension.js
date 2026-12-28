// extension.js — Sekisho Agent v0.3（ビルド不要のプレーンJavaScript）
// 役割: チャットUI / 開発進捗の表示 / 差分表示 / 承認操作。
// Copilot操作・計画・実装・検証・進捗保存は python/server.py が担当する。
const vscode = require('vscode');
const cp = require('child_process');
const fs = require('fs');
const path = require('path');
const crypto = require('crypto');

let provider;
const PLAN_DIR = path.join('.sekisho', 'project');

/** 提案内容（承認前）を仮想ドキュメントとして差分表示するためのプロバイダー */
class ProposedContent {
  constructor() { this.map = new Map(); this._em = new vscode.EventEmitter(); this.onDidChange = this._em.event; }
  provideTextDocumentContent(uri) { return this.map.get(uri.toString()) || ''; }
}
const proposed = new ProposedContent();

const checkDate = (v) => (!v || /^\d{4}-\d{2}-\d{2}$/.test(v) ? undefined : 'YYYY-MM-DD の形で入力してください');

class AgentViewProvider {
  constructor(context, output) {
    this.context = context;
    this.output = output;
    this.view = undefined;
    this.proc = undefined;
    this.buf = '';
    this.busy = false;
    this.pending = new Map(); // approval id -> {leftUri, rightUri, title}
    this.backlog = [];        // ビューが閉じている間のメッセージ
    this.lastProgress = undefined;
  }

  resolveWebviewView(view) {
    this.view = view;
    view.webview.options = { enableScripts: true };
    view.webview.html = this.html();
    view.webview.onDidReceiveMessage((m) => this.onWebview(m));
    view.onDidDispose(() => { this.view = undefined; });
  }

  post(m) {
    if (m.type === 'progress') this.lastProgress = m;
    if (this.view) this.view.webview.postMessage(m);
    else this.backlog.push(m);
  }

  // ---------- Python プロセス ----------
  workspaceRoot() {
    const f = vscode.workspace.workspaceFolders;
    return f && f.length ? f[0].uri.fsPath : undefined;
  }

  python() {
    return vscode.workspace.getConfiguration('sekishoAgent').get('pythonPath') || (process.platform === 'win32' ? 'py' : 'python3');
  }

  /** 送信の記録（WR-18）の検証とCSV出力。AIには接続しない */
  async sendLog(action) {
    const root = this.workspaceRoot();
    if (!root) { vscode.window.showErrorMessage('フォルダを開いてから使ってください'); return; }
    const args = [path.join(this.context.extensionPath, 'python', 'send_log.py'), action, '--root', root];
    if (action === 'export') {
      const since = await vscode.window.showInputBox({ prompt: '開始日（YYYY-MM-DD）。空欄ならすべて', validateInput: checkDate });
      if (since === undefined) return;
      const until = await vscode.window.showInputBox({ prompt: '終了日（YYYY-MM-DD）。空欄ならすべて', validateInput: checkDate });
      if (until === undefined) return;
      const file = await vscode.window.showInputBox({ prompt: 'ファイル名の一部。空欄ならすべて' });
      if (file === undefined) return;
      const out = await vscode.window.showSaveDialog({ defaultUri: vscode.Uri.file(path.join(root, 'sends.csv')), filters: { CSV: ['csv'] } });
      if (!out) return;
      args.push(`--out=${out.fsPath}`, `--since=${since}`, `--until=${until}`, `--file=${file}`);
    }
    cp.execFile(this.python(), args, { cwd: root, env: { ...process.env, PYTHONUTF8: '1' } }, (err, stdout, stderr) => {
      const text = (stdout || '').trim();
      if (err) {
        this.output.appendLine(text + stderr);
        vscode.window.showErrorMessage(text || `送信の記録を処理できませんでした: ${err.message}`);
      } else vscode.window.showInformationMessage(text);
    });
  }

  ensureServer() {
    if (this.proc) return true;
    const root = this.workspaceRoot();
    if (!root) { this.post({ type: 'error', text: 'フォルダを開いてから使ってください（ファイル → フォルダーを開く）' }); return false; }
    const cfg = vscode.workspace.getConfiguration('sekishoAgent');
    const py = this.python();
    const args = ['-u', path.join(this.context.extensionPath, 'python', 'server.py'),
      '--root', root,
      '--max-steps', String(cfg.get('maxSteps') || 10000), '--task-steps', String(cfg.get('taskSteps') || 50),
      '--max-attempts', String(cfg.get('maxAttempts') || 3),
      '--approval-mode', cfg.get('approvalMode') || 'plan',
      '--debug-dir', path.join(this.context.globalStorageUri.fsPath, 'copilot_debug')];
    args.push('--mode', cfg.get('mode') || 'copilot');
    if (cfg.get('maxChars') > 0) args.push('--max-chars', String(cfg.get('maxChars')));
    if (cfg.get('claudeNativeRead') === false) args.push('--no-claude-native-read');
    for (const p of cfg.get('allowedPaths') || []) args.push(`--allow-path=${p}`);
    // 保護を強める設定は、ユーザー設定と作業フォルダの設定を合わせて使う。作業フォルダ側で弱められない（WR-19-04）
    const merged = (key) => { const i = cfg.inspect(key) || {}; return [i.globalValue, i.workspaceValue, i.workspaceFolderValue].filter((v) => v !== undefined); };
    const patterns = (key) => [...new Set(merged(key).flat())].filter((v) => typeof v === 'string' && v.trim());
    for (const p of patterns('readDenyPatterns')) args.push(`--read-deny=${p}`);
    for (const p of patterns('confirmPaths')) args.push(`--confirm-path=${p}`);
    for (const p of patterns('confidentialWords')) args.push(`--confidential-word=${p}`);
    if (merged('reviewEverySend').includes(true)) args.push('--review-every-send');
    if (cfg.get('claudePath')) args.push('--claude-path', cfg.get('claudePath'));
    if (cfg.get('claudeModel')) args.push('--claude-model', cfg.get('claudeModel'));
    if (cfg.get('requirementPattern')) args.push('--req-pattern', cfg.get('requirementPattern'));
    this.output.appendLine(`> ${py} ${args.join(' ')}`);
    let proc;
    try {
      const storage = this.context.globalStorageUri.fsPath; // 拡張の更新で消えないよう、ログは保存領域に置く
      fs.mkdirSync(storage, { recursive: true });
      proc = cp.spawn(py, args, { cwd: root, env: { COPILOT_CLIENT_LOG: path.join(storage, 'copilot_debug.log'), ...process.env, PYTHONIOENCODING: 'utf-8', PYTHONUTF8: '1' } });
    } catch (e) { this.post({ type: 'error', text: `Pythonを起動できません: ${e.message}` }); return false; }
    this.proc = proc;
    this.buf = '';
    proc.stdout.setEncoding('utf8');
    proc.stdout.on('data', (d) => this.onStdout(d));
    proc.stderr.setEncoding('utf8');
    proc.stderr.on('data', (d) => this.output.append(d));
    proc.on('error', (e) => { this.post({ type: 'error', text: `Pythonを起動できません（${py}）: ${e.message}` }); this.cleanup(proc); });
    proc.on('exit', (code) => {
      this.output.appendLine(`[python exit ${code}]`);
      if (this.proc === proc) this.post({ type: 'error', text: `Pythonプロセスが終了しました (code ${code})。ログ: 出力パネル「Sekisho Agent」` });
      this.cleanup(proc);
    });
    return true;
  }

  cleanup(proc) {
    if (this.proc === proc) this.proc = undefined;
    this.busy = false;
    this.closePending();
    this.post({ type: 'busy', value: false });
  }

  sendPy(obj) {
    if (this.proc && this.proc.stdin.writable) this.proc.stdin.write(JSON.stringify(obj) + '\n');
  }

  stop() {
    if (!this.proc) return;
    const p = this.proc;
    this.proc = undefined;
    try { p.stdin.write(JSON.stringify({ type: 'shutdown' }) + '\n'); } catch (_) {}
    setTimeout(() => { try { p.kill(); } catch (_) {} }, 3000);
    this.cleanup(p);
  }

  /** 使用するAI（copilot / claude）を選ぶ。反映は onConfigChanged が行う */
  async switchMode() {
    const cfg = vscode.workspace.getConfiguration('sekishoAgent');
    const current = cfg.get('mode') || 'copilot';
    const items = [
      { label: 'M365 Copilot Chat', mode: 'copilot' },
      { label: 'Claude Code CLI', mode: 'claude' },
    ].map((x) => ({ ...x, description: x.mode === current ? '使用中' : '' }));
    const picked = await vscode.window.showQuickPick(items, { placeHolder: '使用するAIを選んでください' });
    if (!picked || picked.mode === current) return;
    const i = cfg.inspect('mode') || {};
    const T = vscode.ConfigurationTarget;
    const target = i.workspaceFolderValue !== undefined ? T.WorkspaceFolder : i.workspaceValue !== undefined ? T.Workspace : T.Global;
    await cfg.update('mode', picked.mode, target);
  }

  onConfigChanged(e) {
    if (!['mode', 'claudePath', 'claudeModel', 'claudeNativeRead', 'readDenyPatterns', 'allowedPaths', 'approvalMode', 'maxChars', 'confirmPaths', 'confidentialWords', 'reviewEverySend'].some((k) => e.affectsConfiguration(`sekishoAgent.${k}`))) return;
    const name = vscode.workspace.getConfiguration('sekishoAgent').get('mode') === 'claude' ? 'Claude Code CLI' : 'M365 Copilot Chat';
    if (this.busy) {
      this.post({ type: 'status', text: `設定（${name}）は実行中の処理には反映されません。終了後に「Pythonプロセスを再起動する」を実行してください` });
      return;
    }
    this.stop();
    this.post({ type: 'status', text: `使用するAI: ${name}。次の指示から新しいチャットで使います` });
  }

  onStdout(chunk) {
    this.buf += chunk;
    let i;
    while ((i = this.buf.indexOf('\n')) >= 0) {
      const line = this.buf.slice(0, i).trim();
      this.buf = this.buf.slice(i + 1);
      if (!line) continue;
      let m;
      try { m = JSON.parse(line); } catch (_) { this.output.appendLine(line); continue; }
      this.onPython(m);
    }
  }

  // ---------- Python → UI ----------
  onPython(m) {
    switch (m.type) {
      case 'approval': return this.onApproval(m);
      case 'ask': if (this.view) this.view.show(true); this.pending.set(m.id, {}); return this.post(m);
      case 'busy': this.busy = m.value; if (!m.value) this.closePending(); return this.post(m);
      default: return this.post(m);
    }
  }

  /** 中断などで応答が不要になったカードを閉じる */
  closePending() {
    for (const id of this.pending.keys()) this.post({ type: 'approvalDone', id, closed: true });
    this.pending.clear();
  }

  async onApproval(m) {
    if (this.view) this.view.show(true);
    const root = this.workspaceRoot();
    if (m.kind === 'edit') {
      const abs = path.isAbsolute(m.path) ? m.path : path.join(root, m.path);
      const dirty = vscode.workspace.textDocuments.find((d) => d.isDirty && path.normalize(d.uri.fsPath).toLowerCase() === path.normalize(abs).toLowerCase());
      if (dirty) {
        this.post({ type: 'status', text: `${m.path} に未保存の変更があるため、自動で却下しました` });
        return this.sendPy({ type: 'approval_result', id: m.id, approved: false, reason: 'エディタに未保存の変更があります。保存してから依頼し直してください' });
      }
      const key = crypto.randomBytes(4).toString('hex');
      const rightUri = vscode.Uri.parse(`sekisho:/${key}/proposed/${m.path}`);
      proposed.map.set(rightUri.toString(), m.new);
      const leftUri = m.exists ? vscode.Uri.file(abs) : vscode.Uri.parse(`sekisho:/${key}/empty/${m.path}`);
      if (!m.exists) proposed.map.set(leftUri.toString(), '');
      this.pending.set(m.id, { leftUri, rightUri, title: `提案: ${m.path}（承認前）` });
      await this.openDiff(m.id);
    } else if (m.kind === 'plan') {
      this.pending.set(m.id, {});
      await this.openWorkspaceFile(m.path, true);
    } else {
      this.pending.set(m.id, { kind: m.kind });
    }
    this.post(m);
  }

  async openDiff(id) {
    const p = this.pending.get(id);
    if (!p || !p.leftUri) return;
    await vscode.commands.executeCommand('vscode.diff', p.leftUri, p.rightUri, p.title, { preview: true, preserveFocus: true });
  }

  async openWorkspaceFile(rel, preview) {
    const root = this.workspaceRoot();
    if (!root) return;
    const abs = path.isAbsolute(rel) ? rel : path.join(root, rel);
    if (!fs.existsSync(abs)) { this.post({ type: 'status', text: `ファイルがありません: ${rel}` }); return; }
    const uri = vscode.Uri.file(abs);
    try {
      if (preview && abs.endsWith('.md')) await vscode.commands.executeCommand('markdown.showPreview', uri);
      else await vscode.window.showTextDocument(uri, { preview: true, preserveFocus: true });
    } catch (_) {
      await vscode.window.showTextDocument(uri, { preview: true, preserveFocus: true });
    }
  }

  // ---------- UI → Python ----------
  onWebview(m) {
    switch (m.type) {
      case 'ready':
        for (const b of this.backlog.splice(0)) this.view.webview.postMessage(b);
        if (this.lastProgress) this.view.webview.postMessage(this.lastProgress);
        this.view.webview.postMessage({ type: 'busy', value: this.busy });
        return;
      case 'send': return this.sendTask(m.text);
      case 'stop': return this.sendPy({ type: 'cancel' });
      case 'newChat': if (this.ensureServer()) this.sendPy({ type: 'new_chat' }); return;
      case 'openDiff': return this.openDiff(m.id);
      case 'openFile': return this.openWorkspaceFile(m.path, true);
      case 'startProject': return this.startProject();
      case 'resumeProject': return this.projectCommand({ type: 'project_resume' }, '開発を再開');
      case 'retryProject': return this.projectCommand({ type: 'project_retry', task_id: null }, '失敗・停止したタスクを再実行');
      case 'showPlan': return this.openWorkspaceFile(path.join(PLAN_DIR, 'plan.md'), true);
      case 'showReport': return this.openWorkspaceFile(path.join(PLAN_DIR, 'report.md'), true);
      case 'approve': {
        if (!this.pending.has(m.id)) return;
        const kind = this.pending.get(m.id).kind;
        this.pending.delete(m.id);
        if (kind === 'send') {
          this.sendPy({ type: 'approval_result', id: m.id, approved: !!m.ok, choices: m.choices || [] });
          this.post({ type: 'approvalDone', id: m.id, ok: !!m.ok, send: true });
          return;
        }
        this.sendPy({ type: 'approval_result', id: m.id, approved: !!m.ok, reason: m.reason || '', remember: !!m.remember });
        this.post({ type: 'approvalDone', id: m.id, ok: !!m.ok, revise: !m.ok && !!m.revise, reason: m.reason || '' });
        return;
      }
      case 'answer': {
        if (!this.pending.has(m.id) || !m.answer) return;
        this.pending.delete(m.id);
        this.sendPy({ type: 'ask_result', id: m.id, answer: m.answer });
        this.post({ type: 'approvalDone', id: m.id, answer: m.answer });
        return;
      }
    }
  }

  projectCommand(msg, label) {
    if (this.busy) { this.post({ type: 'status', text: '実行中です。終わるか「中断」してから操作してください' }); return; }
    if (!this.ensureServer()) return;
    this.post({ type: 'user', text: label });
    this.busy = true;
    this.post({ type: 'busy', value: true });
    this.sendPy(msg);
  }

  async startProject(uri) {
    if (this.busy) { this.post({ type: 'status', text: '実行中です。終わるか「中断」してから操作してください' }); return; }
    const root = this.workspaceRoot();
    if (!root) { this.post({ type: 'error', text: 'フォルダを開いてから使ってください' }); return; }
    let target = uri;
    if (!target) {
      const ed = vscode.window.activeTextEditor;
      const picked = await vscode.window.showOpenDialog({
        canSelectMany: false, openLabel: 'この要求仕様書で開発する',
        defaultUri: ed && ed.document.uri.fsPath.endsWith('.md') ? ed.document.uri : vscode.Uri.file(root),
        filters: { 'Markdown': ['md'] },
      });
      if (!picked || !picked.length) return;
      target = picked[0];
    }
    const rel = path.relative(root, target.fsPath);
    if (rel.startsWith('..') || path.isAbsolute(rel)) {
      this.post({ type: 'error', text: '要求仕様書は、開いているフォルダの中に置いてください' });
      return;
    }
    const relPosix = rel.replace(/\\/g, '/');
    if (this.lastProgress && ['in_progress', 'paused', 'blocked'].includes(this.lastProgress.status)) {
      const a = await vscode.window.showWarningMessage(
        `進行中の開発計画（${this.lastProgress.project}）があります。新しく始めると、前の計画は退避されます。`,
        { modal: true }, '新しく始める');
      if (a !== '新しく始める') return;
    }
    this.projectCommand({ type: 'project_start', requirements: relPosix }, `要求仕様書から開発: ${relPosix}`);
  }

  activeContext() {
    if (!vscode.workspace.getConfiguration('sekishoAgent').get('includeActiveFile')) return '';
    const ed = vscode.window.activeTextEditor;
    const root = this.workspaceRoot();
    if (!ed || !root || ed.document.uri.scheme !== 'file') return '';
    const rel = path.relative(root, ed.document.uri.fsPath).replace(/\\/g, '/');
    if (rel.startsWith('..')) return '';
    const s = ed.selection;
    const sel = s.isEmpty ? '' : `（選択: ${s.start.line + 1}〜${s.end.line + 1}行目）`;
    return `\n[エディタで開いているファイル: ${rel}${sel}]`;
  }

  sendTask(text) {
    text = (text || '').trim();
    if (!text || this.busy) return;
    this.post({ type: 'user', text });
    if (!this.ensureServer()) return;
    this.busy = true;
    this.post({ type: 'busy', value: true });
    this.sendPy({ type: 'task', text, context: this.activeContext() });
  }

  html() {
    const nonce = crypto.randomBytes(16).toString('hex');
    const csp = `default-src 'none'; style-src 'unsafe-inline'; script-src 'nonce-${nonce}';`;
    return `<!DOCTYPE html><html lang="ja"><head><meta charset="UTF-8">
<meta http-equiv="Content-Security-Policy" content="${csp}">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<style>
 body{font-family:var(--vscode-font-family);font-size:var(--vscode-font-size);color:var(--vscode-foreground);padding:0;margin:0;display:flex;flex-direction:column;height:100vh}
 #proj{padding:6px 8px;border-bottom:1px solid var(--vscode-panel-border);display:none}
 #proj summary{cursor:pointer;font-weight:600}
 .bar{height:6px;background:var(--vscode-input-background);border-radius:3px;margin:4px 0;overflow:hidden}
 .bar>div{height:100%;background:var(--vscode-progressBar-background);width:0}
 #tasks{list-style:none;padding:0;margin:4px 0;max-height:180px;overflow-y:auto;font-size:.92em}
 #tasks li{display:flex;gap:6px;padding:1px 0}
 #tasks li .st{width:1.4em;text-align:center}
 #tasks li.cur{font-weight:600}
 #log{flex:1;overflow-y:auto;padding:8px}
 .m{margin:6px 0;padding:6px 8px;border-radius:6px;white-space:pre-wrap;word-break:break-word}
 .user{background:var(--vscode-input-background);border:1px solid var(--vscode-input-border,transparent)}
 .agent{background:var(--vscode-editorWidget-background);border-left:3px solid var(--vscode-focusBorder)}
 .note{border-left:3px solid var(--vscode-panel-border);padding:4px 8px}
 input[type=text]{flex:1;min-width:160px;background:var(--vscode-input-background);color:var(--vscode-input-foreground);border:1px solid var(--vscode-input-border,transparent);font-family:inherit;padding:4px}
 .status,.step{color:var(--vscode-descriptionForeground);font-size:.9em;padding:2px 8px}
 .ok{color:var(--vscode-testing-iconPassed,#3fb950)} .ng{color:var(--vscode-testing-iconFailed,#f85149)}
 .error{background:var(--vscode-inputValidation-errorBackground);border:1px solid var(--vscode-inputValidation-errorBorder)}
 .card .files,.card .status{white-space:pre-wrap}
 .finds{max-height:50vh;overflow:auto}
 .finds fieldset{margin:6px 0;border:1px solid var(--vscode-panel-border)}
 .card{border:1px solid var(--vscode-focusBorder);background:var(--vscode-editorWidget-background)}
 .card code,.card pre{display:block;margin:4px 0;padding:4px;background:var(--vscode-textCodeBlock-background);white-space:pre-wrap;font-family:var(--vscode-editor-font-family)}
 .row{display:flex;gap:6px;margin-top:6px;flex-wrap:wrap}
 button{background:var(--vscode-button-background);color:var(--vscode-button-foreground);border:0;padding:4px 10px;cursor:pointer;border-radius:2px}
 button.sec{background:var(--vscode-button-secondaryBackground);color:var(--vscode-button-secondaryForeground)}
 button:disabled{opacity:.5;cursor:default}
 button:focus-visible,textarea:focus-visible,input:focus-visible{outline:1px solid var(--vscode-focusBorder)}
 #bar{padding:8px;border-top:1px solid var(--vscode-panel-border)}
 textarea{width:100%;box-sizing:border-box;min-height:56px;resize:vertical;background:var(--vscode-input-background);color:var(--vscode-input-foreground);border:1px solid var(--vscode-input-border,transparent);font-family:inherit;padding:4px}
</style></head><body>
<details id="proj" open><summary id="ptitle">開発プロジェクト</summary>
 <div class="bar"><div id="pbar"></div></div><div id="pinfo" class="status" style="padding:0"></div>
 <ul id="tasks"></ul>
 <div class="row"><button class="sec" id="bPlan" type="button">計画</button><button class="sec" id="bReport" type="button">報告</button><button class="sec" id="bResume" type="button">再開</button><button class="sec" id="bRetry" type="button">失敗タスクを再実行</button></div>
</details>
<div id="log" aria-live="polite"><div class="status">承認型エージェント: 新規ファイルは自動で作成します。既存ファイルの変更、削除、gitのコミット、インストールは、承認するまで実行されません。「要求書から開発」で、要求仕様書(.md)から計画→実装→検証を進めます。</div></div>
<div id="bar"><textarea id="t" aria-label="指示" placeholder="例: calc.py のバグを直して（Ctrl+Enterで送信）"></textarea>
<div class="row"><button id="send" type="button">送信</button><button id="stop" class="sec" type="button" disabled>中断</button><button id="nc" class="sec" type="button">新しいチャット</button><button id="proj1" class="sec" type="button">要求書から開発</button></div></div>
<script nonce="${nonce}">
 const vs = acquireVsCodeApi();
 const $ = (id) => document.getElementById(id);
 const log = $('log'), t = $('t'), send = $('send'), stop = $('stop');
 const ICON = {pending:'・', ready:'○', in_progress:'▶', awaiting_approval:'✋', awaiting_answer:'❓', verifying:'🔍', completed:'✔', failed:'✖', blocked:'⛔'};
 const LABEL = {pending:'未着手', ready:'実行可能', in_progress:'実装中', awaiting_approval:'承認待ち', awaiting_answer:'回答待ち', verifying:'検証中', completed:'完了', failed:'失敗', blocked:'停止'};
 const PSTAT = {planned:'計画済み', in_progress:'実行中', paused:'一時停止', blocked:'停止中', completed:'完了', cancelled:'中止', verification_failed:'全体検証NG'};
 let statusEl = null, busy = false;
 function add(cls, text){ const d=document.createElement('div'); d.className='m '+cls; d.textContent=text; log.appendChild(d); log.scrollTop=log.scrollHeight; return d; }
 function doSend(){ const v=t.value.trim(); if(!v||busy) return; t.value=''; vs.postMessage({type:'send',text:v}); }
 send.addEventListener('click', doSend);
 t.addEventListener('keydown',e=>{ if(e.key==='Enter'&&(e.ctrlKey||e.metaKey)){ e.preventDefault(); doSend(); }});
 stop.addEventListener('click', ()=>vs.postMessage({type:'stop'}));
 $('nc').addEventListener('click', ()=>vs.postMessage({type:'newChat'}));
 $('proj1').addEventListener('click', ()=>vs.postMessage({type:'startProject'}));
 $('bPlan').addEventListener('click', ()=>vs.postMessage({type:'showPlan'}));
 $('bReport').addEventListener('click', ()=>vs.postMessage({type:'showReport'}));
 $('bResume').addEventListener('click', ()=>vs.postMessage({type:'resumeProject'}));
 $('bRetry').addEventListener('click', ()=>vs.postMessage({type:'retryProject'}));
 function setBusy(v){ busy=v; for (const id of ['send','proj1','bResume','bRetry']) $(id).disabled=v; stop.disabled=!v; if(!v) statusEl=null; }
 function btn(text, cls, fn){ const b=document.createElement('button'); b.type='button'; b.textContent=text; if(cls) b.className=cls; b.addEventListener('click', fn); return b; }
 function progress(p){
   $('proj').style.display='block';
   $('ptitle').textContent = (p.project||'開発プロジェクト') + '（' + (PSTAT[p.status]||p.status||'') + '）';
   $('pbar').style.width = (p.percent||0) + '%';
   const c = p.counts||{};
   $('pinfo').textContent = p.done + '/' + p.total + ' 完了（' + (p.percent||0) + '%）' + ((c.failed||0)+(c.blocked||0) ? ' / 失敗・停止 ' + ((c.failed||0)+(c.blocked||0)) + '件' : '');
   const ul = $('tasks'); ul.textContent='';
   for (const x of p.tasks||[]) {
     const li=document.createElement('li'); if(['in_progress','awaiting_approval','awaiting_answer','verifying'].includes(x.status)) li.className='cur';
     const s=document.createElement('span'); s.className='st'; s.textContent=ICON[x.status]||'?'; s.title=LABEL[x.status]||x.status;
     const n=document.createElement('span'); n.textContent = x.id + ' ' + x.title + '（' + (LABEL[x.status]||x.status) + (x.attempts>1 ? '・' + x.attempts + '回目' : '') + '）';
     li.appendChild(s); li.appendChild(n); ul.appendChild(li);
   }
   $('bRetry').style.display = (c.failed||0)+(c.blocked||0) ? '' : 'none';
 }
 function sendCard(m){
   const d=add('card',''); d.id='ap'+m.id;
   const say=(text,cls)=>{ const x=document.createElement('div'); if(cls) x.className=cls; x.textContent=text; d.appendChild(x); return x; };
   say('送信前の確認: まだ何も送っていません（'+m.chars+'文字）');
   if((m.files||[]).length) say('確認が必要なファイル:\\n'+m.files.map((f)=>f.path+(f.lines?'（'+f.lines+'行目）':'')).join('\\n'),'files');
   const picks=[]; const list=document.createElement('div'); list.className='finds'; d.appendChild(list);
   (m.findings||[]).forEach((f,i)=>{
     const row=document.createElement('fieldset'); const lg=document.createElement('legend'); lg.textContent=(i+1)+'. '+f.kind+(f.count>1?'（'+f.count+'か所）':''); row.appendChild(lg);
     const v=document.createElement('code'); v.textContent=f.shown; row.appendChild(v);
     if(f.shown!==f.value) row.appendChild(btn('表示','sec',(e)=>{ const open=v.textContent===f.shown; v.textContent=open?f.value:f.shown; e.target.textContent=open?'隠す':'表示'; }));
     const w=document.createElement('div'); w.className='status'; w.textContent='場所: '+f.places.join('、')+'\\n'+f.context; row.appendChild(w);
     const radios={};
     for (const [key,label] of [['mask','伏せて送る'],['keep','そのまま送る']]) {
       const lb=document.createElement('label'); const r=document.createElement('input'); r.type='radio'; r.name='s'+m.id+'_'+i; r.value=key; r.checked=key==='mask';
       radios[key]=r; lb.appendChild(r); lb.appendChild(document.createTextNode(' '+label+' ')); row.appendChild(lb);
     }
     picks.push(radios); list.appendChild(row);
   });
   const all=(key)=>()=>{ for (const p of picks) p[key].checked=true; };
   if(picks.length>1){ const b=document.createElement('div'); b.className='row'; b.appendChild(btn('すべて伏せる','sec',all('mask'))); b.appendChild(btn('すべてそのまま','sec',all('keep'))); d.appendChild(b); }
   const det=document.createElement('details'); const sm=document.createElement('summary'); sm.textContent='送る内容の全文（検出した部分は隠して表示）'; const pre=document.createElement('pre'); pre.textContent=m.preview; det.appendChild(sm); det.appendChild(pre); d.appendChild(det);
   const r=document.createElement('div'); r.className='row';
   r.appendChild(btn(picks.length?'選んだ内容で送る':'送る','',()=>vs.postMessage({type:'approve',id:m.id,ok:true,choices:picks.map((p)=>p.keep.checked?'keep':'mask')})));
   r.appendChild(btn('送らない','sec',()=>vs.postMessage({type:'approve',id:m.id,ok:false})));
   d.appendChild(r);
   say('自動の検査には見落としがあります。検出がない部分も、機密情報でないとは限りません','status');
 }
 function card(m){
   if(m.kind==='send') return sendCard(m);
   const d=add('card',''); d.id='ap'+m.id;
   const h=document.createElement('div');
   if (m.kind==='edit') h.textContent='変更の承認: '+m.path+(m.exists?'':'（新規）')+'  +'+m.added+' / -'+m.removed;
   else if (m.kind==='command') h.textContent='コマンド実行の承認';
   else h.textContent='開発計画の承認（承認すると、各タスクの実装と検証を順に進めます）';
   d.appendChild(h);
   if(m.kind==='command'){ const c=document.createElement('code'); c.textContent=m.command; d.appendChild(c); if(m.note){ const n=document.createElement('div'); n.className='ng'; n.textContent=m.note; d.appendChild(n); } }
   if(m.kind==='plan'){ const c=document.createElement('pre'); c.textContent=m.summary; d.appendChild(c); }
   const r=document.createElement('div'); r.className='row';
   r.appendChild(btn('承認','',()=>vs.postMessage({type:'approve',id:m.id,ok:true})));
   if(m.kind==='plan'){
     const ta=document.createElement('textarea'); ta.placeholder='修正してほしい点（例: T03を2つに分けて）'; ta.setAttribute('aria-label','計画の修正依頼');
     r.appendChild(btn('計画を開く','sec',()=>vs.postMessage({type:'openFile',path:m.path})));
     r.appendChild(btn('修正を依頼','sec',()=>{ const v=ta.value.trim(); if(!v){ ta.focus(); ta.placeholder='修正依頼の内容を入力してください'; return; } vs.postMessage({type:'approve',id:m.id,ok:false,reason:v,revise:true}); }));
     r.appendChild(btn('中止','sec',()=>vs.postMessage({type:'approve',id:m.id,ok:false})));
     d.appendChild(r); d.appendChild(ta); return;
   }
   const why=document.createElement('input'); why.type='text'; why.placeholder='却下する理由（任意。AIに伝えます）'; why.setAttribute('aria-label','却下する理由');
   const keep=document.createElement('input'); keep.type='checkbox';
   const lb=document.createElement('label'); lb.appendChild(keep); lb.appendChild(document.createTextNode(' この理由を今後も適用する'));
   r.appendChild(btn('却下','sec',()=>vs.postMessage({type:'approve',id:m.id,ok:false,reason:why.value.trim(),remember:keep.checked})));
   if(m.kind==='edit') r.appendChild(btn('差分を開く','sec',()=>vs.postMessage({type:'openDiff',id:m.id})));
   d.appendChild(r);
   const f=document.createElement('div'); f.className='row'; f.appendChild(why); f.appendChild(lb); d.appendChild(f);
 }
 function askCard(m){
   const d=add('card',''); d.id='ap'+m.id;
   const h=document.createElement('div'); h.textContent='質問: '+m.question; d.appendChild(h);
   const reply=(v)=>{ if(v) vs.postMessage({type:'answer',id:m.id,answer:v}); };
   const r=document.createElement('div'); r.className='row';
   for (const o of m.options||[]) r.appendChild(btn(o,'sec',()=>reply(o)));
   d.appendChild(r);
   const f=document.createElement('div'); f.className='row';
   const i=document.createElement('input'); i.type='text'; i.placeholder='その他の回答'; i.setAttribute('aria-label','質問への回答');
   i.addEventListener('keydown',e=>{ if(e.key==='Enter'&&!e.isComposing) reply(i.value.trim()); });
   f.appendChild(i); f.appendChild(btn('回答','',()=>{ const v=i.value.trim(); if(v) reply(v); else i.focus(); })); d.appendChild(f);
 }
 window.addEventListener('message',e=>{
   const m=e.data;
   switch(m.type){
     case 'user': add('user',m.text); break;
     case 'status': if(!statusEl){ statusEl=add('status',''); } statusEl.textContent=m.text; break;
     case 'note': statusEl=null; add('note','方針: '+m.text); break;
     case 'ask': statusEl=null; askCard(m); break;
     case 'auto_command': statusEl=null; add('status '+(m.code===0?'ok':'ng'),'実行（'+m.reason+'）: '+m.command+' → '+(m.code===null?'タイムアウト':'終了コード '+m.code)); break;
     case 'step': statusEl=null; add('step','▶ '+m.name+' '+Object.entries(m.params||{}).map(([k,v])=>k+'='+v).join(' ')); break;
     case 'task_start': statusEl=null; add('status','■ '+m.id+' '+m.title+' を開始（'+m.attempt+'回目）'); break;
     case 'verification': { statusEl=null; const d=add('status '+(m.passed?'ok':'ng'), (m.passed?'✔ ':'✖ ')+m.id+' 検証'+(m.passed?'合格（'+m.level+'）':'不合格')+(m.passed?'':'\\n'+(m.feedback||''))+((m.warnings||[]).length?'\\n注意: '+m.warnings.join(' / '):'')); break; }
     case 'progress': progress(m); break;
     case 'created': { statusEl=null; const d=add('status','新規作成（自動承認）: '+m.path+' '); d.appendChild(btn('開く','sec',()=>vs.postMessage({type:'openFile',path:m.path}))); break; }
     case 'tool_result': break;
     case 'result': statusEl=null; add('agent',m.text); break;
     case 'error': statusEl=null; add('error',m.text); break;
     case 'approval': statusEl=null; card(m); break;
     case 'approvalDone': { const d=document.getElementById('ap'+m.id); if(d){ for (const x of d.querySelectorAll('.row,textarea,.finds,details')) x.remove(); const s=document.createElement('div'); s.className='status'; s.textContent=m.closed?'終了しました':m.send?(m.ok?'選んだ内容で送信しました':'送信しませんでした'):m.answer?'回答: '+m.answer:m.ok?'承認しました':m.revise?'修正を依頼しました':'却下しました'+(m.reason?'（理由: '+m.reason+'）':''); d.appendChild(s);} break; }
     case 'busy': setBusy(!!m.value); break;
   }
 });
 vs.postMessage({type:'ready'});
</script></body></html>`;
  }
}

function activate(context) {
  const output = vscode.window.createOutputChannel('Sekisho Agent');
  provider = new AgentViewProvider(context, output);
  context.subscriptions.push(
    output,
    vscode.workspace.registerTextDocumentContentProvider('sekisho', proposed),
    vscode.window.registerWebviewViewProvider('sekishoAgent.chat', provider, { webviewOptions: { retainContextWhenHidden: true } }),
    vscode.commands.registerCommand(
      'sekishoAgent.openChat',
      async () => {
          await vscode.commands.executeCommand(
              'workbench.action.focusAuxiliaryBar'
          );

          await vscode.commands.executeCommand(
              'sekishoAgent.chat.focus'
          );
      }
    ),
    vscode.commands.registerCommand('sekishoAgent.newChat', () => provider.onWebview({ type: 'newChat' })),
    vscode.commands.registerCommand('sekishoAgent.startProject', async (uri) => {
      await vscode.commands.executeCommand('sekishoAgent.chat.focus');
      return provider.startProject(uri && uri.fsPath ? uri : undefined);
    }),
    vscode.commands.registerCommand('sekishoAgent.resumeProject', () => provider.onWebview({ type: 'resumeProject' })),
    vscode.commands.registerCommand('sekishoAgent.retryProject', () => provider.onWebview({ type: 'retryProject' })),
    vscode.commands.registerCommand('sekishoAgent.showPlan', () => provider.onWebview({ type: 'showPlan' })),
    vscode.commands.registerCommand('sekishoAgent.showReport', () => provider.onWebview({ type: 'showReport' })),
    vscode.commands.registerCommand('sekishoAgent.switchMode', () => provider.switchMode()),
    vscode.workspace.onDidChangeConfiguration((e) => provider.onConfigChanged(e)),
    vscode.commands.registerCommand('sekishoAgent.verifySendLog', () => provider.sendLog('verify')),
    vscode.commands.registerCommand('sekishoAgent.exportSendLog', () => provider.sendLog('export')),
    vscode.commands.registerCommand('sekishoAgent.restart', () => { provider.stop(); provider.post({ type: 'status', text: 'Pythonプロセスを停止しました。次の指示で再起動します' }); }),
    vscode.commands.registerCommand('sekishoAgent.askAboutSelection', async () => {
      const ed = vscode.window.activeTextEditor;
      if (!ed || ed.selection.isEmpty) return;
      const q = await vscode.window.showInputBox({ prompt: '選択範囲について、何をしてほしいですか？', placeHolder: '例: このロジックを説明して / バグを直して' });
      if (!q) return;
      await vscode.commands.executeCommand('sekishoAgent.chat.focus');
      const code = ed.document.getText(ed.selection);
      provider.sendTask(`${q}\n対象コード:\n${code.length > 1500 ? code.slice(0, 1500) + '\n...(省略)' : code}`);
    }),
    { dispose: () => provider.stop() },
  );
  // 既存の計画があれば、起動時に進捗を表示する（Pythonは起動しない。ファイルを読むだけ）
  try {
    const root = provider.workspaceRoot();
    const f = root && path.join(root, PLAN_DIR, 'development_plan.json');
    if (f && fs.existsSync(f)) {
      const plan = JSON.parse(fs.readFileSync(f, 'utf8'));
      const tasks = (plan.tasks || []).map((x) => ({ id: x.id, title: x.title, status: x.status, attempts: x.attempts || 0 }));
      const counts = {}; for (const x of tasks) counts[x.status] = (counts[x.status] || 0) + 1;
      const done = counts.completed || 0;
      provider.post({ type: 'progress', project: plan.project, status: plan.status, total: tasks.length, done,
        percent: tasks.length ? Math.round(100 * done / tasks.length) : 0, counts, tasks });
    }
  } catch (e) { output.appendLine(`[計画の読み込みに失敗] ${e.message}`); }
}

function deactivate() { if (provider) provider.stop(); }

module.exports = { activate, deactivate };
