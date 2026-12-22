# obsidian-r2-sync-cli 要件定義

## 目的

Obsidianが起動していない状態でも、VaultとCloudflare R2を同期できる独立CLIを提供する。デスクトップ版はNode.jsで双方向同期し、iOS版はiOSショートカットからa-ShellのPythonを起動して、Remotely Saveのファイル適用経路を避けた同期を検証する。

## プロジェクト運用

- 本書と設計書は本リポジトリのルートに置く
- ソースコード、テスト、設定テンプレートも本PJで管理する
- Node.js版ソースは`src/`、Python版ソースは`py/`、テストは`tests/node/`と`tests/python/`へ実装別に配置する
- 利用者環境のVault内にある生成済みバンドル配置先は、要件・設計・ソースの管理場所にしない
- 本リポジトリの実装変更後、必要な場合だけ `npm run build` でバンドルを生成し、利用者が指定する配布先へ配置する
- 実値の `config.json`、アクセスキー、パスワード、個人用パスはコミット・バンドル・Vaultへ含めない

## デスクトップ版の要件

- Node.jsからR2のS3互換APIへ直接アクセスする
- Remotely Saveのrclone-base64暗号化形式と互換にする
- VaultとR2を全走査し、独自の3-way比較でPUSH／PULL／NOOP／削除を判定する
- `config.json`の`statePath`で本PJ自身の前回状態を管理する
- full同期の両側変更ファイルは、`conflictResolution`（`merge`／`local`／`remote`）で解消方向を指定できる。既定値は`merge`とし、`--conflict-resolution`で設定値を実行単位に上書きできる
- 設定移行時は、旧Node版の`.sync-state.json`を自動で新stateへ採用しない。新`statePath`が存在せず旧stateだけが存在する場合は、R2接続・Vault/R2変更を行わず、明示的な移行を要求する
- デフォルトはdry-runとし、実行系・削除系には明示フラグを要求する
- `NOOP`は変更なし件数として表示するだけで、適用処理・checkpoint更新・適用進捗には含めない
- `npm test`で偽リモートと一時Vaultを使った同期判定・適用を検証できる

### Node.js版の安全性

- Vault内のsymlink、junction、reparse pointを経由してVault外の実体を読み書き・削除してはならない。同期対象として採用するローカルパスと、適用直前に解決するパスの両方でVault実体配下を確認する
- R2一覧の復号後に同じNFC相対パスへ複数objectが対応した場合、そのパスは競合として計画・適用から除外する。remote一覧自体を検証できない全体エラーでは、いかなるmutationも開始しない
- `--apply`開始前に、PUSH、PULL、MERGE、DELETE、FORGETの全対象をlocal snapshot（内容hashまたは不在）で再確認する。mtime/sizeだけでは再確認完了とみなさない
- Probeは既存ファイルを無条件に上書きせず、前回stateまたはdry-runなしの既存targetを競合として停止する。設定ファイル、checkpoint、checkpoint一時ファイルはProbe対象からも除外する
- PUSH batchの一部失敗時は成功分をcheckpointした後、後続のPULL、MERGE、削除、FORGETを実行しない

## iOS版の要件

### 対象

- 実行経路は iOSショートカット → a-Shell `In App` → Python
- R2とiPhone間のfull同期。PULL、明示許可されたPUSH／削除／mergeを含む
- ローカルVaultとR2の双方を全走査する
- 現行PC版とR2オブジェクト形式、暗号化、ファイル名規則、差分判定を互換にする
- Vaultは利用者が指定するローカルファイル領域を対象にする。特定のVault名や個人環境を前提にしない
- 現行の同期対象・除外設定を踏襲する

### iOSの実行オプション

- `--apply`がない実行はdry-run。付けるとPUSH／PULL／mergeを実行する
- リモート／ローカル削除だけは`--allow-delete`が必要
- `conflictResolution=local`はVault側をPUSHしてR2側を置換し、`conflictResolution=remote`はR2側をPULLしてVault側を置換する。`merge`で解消できない重複変更、baseなし、バイナリは衝突コピーで解決するが、この指定ではコピーを作らず片側を採用し、もう片側の内容は残さない
- iOSバックグラウンド実行の保証
- 全走査・全量取得に対する5秒保証

### 安全性

- 同期状態は設定ファイルと同じVault内フォルダへ置ける。ログは結果出力として扱い、Vault内へ自動保存しない
- 状態形式はPC版と互換にするが、端末ごとの状態ファイルは共有しない
- 取得物は一時ファイルへ保存し、検証後に原子的置換を行う
- R2のmtimeをローカルへ復元する
- Python full modeは競合したパスだけを適用対象外にし、独立した非競合パスの同期を継続する。結果は競合が残るため`ok: false`とするが、成功した操作数とcheckpointを返す。R2一覧取得不能など対象パスを特定できない全体エラーは変更前に同期全体を中止する
- 取得・書き込みの失敗時は既存ファイルを壊さない
- 初回または状態消失時はDry Runで差分確認してから適用する。両側に存在するファイルは内容一致ならSEED、不一致ならmtime判定または自動mergeを行う
- テストR2バケットと読み取り専用キーを使用し、本番データへ直接Probeしない

### 性能

- Probeは1〜2個の小さなMarkdown、full PULLは実Vaultのファイル数・サイズを別基準として測定する
- T1はショートカット起動からVaultへの直接ファイル置換完了までとし、中央値5秒以内を目標にする
- 同一条件を10回測定し、95パーセンタイル10秒以内を目安にする
- Obsidianが外部変更を認識するまでのT2は別計測とする
- iOS/Python版のR2取得・内容確認は`fetchConcurrency`、R2へのPUSHは`applyConcurrency`でそれぞれ1〜16並列を指定でき、既定値は順に2、1とする。Vault書き込み、MERGE、削除は1並列を維持する
- iOS/Python版のR2リクエストtimeoutは`requestTimeoutSeconds`で1〜300秒を指定でき、既定値は30秒とする
- Node.js版の固定並列数8は変更しない
- 定常時の全件NOOP判定ではファイル内容を再読込せず、走査で取得したmtime/sizeを前回stateと比較する
- `timingsMs`は全体の`scan`に加えて、`scanLocal`、`listRemote`、`decodeRemote`、走査漏れした既存ローカルパスを再解決する`reconcileLocal`を個別に返す
- NOOPパスは実際にファイルへアクセスする分岐まで絶対パス解決を遅延し、定常時の差分判定でファイルシステムへ再アクセスしない
- `timingsMs`は適用前R2再確認の`snapshotCheck`、R2変更の`applyRemote`、state保存の`applyCheckpoint`も個別に返す

## 受入基準

- 1ファイルのPULL後、内容・UTF-8・パス・mtime・次回NOOP判定が一致する
- 日本語、空白、ドットファイル、深い階層を扱える
- 取得途中や置換直後の停止から安全に再開できる
- 認証失敗、通信断、429、5xxで既存ファイルを変更しない
- 現行PC版とiOS版で同じR2データを相互に読める
- 暗号化有効時、固定テストベクトルで復号結果が一致する

## 段階導入

1. R2なしで直接ファイル置換とT1／T2計測
2. テストR2から1ファイルを取得するProbe
3. 全走査・状態管理・Dry Run・チェックポイントを追加（iOS full sync）
4. 暗号化互換と失敗系を検証（継続）
5. 複数ファイル、PUSH、削除、競合処理を必要性に応じて拡張

### Python full sync の実装範囲

- `py/sync.py` は、Shortcuts から a-Shell の Python を呼び出すための依存パッケージなしの薄い実行点とする
- Python実装はCLI/config、暗号、local filesystem、checkpoint、R2、pureな同期計画、mutation適用の責務へ分割し、循環importと無秩序な共通moduleを作らない
- CLI entrypointは引数解析とorchestrationに限定し、同期判定とI/O実装を各責務moduleへ置く
- `mode: "full"` ではVaultを再帰走査し、R2をListObjectsV2で全列挙して、現行PC版のstate形式を使った同期計画を作る
- R2取得・内容確認は`fetchConcurrency`の指定数、R2へのPUSHは`applyConcurrency`の指定数で実行する。Vault書き込み、MERGE、削除は1並列とする。全候補の取得・復号・競合判定を終えてから最初の変更を行う
- `config.json`の`ignoreExtra`はVaultルートからの相対パス（区切りは`/`）へ適用するGitignore風globの配列とする。`foo/bar/**`はVault直下の対象ディレクトリと配下、`**/.env`はVault全階層の`.env`、`.git`のようにスラッシュを含まないパターンは全階層の同名要素に一致する。ローカル走査と復号後のR2一覧へ同じ判定を適用する
- PUSHはrclone-base64のファイル名・内容暗号化とmtime metadata付きPUTを行う。削除は`--allow-delete`指定時だけR2またはVaultへ反映する
- 初回にローカルとリモートの両方にあるファイルは内容を比較し、一致時だけ`SEED`としてstateへ記録する。不一致はmtime判定または自動mergeに従う
- stateがあるファイルはlocalMtimeMs、localSize、localContentHash、baseContentBase64とremoteETagで変更を判定する。PULL対象のlocal変更とremote変更が同時ならmergeまたはmtime判定を行う
- リモート一覧から消えたオブジェクトは、削除許可がない場合は保持し、許可時だけローカル削除またはPUSHで処理する
- PUSH・PULL・merge対象のローカル内容を変更開始前に再検査し、R2一覧も再取得して当初のremote snapshotと比較する。競合が1件でもあれば変更を開始しない
- 成功したPULL・MERGE・削除ごと、およびPUSH batch完了時に、設定ファイル基準で指定した状態ファイルを一時ファイル経由で更新し、次回再開できる checkpoint とする。Vault内にある設定ファイル、状態ファイル、状態更新用一時ファイルは、Vault走査・R2一覧から強制除外して同期しない
- Python版はbasenameが`state.json`のファイルも設定に関係なくVault全階層で強制除外し、ローカル・R2・旧stateのいずれからも同期計画へ入れない
- Python版は`--check-ignore [PATH ...]`で、R2へ接続せずに設定済み除外ルールの判定結果を確認できる。PATH省略時はVaultをローカル走査し、除外対象を`IGNORE`、除外されないローカルファイルを`INCLUDE`として両方とも標準出力へ表示する。通常表示では、ディレクトリ全体の除外だけを配下全体としてまとめ、`**/.env`、個別ファイル指定、`state.json`などのファイル除外は各ファイルパスを表示する。`INCLUDE`は除外対象を含まないサブツリーを可能な限りVaultルート側のフォルダ単位にまとめ、除外対象と混在するフォルダだけ下位へ展開する。件数と集約注記は英語で表示する。`--verbose`指定時は除外ディレクトリ配下も走査して全パスを表示する。`INCLUDE`はR2未照合の同期対象候補であり、PUSH確定を意味しない。PATH指定時は各Vault相対パスを個別判定し、全件除外なら終了コード0、同期対象が1件でもあれば1を返す。この診断ではVault・R2・stateを変更しない
- `--apply` がない実行は取得・検証だけを行い、Vaultと状態を変更しない。結果はShortcutsが受け取れるJSONで標準出力へ出す
- Node版と同じく、Vault・実行モード、local/remote/state件数、action別の計画と対象パス、取得・検証／適用件数、最終集計、競合・エラーを実行中に表示する。action別の対象パスは各20件まで表示し、超過分は省略件数にまとめる。Shortcuts向けJSONを壊さないよう、人向け進捗は標準エラーへ逐次出力し、最終JSONだけを標準出力へ整形して出す。整形JSONは複数行だが、標準のJSONパーサーでそのまま受け取れる
- 最終JSONの`ignoredRemoteObjects`は、除外ルールへ正常一致した`reason: "ignored"`の個別オブジェクトを省略し、総数と省略数を別フィールドで返す。パス復号不能など調査可能な詳細だけを最大20件保持する。人向け最終結果には除外remote objectの総数を1行で表示する
- `NOOP`は変更なし件数として表示するだけで、適用計画・適用前再検証・checkpoint更新・適用進捗には含めない。全件`NOOP`の実行結果は`planned=0`かつ`applied=0`とする
- `SEED`は外部データを変更しないため、複数件のstate更新を一括保存する。PUSHは並列batchの成功分をまとめて1回保存し、一部失敗時も成功分を保存してから以降の非PUSH操作を中止する。PULL・削除・mergeは成功ごとのcheckpointを維持する
- `textMergeBaseMaxBytes`は任意の非負整数とし、指定時はUTF-8テキストかつ指定バイト数以下の内容だけを3-way merge用baseとしてstateへ保存する。対象外ファイルが両側変更された場合は自動上書きせず、衝突コピーで解決する。未指定時は互換のため従来どおり全内容を保存する
- `recheckRemoteBeforeApply`は真偽値とし、既定値は`true`とする。明示的に`false`を指定した場合だけ適用直前のR2再一覧を省略し、警告と結果JSONのフラグで安全確認を省略したことを示す
- Python版の並列取得中にCtrl+Cを受けた場合は、未開始タスクを取り消してworker待機をせず終了する。取得・検証段階ではVault、R2、stateを変更しない
- Python版の並列PUSH中にCtrl+Cを受けた場合は未開始PUTを取り消し、開始済みPUTの終了を待ってから終了コード130で停止する。batch checkpoint前に停止した成功PUTは次回実行で再評価する
- Python版の同期実行は、正規化したVaultパス単位の非待機OSロックをR2接続前に取得し、処理終了まで保持する。同一端末・同一利用者から同じVaultへの別実行が進行中なら、待機せずエラー結果と終了コード1を返し、Vault、R2、stateを変更しない。ロックは正常終了、例外、Ctrl+C、プロセス終了時に解放され、ロック用ファイルはVault外の一時領域へ置く。読み取り専用の`--check-ignore`はロック対象外とする
- Node版および別端末の同期処理はPython版のOSロックへ参加しないため、端末間の排他は保証しない。Python版は既存の適用前R2 snapshot再確認により、計画後から適用前までに別クライアントが行ったremote変更を競合として停止する
- Python版はVault走査名、R2復号パス、stateキー、除外対象パスをUnicode NFCのVault相対パスへ統一する。`unicodeCollisionPolicy`は`error`または`prefer-nfc`とし、既定値は`error`とする。`error`ではNFC正規化後に複数のローカル名、remote object、またはstateキーが同一になる場合に停止する。`prefer-nfc`では一意なNFC表記を同期対象として選び、NFDなどのaliasは削除せず同期対象外にする。一意なNFC表記が存在しない衝突は同設定でも停止する
- `prefer-nfc`で同期対象外にしたUnicode aliasの総数を`unicodeAliasesIgnored`として進捗と結果JSONへ表示する。明示設定はaliasの削除や内容統合を行わない
- Python版はR2一覧の復号後、ローカル走査に存在しない同期対象パスをVault上で直接再解決する。Files Providerの遅延列挙やUnicode表現差により既存ファイルを発見した場合はローカル走査結果へ補完し、新規PULLではなく既存ファイルとして内容比較する。補完件数を進捗と結果JSONへ表示する
- Node版は互換性のため固定8並列を維持し、`fetchConcurrency`、`applyConcurrency`、`requestTimeoutSeconds`は設定形式互換のため受理するが実行時には使用しない
- stateに保存した前回共通内容をbaseとしてUTF-8テキストを3-way mergeする
- 両側変更で3-way mergeが重複変更により衝突した場合、baseがない旧stateの場合、バイナリなどUTF-8でない場合は、衝突コピーで解決する。どちらの内容も失わない
  - 元パスはローカル内容のまま変更せず、R2の元パスへローカル内容をPUSHし、baseをローカル内容で更新する
  - remote内容は同じフォルダの`<stem> (conflict remote YYYY-MM-DD HHmmss).<ext>`へ保存し、通常の新規ファイルとしてR2へPUSHする。日時はremote版mtimeの実行端末ローカル時刻とし、拡張子は元ファイルのものを末尾に維持する。拡張子のないファイルやドットファイルは名前の末尾へ付ける
  - 衝突コピー名がローカル、R2、state、計画中の別衝突コピーのいずれかと重なる場合は` 153000-2`のように連番を付ける。衝突コピー名が除外ルールに一致する場合は自動解決せず、従来どおりそのパスだけを競合としてskipする
  - 解決後の元パスは次回以降NOOPになる。利用者は衝突コピーを見て元ファイルを手で修正し、不要になった衝突コピーを削除する。衝突コピー削除のR2反映は通常の削除と同じく`--allow-delete`を必要とする
  - 衝突コピー解決は`--apply`時だけ実行し、dry-runでは`CONFLICT_COPY`として計画表示する。適用前のローカル内容hash再確認とR2 snapshot再確認の対象に含め、衝突コピー先が計画後に出現した場合は競合として停止する
  - Python版はPUSHが無効な設定では衝突コピー解決を行わず、従来どおり競合としてskipする
- `mode`は必須とし、`files`を使う1〜2ファイル明示モードはPULL専用のProbeとして提供する

### 任意のR2 sidecar manifest

- 任意で、R2の予約オブジェクトへNode/Python共通形式のsidecar manifestを保存できる。manifestは初回state作成時の内容照合を高速化するため、別途指定したmanifest用sync keyによるHMAC-SHA-256 fingerprint、remote key、ETag、平文サイズを記録し、平文のSHA-256や内容自体は記録しない
- manifestがない、JSON/形式/version/algorithm/key/prefixが不正、一覧のkey集合と一致しないなどstale、または個別objectのETagがmanifest記録と異なる場合は、そのobjectについて従来の復号body比較へ安全にフォールバックする。manifest fingerprintが現行ETagと一致するobjectだけはremote body GETなしで内容一致としてSEEDできる。remote-only objectは常にbodyを取得する
- manifest objectは通常の同期対象・削除・stateへ入れない予約objectとし、既存の外部クライアントが同じprefixを一覧しても無視できる。manifestの更新はapply成功後のatomicな単一R2 PUTで行い、dry-runはVault、R2、state、manifestを変更しない。外部クライアントがmanifestを更新した場合も検証に失敗すればbody比較へ戻るため、旧clientと併用できる

### Python版の自己更新

- Python版は`__version__`でセマンティックバージョン`X.Y.Z`を持ち、`--version`で表示できる
- `--self-update`を明示した時だけ、GitHub Releasesの最新リリースから`sync.py`と`r2sync/`を取得して自分自身を置き換える。通常の同期実行では更新確認も通信も行わない。`--self-update`は同期を行わず、`--config`を必要としない
- `--self-update --check`は新版の有無だけを返し、ファイルを変更しない。現在版以上のリリースしかない場合は何もしない
- 配布元の既定は本リポジトリとし、`--update-repo <owner>/<name>`で別リポジトリを指定できる。GitHubへの認証は使わない
- 配布物はリリース添付の`r2sync-python-vX.Y.Z.zip`と`SHA256SUMS`とする。zipのSHA-256が一致し、中身が`sync.py`と`r2sync/*.py`だけで、内部の`__version__`がタグと一致し、全ファイルが構文チェックを通った場合だけ置き換える
- 置き換えは同じディレクトリ内の一時ディレクトリへ展開してから行い、直前の版を`.r2sync-backup/`へ1世代残す。置き換え途中に失敗した場合は元の版へ戻す
- 実行中のスクリプトがGitの作業ツリー内にある場合は、開発用checkoutを壊さないよう自己更新を拒否する
- 結果は同期と同じく標準出力のJSON、進捗は標準エラーへ出す
- リリースは`vX.Y.Z`タグのpushを契機にGitHub Actionsでテスト、タグと`__version__`の一致確認、配布物作成、リリース作成を行う。タグのpushとリリース作成は都度承認が必要な操作とする

## 関連

- 共通設計: [DESIGN.md](DESIGN.md)
- Node.js版設計: [DESIGN_NODE.md](DESIGN_NODE.md)
- Python版設計: [DESIGN_PYTHON.md](DESIGN_PYTHON.md)
- 調査知識: 利用者固有の調査結果は本リポジトリ外で管理する
