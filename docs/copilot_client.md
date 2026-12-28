# copilot_client の説明

VS Code 拡張が使う、AIとの通信部品（`python/copilot_client.py`）の説明です。単独のライブラリとしても使えます。


| version |  リリース日 | 変更履歴 | 動作確認環境 |
| --- | --- | --- | --- |
| v1　| 2026/12/17 | - | OAPC  |



Microsoft 365 Copilot Chat（ブラウザ版）を Playwright 経由で操作し、他の Python スクリプトから `ask(prompt) -> 回答` の形で呼び出すためのライブラリです。

> **注意（必読）**
> - 公式 API ではなく、**画面操作の自動化**です。画面仕様が変わるとセレクタ（後述）の修正が必要になります。
> - 自動入力が社内の AI 利用ガイドラインに合うか、利用前に確認してください。入力できる情報のレベルは、ガイドラインの範囲内に限ります。
> - 動作は作成者の環境で確認した範囲に限ります。`Selectors.generating`（生成中の判定）は未確認の候補です。


## 0. モードの切り替え（Copilot / Claude Code CLI）

同じ `CopilotClient` のまま、接続先を切り替えられます。既定は従来どおり `copilot` です。

| mode | 接続先 | 必要なもの |
|---|---|---|
| `copilot`（既定） | M365 Copilot Chat（Edge の画面操作） | `playwright`、Edge |
| `claude` | Claude Code CLI（`claude -p`） | ログイン済みの Claude Code CLI（`playwright` は不要） |

```python
with CopilotClient(mode="claude") as cp:      # 引数で指定
    print(cp.ask("〇〇について3行で説明して").answer)
    cp.set_mode("copilot")                     # 途中で切り替え（次の ask から新規チャット）
```

- 環境変数 `COPILOT_CLIENT_MODE=claude` でも指定できます（既存スクリプトの変更は不要）。引数があれば引数を優先します。
- CLI は、`claude_path` → PATH → `~/.local/bin` → VS Code 拡張に同梱のもの、の順に探します。
- 未ログインの場合は `claude auth login` を実行してください（`login_wait_sec` 秒まで待ちます）。
- 既定では、CLI のツール・MCP・CLAUDE.md・ユーザー設定は使わず、文章のやり取りだけを行います。ファイル操作やコマンド実行はしません。
  `claude_read_dir` を指定した場合だけ、そのフォルダ（と `claude_read_extra` のフォルダ）内の読み取りと検索（`Read` / `Grep` / `Glob`）を許可します。書き込みとコマンド実行は、この場合もできません。
  `settings.json` の `env` も読まれないため、Bedrock などの接続設定は OS の環境変数で指定してください。
- `answer` は Markdown のまま返ります。`send_method` は `claude` になります。
- 有効な共通引数は `max_reply_sec`、`login_wait_sec`、`prompt_filter`、`on_login_required` です。`selectors`、`headless`、`debug_dir` など画面操作用の引数は無視されます。
- 会話の履歴は、Claude Code の通常のセッションとして PC 内（`~/.claude/projects`）に残ります。
- `--safe-mode` と `--restricted` に対応した CLI が必要です（2.1.358 で確認）。

---

## 1. 特長

- `with` 文で起動・終了を管理
- 複数行のプロンプトに対応
- **新規チャット**と**同一チャットでの継続**を切り替え可能
- 複数質問の一括処理（`ask_many`）。1 件失敗しても続行
- 結果を構造化データ（`CopilotResult`）で返却。txt / json で保存可能
- 失敗時のスクリーンショット・HTML の保存（任意）
- 送信前チェック用のフック（`prompt_filter`）
- ログイン切れの検知と通知

## 2. 前提環境

| 項目 | 内容 |
|---|---|
| OS | Windows |
| Python | 3.11（動作確認環境） |
| ブラウザ | インストール済みの Microsoft Edge |
| ライブラリ | `playwright` |
| 実行形態 | 自分の PC で、**画面を開いたまま**使用（`headless=False`） |

## 3. セットアップ

```powershell
pip install playwright
```

- Edge は既存のものを使うため、`playwright install` によるブラウザのダウンロードは不要です。
- `copilot_client.py` を、呼び出すスクリプトと同じフォルダ（または `PYTHONPATH` の通った場所）に置いてください。

### 初回ログイン

専用プロファイル（既定: `~/edge_copilot_pw_profile`）を使います。初回だけ手動でサインインします。

```python
from copilot_client import CopilotClient

with CopilotClient() as cp:
    cp.login()   # 開いた Edge で手動サインイン。入力欄が出たら完了
```

2 回目以降は、サインイン状態がプロファイルに保持されます（保持されない場合は 7 章を参照）。

## 4. 使い方

### 4.1 基本

```python
from copilot_client import CopilotClient

with CopilotClient(debug_dir="debug") as cp:
    r1 = cp.ask("〇〇について3行で説明して", new_chat=True)  # 新規チャット
    print(r1.answer)

    r2 = cp.ask("それを表にして")                           # 同じチャットで継続
    print(r2.answer, r2.elapsed_sec)
```

### 4.2 複数質問の一括処理

```python
with CopilotClient() as cp:
    prompts = ["質問A", "質問B", "質問C"]

    # 各質問を新規チャットで送る（既定）
    results = cp.ask_many(prompts)

    # 全質問を 1 つの会話として続ける
    # results = cp.ask_many(prompts, new_chat_each=False)

    CopilotClient.save_results(results, "out/result.json")  # .json → JSON
    CopilotClient.save_results(results, "out/result.txt")   # それ以外 → 区切り形式テキスト（追記）
```

### 4.3 送信前チェック（prompt_filter）

```python
from copilot_client import CopilotClient, PromptRejected

def check(prompt: str) -> str:
    if "極秘" in prompt:
        raise PromptRejected("極秘情報は送信できません")
    return prompt

with CopilotClient(prompt_filter=check) as cp:
    cp.ask("...")
```

`prompt_filter` は送信直前に呼ばれ、加工後の文字列を返します。送信を止めたい場合は `PromptRejected` を送出します。

## 5. API リファレンス

### `CopilotClient(...)`

| 引数 | 既定値 | 説明 |
|---|---|---|
| `profile_dir` | `~/edge_copilot_pw_profile` | 専用プロファイルの保存先 |
| `selectors` | `Selectors()` | 画面要素のセレクタ |
| `headless` | `False` | 画面非表示で実行（ログインが必要な運用では `False` 推奨） |
| `login_wait_sec` | `300` | 手動ログインを待つ最大秒数 |
| `first_reply_sec` | `300` | 回答が現れるまでの最大秒数 |
| `stable_sec` | `5.0` | 回答が変化しなくなってから完了とみなす秒数 |
| `max_reply_sec` | `300` | 1 回答あたりの最大秒数 |
| `type_delay_ms` | `15` | 1 文字ごとの入力間隔（ms） |
| `debug_dir` | `None` | 指定すると、失敗時にスクリーンショットと HTML を保存 |
| `prompt_filter` | `None` | 送信前チェック用の関数 |
| `on_login_required` | ビープ音とメッセージ | ログインが必要になったときの通知関数 |
| `mode` | `None` | `copilot` / `claude`。`None` なら環境変数 `COPILOT_CLIENT_MODE`、なければ `copilot` |
| `claude_path` | `None` | Claude Code CLI の場所（`None` なら自動検出） |
| `claude_model` | `None` | Claude のモデル名（例: `sonnet`。`None` なら CLI の既定） |
| `settle_sec` | `1.0` | 停止ボタンが消えてから、完了とみなすまでに本文が変化しない秒数 |
| `claude_read_dir` | `None` | Claude に読み取りを許可するフォルダ。`None` なら読み取らせない |
| `claude_read_deny` | `()` | `.env*` 以外に読み取らせないファイルのパターン（例: `**/secrets/**`） |
| `claude_read_extra` | `()` | `claude_read_dir` のほかに、Claude に読み取りを許可するフォルダ（絶対パス） |
| `on_claude_tool` | `None` | Claude が読み取り・検索をするたびに呼ばれる関数（`name`、`input`、`ok`、`output` の辞書を渡す） |

### メソッド

| メソッド | 説明 |
|---|---|
| `start()` / `close()` | 起動 / 終了。通常は `with` 文を使用 |
| `login()` | チャット画面を開き、入力欄が出るまで待つ（初回ログイン用） |
| `new_chat()` | 新しいチャットを開始 |
| `mode` / `set_mode(mode)` | 現在のモード（読み取り専用） / モードの切り替え |
| `ask(prompt, new_chat=False)` | 指示を送り、`CopilotResult` を返す。失敗時は例外 |
| `ask_many(prompts, new_chat_each=True)` | 複数指示を順に処理し、`list[CopilotResult]` を返す |
| `save_results(results, path)` | 結果を保存（静的メソッド） |

### `CopilotResult`

| フィールド | 説明 |
|---|---|
| `prompt` | 送信した指示 |
| `answer` | 回答テキスト |
| `ok` | 成功したか |
| `error` | 失敗時のエラー内容 |
| `elapsed_sec` | 所要時間（秒） |
| `timestamp` | 実行時刻 |
| `new_chat_started` | この質問で新規チャットになったか |
| `send_method` | 送信方法（`button`、claude モードでは `claude`） |

### 例外

| 例外 | 発生条件 |
|---|---|
| `CopilotError` | 基底クラス |
| `LoginRequired` | 待機時間内にログインが完了しなかった |
| `PromptRejected` | `prompt_filter` により拒否された |
| `SendFailed` | 入力・送信操作に失敗した |
| `ReplyTimeout` | 回答が現れない、または完了しなかった |

### 例外の扱い

- `ask()` は例外を送出します。
- `ask_many()` は 1 件の失敗では止まらず、その結果を `ok=False` で返します。ただし `LoginRequired` のときは中断します。

## 6. 動作仕様の注意点

- **会話の継続**：`ask()` は既定で直前の会話に続けて送信します。初回は自動で新規チャットになります。
- **継続中のログイン切れ**：再ログイン後は会話が失われるため、自動で新規チャットに切り替え、`new_chat_started=True` になります。継続を前提にする場合は、この値を確認してください。
- **回答の完了判定**：停止ボタンが表示されて消えた場合は、その後 `settle_sec` 秒間、本文が変化しなければ完了とみなします。コードブロックが閉じていないときは `stable_sec`（最短6秒）、停止ボタンを検出できなかったときは `stable_sec`（最短8秒）待ちます。
- **ログ**：`copilot_client.py` と同じフォルダの `copilot_debug.log` に出力します。環境変数 `COPILOT_CLIENT_LOG` で場所を変更できます（VS Code 拡張は、拡張の保存領域を指定します）。
- **送信の確認**：送信ボタンを押した後も文が入力欄に残っている場合は、1回だけ押し直します。それでも残っていれば、約10秒で `SendFailed` になります。
- **回答の形式**：`inner_text` で取得するため、表や箇条書きの書式は崩れる場合があります。
- **スレッド**：1 インスタンスは 1 スレッドからのみ使用できます（Playwright の同期 API の制約）。並列実行は対象外です。
- **プロファイル**：同じプロファイルを複数のプロセスで同時に開けません。

## 7. ログイン切れへの対策

確実な解決策は確認できていません。現実的な対策は次のとおりです。

1. **検知して通知し、再ログイン後に続行**（実装済み）：入力欄が出なければログイン切れとみなし、通知して最大 `login_wait_sec` 秒待ちます。通知方法は `on_login_required` に関数を渡して変更できます（Teams 投稿など）。
2. **シングルサインオン（SSO）の活用**：専用プロファイルの Edge に Windows の会社アカウントでサインインすると、再認証が自動で通る可能性があります（未確認）。
3. **サインイン有効期間の確認**：再ログインの頻度は組織側の設定で決まる場合があります。IT 部門に確認してください。

無人の定期実行を行う場合は、ログイン切れの影響を受けにくい公式の Microsoft 365 Copilot Chat API を検討してください（ライセンスと管理者同意が必要）。

## 8. トラブルシューティング

| 症状 | 確認すること |
|---|---|
| 入力後に送信されない | `SendFailed` / `ReplyTimeout` の発生状況と、`debug_dir` のスクリーンショットを確認。`Selectors.send` を調整。`type_delay_ms` を増やす |
| 回答が取得できない（タイムアウト） | `Selectors.reply` が回答部分に当たっているか確認 |
| 回答が途中で切れる | `settle_sec` と `stable_sec` を長くする。`Selectors.generating` を実画面に合わせる |
| 前回の回答を取得してしまう | 質問が送信されたか、`send_method` と画面を確認 |
| ログインを毎回求められる | 7 章を参照 |

### セレクタの調整

画面要素のセレクタは `Selectors` にまとめています。画面更新で動かなくなった場合は、ここだけを直します。

```python
from copilot_client import CopilotClient, Selectors

sel = Selectors(reply="[data-testid='新しい値']")
with CopilotClient(selectors=sel) as cp:
    ...
```

調査方法：Edge で F12 を押し、入力欄・回答・送信ボタンを右クリックして「検証」で確認します。`id`、`data-testid`、`role` など、変わりにくい属性を優先してください。

## 9. 制限事項

- テキストの入出力のみ（ファイル添付、画像の取得は未対応）
- ストリーミング、並列実行は未対応
- 無人実行は想定していません（ログイン切れに自動では対応できません）

## 10. ファイル構成

```
python/copilot_client.py   ライブラリ本体
docs/copilot_client.md   本書
```
