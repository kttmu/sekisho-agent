# Sekisho Agent v0.3（承認型・要求仕様書からの開発対応）

名前は、通行を調べる「関所」にちなみます。AIに送る内容と、AIによる変更を、人が確かめてから通します。Microsoft の公式製品ではありません（旧名: M365 Copilot Agent）。

Microsoft 365 Copilot Chat または Claude Code CLI を頭脳にして、VS Code 上で次の2つを行うエージェントです。

1. **通常の指示**: ファイルの調査・修正・テスト実行
2. **要求仕様書から開発**: Markdownの要求仕様書 → 開発計画 → 計画の承認 → タスクごとに実装・検証 → 進捗の保存・再開 → 結果報告

内部の設計と残タスクの一覧は[基本設計書](docs/Basic_design.md)に、AIとの通信だけを Python から使う方法は[copilot_client の説明](docs/copilot_client.md)にあります。

**既存ファイルの変更は、必ず VS Code 上で承認してから行います。新規ファイルの作成は自動承認です**（`.vscode/` などドットで始まる場所を除く）。
コマンドの承認は、設定 `sekishoAgent.approvalMode` で選びます。

| 対象 | `plan`（既定） | `strict` |
|---|---|---|
| 確認用のコマンド（`git status` / `git diff` / `git log`、`ls` / `dir` / `pwd`。使えるオプションも限定） | 自動で実行 | 自動で実行 |
| 承認した計画に書かれた Python のテスト・検証コマンド | 計画の承認画面に一覧を出し、以後は自動で実行 | 毎回承認 |
| **ファイルの削除、git のコミット、パッケージのインストール** | **必ず承認** | **必ず承認** |
| 許可範囲の外の一覧（`ls ..` など） | 毎回承認 | 毎回承認 |
| その他（`npm test` など） | 毎回承認 | 毎回承認 |
| 許可範囲の外のパスを含むコマンド（一覧を除く） | 実行不可 | 実行不可 |
| 再帰削除、`git push`、`curl` など | 実行不可 | 実行不可 |

`plan` では、AIが書いたテストコードが、内容の確認なしで実行されます。ただし、テストの中で既存ファイルの削除、git のコミット、`pip`、外部プログラムの起動をしようとすると、その直前で止めて承認を求めます。`.sekisho` と `.git` への書き込みは、承認の有無にかかわらず止めます。

### アクセスできる範囲

AIがアクセスできるのは、**作業フォルダと、設定 `sekishoAgent.allowedPaths` に登録したフォルダだけ**です。

```json
"sekishoAgent.allowedPaths": ["D:\\shared\\specs"]
```

- ユーザー設定に書いてください（作業フォルダの `.vscode/settings.json` に書いても無効です）。
- 作業フォルダの親と、ドライブ全体は登録できません。
- 登録したフォルダへの書き込みは、新規ファイルでも承認が必要です。
- 実行した Python スクリプトが範囲外を読み書きしようとした場合も、止めます。
- 親フォルダにある git リポジトリは使いません。リポジトリの一部だけを開いている場合は、リポジトリのフォルダを開いてください。
- 親フォルダに `pyproject.toml` などがあると、pytest がそれを読もうとして止まることがあります。作業フォルダに `pytest.ini` を置くと解消します。

この仕組みは誤操作を防ぐためのもので、サンドボックスではありません。Python 以外のプログラムの内部の動作や、監視を回避する悪意のあるコードは止められません。
コマンドを承認すると、自動作成されたコードが実行されることがあります（pytest など）。承認前に新規ファイルの内容を確認してください。

## 構成

```
VS Code 拡張 (extension.js)
  チャット / 進捗表示 / 差分表示 / 承認
        │ JSON Lines（標準入出力）
python/server.py
  ├─ project_orchestrator.py  全体の制御（計画 → 承認 → 実装 → 検証 → 次のタスク）
  │    ├─ project_planner.py  要求の抽出・計画の作成・計画の検証（ID重複/依存/循環/網羅/完了条件/検証方法/パス）
  │    ├─ task_manager.py     状態遷移・次タスクの選択・保存・中断からの再開
  │    └─ task_verifier.py    完了判定（V1 成果物 / V2 構文 / V3 検証コマンド）
  ├─ agent_core.py            1タスク分のやり取り・ファイル操作・文脈の組み立て
  │    ├─ reply_parser.py     AIの返信の解析（操作 / 質問 / 完了報告）
  │    ├─ access_scope.py     アクセスできる範囲と、読み取り禁止の判定
  │    ├─ investigator.py     Copilotモードの事前調査
  │    ├─ command_policy.py   コマンドの承認区分
  │    ├─ command_runner.py   コマンドの承認・実行・終了コードの判定
  │    ├─ guard\sitecustomize.py  実行中の Python の監視
  │    ├─ context_index.py    関連するコードと履歴の検索
  │    └─ project_rules.py    プロジェクトの決まり（rules.md）
  ├─ send_gate.py             送信前の機密情報の検査と承認
  │    └─ send_log.py         送信の記録・検証・CSV出力
  ├─ client_profile.py        AIごとの文字数の上限
  └─ copilot_adapter.py       高速入力・コードブロック取得
       └─ copilot_client.py   AIとの通信（単独でも利用可）
        │ mode=copilot: Playwright   │ mode=claude: claude -p
M365 Copilot Chat              Claude Code CLI
```

### 使用するAIの切り替え

| 方法 | 操作 |
|---|---|
| VS Code | コマンド「Sekisho Agent: 使用するAIを切り替える」、または設定 `sekishoAgent.mode`（`copilot` / `claude`） |
| ターミナル | `py python\server.py --cli --mode claude`（`--claude-path`、`--claude-model` も指定可） |

切り替えると、次の指示から新しいチャットになります。`claude` でも、変更とコマンド実行の承認の流れは同じです。
調査は、Claude Code 自身の読み取り専用ツール（`Read` / `Grep` / `Glob`）で行います。**作業フォルダ内のファイルを、AIの判断で読み取って送信します。** 読み取ったファイルは画面に表示します。

使わない場合は `sekishoAgent.claudeNativeRead` を `false` にします（従来どおり、文章の返信だけを使います）。

送信内容は Anthropic 側に送られます。利用枠または料金は、ログイン中のアカウントのものを消費します。

`copilot` では、Copilot の代わりに Python が調査します。

- **事前調査:** 指示に出てくる語とファイル名を作業フォルダで検索し、見つかった行を最初の送信に添えます。添えたファイルは画面に表示します。関数名やファイル名を指示に書くと、見つかりやすくなります。
- **追加の調査:** Copilot は `list_files` / `read_file` / `search` を、1回の返信で5件まで使えます。

どちらのモードでも、`.env*` の内容は読み取らせません。ほかに除外するものは `sekishoAgent.readDenyPatterns`（例: `**/secrets/**`）で指定します。除外したファイルも、名前は一覧に出ることがあります。`git diff` や `git log -p` の出力からも、除外したファイルの差分を取り除きます。`.env` の内容を直接表示するコマンド（`git show HEAD:.env` など）は承認画面に出るので、却下してください。

### 送信前の確認（機密情報）

AIに送る内容は、送信の直前に手元で検査します。次のものが見つかると送信を止め、画面で確認を求めます。

- 秘密鍵、APIキー、トークン、パスワード、接続文字列
- メールアドレス、電話番号、クレジットカード番号、マイナンバー
- 設定 `confidentialWords` に登録した社外秘の語

項目ごとに「伏せて送る」（初期の選択）か「そのまま送る」を選びます。「送らない」を押すと、何も送らずに終わります。選択は、その指示または開発タスクの間だけ有効です。

- 伏せた値は `〔伏せ字1〕` のような目印に置き換えて送ります。伏せた行は、AIには変更できません。
- 設定 `confirmPaths` に登録したファイルは、機密情報が見つからなくても、送る前に確認します。
- 設定 `reviewEverySend` を有効にすると、送信のたびに全文を確認できます。
- `claude` では、CLI が自分で読み取るファイルは検査を通りません。検査を通すには `claudeNativeRead` を `false` にしてください。

### 送信の記録

AIに送るたびに、作業フォルダの `.sekisho\sends.jsonl` に記録します。記録できないときは送信しません。

- **残すもの:** 日時、Windows の利用者名、送信先、文字数、送信文のハッシュ、送ったファイルと行、検出した項目の種類・件数・選択
- **残さないもの:** 送信文の本文、検出した値
- 指示が終わると、送ったファイルの一覧を画面に表示します。
- コマンド「送信の記録を検証する」で、途中の書き換えや削除がないかを調べます。末尾の削除と、全体の作り直しは検出できません。
- コマンド「送信の記録をCSVに出力する」で、期間とファイル名を指定して書き出します。

記録には利用者名とファイル名が含まれます。git で管理しているフォルダでは、`.gitignore` に `.sekisho/` を加えてください。

### 責任の分担

| 判断 | 担当 |
|---|---|
| 何を作るか（タスク分解・完了条件） | ProjectPlanner（Copilotが案を作り、Pythonが検証） |
| 計画を採用するか | ユーザー（承認 / 修正依頼 / 中止） |
| 次に何をするか | TaskManager |
| どう実装するか | Copilot + Agent |
| 変更・コマンドを許可するか | ユーザー |
| タスクが完了したか | TaskVerifier（Copilotの `[[DONE]]` は使わない） |

## フォルダ構成

```
<配置先>\
└─ sekisho-agent\    ← この一式
   ├─ package.json / extension.js / media\icon.svg
   ├─ python\  server.py agent_core.py copilot_adapter.py copilot_client.py
   │           project_orchestrator.py project_planner.py task_manager.py task_verifier.py
   │           reply_parser.py client_profile.py command_policy.py command_runner.py context_index.py project_rules.py
   │           access_scope.py investigator.py send_gate.py send_log.py guard\sitecustomize.py
   ├─ docs\    Basic_design.md（基本設計書） copilot_client.md（通信部品の説明）
   ├─ tests\   test_*.py（pytest） helpers\vscode_stub.js
   └─ examples\requirements_sample.md
```

以前の版から更新する場合は、この一式を置き換えてください。隣の `copilot_client` フォルダと、設定 `copilotClientDir` は使わなくなりました。

「M365 Copilot Agent」から更新する場合は、次の3つを新しい名前に変えてください。自動では移行しません。

| 対象 | 変更前 | 変更後 |
|---|---|---|
| VS Code の設定 | `m365Agent.〜` | `sekishoAgent.〜` |
| 作業フォルダ内の保存フォルダ | `.m365agent` | `.sekisho` |
| 作業フォルダの `.gitignore` | `.m365agent/` | `.sekisho/` |

保存フォルダの名前を変えれば、途中の開発計画と送信の記録をそのまま使えます。設定を変え忘れると既定値に戻るため、読み取り禁止や社外秘の語も効かなくなります。以前の拡張は、アンインストールしてください。

## 使い方

### 1. 事前確認

Python 3.11 以上と VS Code 1.106 以上が必要です。

```powershell
cd <配置先>\sekisho-agent
py -m pip install playwright  # copilot モードで使う（未導入の場合。Edge は既存のものを使う）
py -m pip install pytest      # 検証コマンドで使う（未導入の場合）
py python\server.py --selftest
```

### 2. VS Code で起動
- お試し: このフォルダを VS Code で開いて `F5`
- 常用: このフォルダを `%USERPROFILE%\.vscode\extensions\local.sekisho-agent-0.3.0` にコピーして VS Code を再起動（アクティビティバーにアイコンが常時表示されます）

### 3. 要求仕様書から開発する
1. 作業したいフォルダを開き、要求仕様書（.md）を置く（例: `examples\requirements_sample.md` をコピー）
2. 「要求書から開発」ボタン、またはエクスプローラーで .md を右クリック →「要求仕様書から開発する」
3. 計画（`.sekisho\project\plan.md`）が開くので、**承認 / 修正を依頼 / 中止** を選ぶ
4. タスクごとに、変更（差分）とコマンドを承認する。各タスクの最後に検証が自動で走る
5. 終了後、`.sekisho\project\report.md`（報告）を確認する

### 4. 質問・却下・決まり
- 結果を左右する点が曖昧なとき、AIが選択肢付きで質問します。選択肢を押すか、自由に回答してください
- 変更やコマンドを却下するとき、理由を書くとAIに伝わります。「この理由を今後も適用する」を選ぶと `.sekisho\rules.md` に保存し、以後の新しいチャットに毎回渡します（2,000字まで。手で編集できます）
- 完了報告の最後の【実行の記録】は、AIの説明ではなく、実際に変更したファイルと実行したコマンドの記録です

### 5. 中断と再開
中断は「中断」ボタン。続きは「再開」、失敗・停止したタスクは「失敗タスクを再実行」。
ターミナルの場合: `py python\server.py --cli --root <作業フォルダ>` で `/plan 要求仕様書.md`、`/resume`、`/retry`、`/status`。

## 設定

設定名の先頭には `sekishoAgent.` が付きます。※の設定は、ユーザー設定に書いてください（作業フォルダの設定では変更できません）。＋の設定は、ユーザー設定と作業フォルダの設定を合わせて使います。作業フォルダの設定で保護を弱めることはできません。

| 設定 | 既定値 | 内容 |
|---|---|---|
| `mode` | `copilot` | 使用するAI（`copilot` / `claude`） |
| `approvalMode` ※ | `plan` | コマンドの承認方式（`plan` / `strict`） |
| `allowedPaths` ※ | `[]` | 作業フォルダのほかにアクセスを許可するフォルダ（絶対パス） |
| `readDenyPatterns` ＋ | `[]` | `.env*` のほかに、AIに読み取らせないファイル |
| `confirmPaths` ＋ | `[]` | 送る前に画面で確認するファイル（例: `**/設計/**`） |
| `confidentialWords` ＋ | `[]` | 社外秘の語。送信文に含まれていれば画面で確認する |
| `reviewEverySend` ＋ | `false` | 送信のたびに、全文を画面で確認する |
| `claudeNativeRead` ※ | `true` | claude: CLI の読み取り専用ツールを使う |
| `claudePath` ※ / `claudeModel` | 空欄 | claude: CLI の場所 / モデル名。空欄なら自動検出 / CLI の既定 |
| `pythonPath` | 空欄 | Python の実行コマンド。空欄なら Windows は `py` |
| `maxSteps` / `taskSteps` | 50 / 25 | 通常の指示 / 開発タスクのステップ数の上限 |
| `maxAttempts` | 3 | 開発タスクの試行回数の上限 |
| `maxChars` | 0 | 操作結果1件の最大文字数。0 ならモード別（copilot 2,500 / claude 20,000） |
| `requirementPattern` | 空欄 | 要求IDの正規表現 |
| `includeActiveFile` | `true` | 指示に、開いているファイル名と選択行を添える |

## 要求仕様書の書き方

要求IDを見出し・表・箇条書きの先頭に書くと、IDごとに本文を切り出します。

```markdown
## REQ-001 CSVの読み込み
UTF-8のCSVを読み込めること。

| Req-ANS-SYS-EVENT-4 | 顔認証中の扱い |
- FR-12: 集計結果を表示すること
```

- 既定で認識するID: `REQ-001`、`Req-ANS-SYS-EVENT-4`、`FR-1`、`NFR-1`、`SR-`、`SYS-`、`UR-`、`SWR-` など。社内の形式が違う場合は設定 `sekishoAgent.requirementPattern`（正規表現）で指定
- IDが無い場合は、`##` / `###` 見出しを要求として扱います（H-01, H-02 …）
- 計画の作成時は、要求の本文を上限まで渡します（Copilot 3,500字、Claude 30,000字）。収まらずに省略した要求は、計画の承認画面に示します
- 各タスクの実装時は、関連する要求の本文だけを渡します

## 仕組みの要点

| 項目 | 内容 |
|---|---|
| 計画の検証 | タスクID重複、存在しない依存先、循環依存、未網羅の要求、要求仕様書にないID、完了条件なし、コードを作るのに検証コマンドなし、作業フォルダ外・`.git` へのパス、危険なコマンド。不備は Copilot に返して作り直させる（最大2回） |
| タスクの状態 | pending → ready → in_progress ⇄ awaiting_approval / awaiting_answer → verifying → completed / ready（再試行）/ failed / blocked |
| 完了判定 | V1 成果物がすべて存在 → V2 .py/.json の構文 → V3 検証コマンドが終了コード0。合格しない限り completed にしない |
| 修正と再試行 | 不合格なら、まず同じチャットで最大2回直させる。直らなければ、不合格内容を添えて新しいチャットでやり直す（最大3回。設定 `maxAttempts`）。新しいチャットでも同じ失敗なら blocked |
| 終了コード | 存在しないコマンドは127（不合格）。外部プログラムはその終了コード |
| 複数の読み取り | 1回の返信で最大5件の読み取り・検索をまとめて実行。変更とコマンドは1件ずつ |
| 関連コード | 指示に出てくる関数名・ファイル名と一致するコードだけを、行番号付きで添える |
| 文脈 | タスクごとに新しいチャット。渡すのは、タスク・関連要求・成果物・完了条件・検証コマンド・完了済み成果物・前回の不合格内容（Copilot 約3,800字、Claude 約20,000字以内） |
| 保存 | `.sekisho\project\development_plan.json`（進捗の正）、`plan.md`（計画）、`report.md`（報告）。保存は一時ファイル経由の置き換え |
| 再開 | 途中状態（実装中・承認待ち・検証中）のタスクは ready に戻し、再実行・再検証する（無条件に完了扱いにしない） |
| 全体検証 | 全タスク完了後、全タスクの検証コマンドをまとめて再実行（後のタスクが前の機能を壊していないか）。不合格なら該当タスクを「失敗」に戻し、「失敗タスクを再実行」で直せる。却下した場合は「未実施」として一時停止し、「再開」で続ける |
| 追跡性 | テストファイルに要求IDが書かれていなければ警告（合否には使わない） |
| python コマンド | 検証・実行コマンド先頭の `python` / `py` は、エージェントを動かしている Python に置き換えて実行 |

## 安全のための仕組み

- 許可範囲（作業フォルダと登録したフォルダ）の外は操作不可。`.git` と `.sekisho` は書き込み不可
- 既存ファイルは、Copilotに実際に送った行だけ変更可能（全文置換は全行を送った場合のみ）
- 変更後に構文エラーになる `.py` / `.json` は、承認を求める前に差し戻す
- 変更前のファイルを `.sekisho\backups\` に保存。操作ログは `.sekisho\log.jsonl`
- 文字コード（UTF-8 / BOM付き / Shift_JIS）と改行コードを保つ
- 再帰削除・`curl` / `wget`・`git push` などの代表的な危険コマンドは、承認以前に実行不可（パターン一致による安全網で、サンドボックスではありません）

## 制約・未確認事項

- **`copilot` は会社または学校のアカウントで使ってください**: 個人向け Copilot の利用規約は、プログラムによるアクセスを禁じています。個人用アカウントの画面では、送信も確認できていません
- **v0.3 は M365 Copilot Chat と VS Code の実機では未確認**: 確認済みなのは、自動テスト（ダミー応答、模擬VS Code API、Edge上の画面）と、実際の Claude Code CLI での動作です
- **返信の完了判定**: v0.3 では、停止ボタンが消えてから1秒で完了とみなします（以前は6秒）。返信が途中で切れる場合は `CopilotClient` の `settle_sec` を長くしてください
- **コード例を含む文書**: Copilot の画面で、入れ子のコードブロックを正しく取得できるかは未確認です。`--selftest` の「入れ子の囲み」で確認できます
- **長いコードブロック**: Copilot のコード表示は仮想エディターのため、長いコードでは一部の行しか描画されない可能性があります（未確認）。行番号が飛んでいると警告をログに出します。`.py` は構文チェックで欠落の多くを検出できますが、すべてではありません。1ファイルを小さく保つ計画にしています
- **Copilotの計画の質**: 計画はCopilotの案です。Python側で形式と網羅性は検証しますが、分け方の妥当性は計画の承認時に確認してください
- **テストもCopilotが作成**: 要求を誤解したまま実装とテストの両方を作る可能性があります。検証合格は、要求の妥当性や顧客受容性まで保証しません。要求とテストの対応はレビューで確認してください
- **中断のタイミング**: 「中断」は、Copilotの返信待ちが終わった時点で効きます
- **入力文字数**: Copilot への1回の送信は7,200字以内に抑えていますが、Copilot側の上限は公表されていません。`maxChars` を大きくしても、この上限は変わりません
- **機密情報の検査には見落としがあります**: 形や語で探すため、未公開の仕様のような、文章の意味としての機密は見つけられません。機密情報のあるフォルダは `readDenyPatterns` か `confirmPaths` に登録してください。Claude Code CLI が自分で読み取るファイルは、検査も記録もされません
- ソースコードと要求仕様書の内容が、使用中のAI（Copilot Chat または Claude）に送信されます。社内の情報取扱ルールと、画面自動操作の利用可否を確認してください

## テスト

```powershell
py -m pytest -q
```
（pytest が必要です。CopilotにもClaudeにも接続しません。2〜4分ほどかかります。他の処理と同時に実行すると、処理時間を測るテストが失敗することがあります。`test_extension.py` は Node.js と Edge を使い、なければスキップします）

## コミットに使うメールアドレスの設定

git のコミットには作成者のメールアドレスが記録され、GitHub に push すると誰でも見られます。個人のアドレスを公開しないように、コミットの前に、このリポジトリ専用のアドレスを設定してください。

```powershell
cd <配置先>\sekisho-agent
git config --local user.email "sekisho-agent@example.invalid"   # 実在しないダミーのアドレス
git config --local user.email                                   # 設定の確認
```

- この設定は `.git\config` に保存され、クローン先には引き継がれません。クローンするたびに設定してください。ほかのリポジトリの設定は変わりません。
- ダミーのアドレスでは、コミットが GitHub のアカウントに紐づきません。紐づけたい場合は、GitHub の Settings → Emails で「Keep my email addresses private」を有効にし、そこに表示される `〜@users.noreply.github.com` のアドレスを設定してください。
- 設定が効くのは、以後のコミットだけです。push の前に、記録済みのアドレスを次のコマンドで確認してください。

```powershell
git log --all --format="%h %ae %ce"
```
