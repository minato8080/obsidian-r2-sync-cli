# Python版 設計書

## 役割と実行環境

iOS Shortcutsからa-Shell `In App`のPythonを起動し、VaultとR2を同期する。CPython標準ライブラリだけで動作し、外部packageを必要としない。Probeは明示した1〜2ファイルのPULL、full modeはVault/R2全走査による双方向同期を行う。

共有する外部形式と安全原則は[DESIGN.md](DESIGN.md)を参照する。

## ソース構成

```text
py/
├── sync.py                 # 薄いCLI entrypoint
├── config.example.json     # placeholderだけの設定例
└── r2sync/
    ├── __init__.py         # package共有例外
    ├── cli.py              # CLI解析、表示、依存の組立て
    ├── config.py           # JSON設定の読込・検証・パス解決
    ├── crypto.py           # rclone-base64名前/内容暗号
    ├── local.py            # path安全性、ignore、Vault走査、atomic replace、run lock
    ├── checkpoint.py       # state読書き、merge base管理
    ├── manifest.py         # sidecar manifestのHMAC fingerprint
    ├── remote.py           # SigV4 R2 client、remote一覧正規化、並列read
    ├── planner.py          # pureなaction分類と3-way text merge
    ├── executor.py         # Probe/full orchestration、再検証、適用
    └── selfupdate.py       # GitHub Releasesからの自己更新

tools/
└── build_python_release.py # リリース用zipとSHA256SUMSの作成

tests/python/
├── support.py
├── test_cli.py
├── test_crypto.py
├── test_local.py
├── test_selfupdate.py
└── test_sync.py
```

`python py/sync.py ...`をrepository上の実行形式とする。配布時も`sync.py`と`r2sync/`を同じ階層へ配置する。

## 依存方向

```text
sync.py → cli
cli → config, crypto, local, remote, executor
executor → local, checkpoint, remote, planner
remote → local（path正規化とignore判定）
checkpoint → local（path正規化）
planner → 標準ライブラリのみ
cli → selfupdate → 標準ライブラリのみ
```

`planner`はfilesystem、checkpoint、HTTPへ依存させない。`local`と`checkpoint`もR2へ依存させない。共有例外はpackage rootで定義し、下位module間の循環を避ける。

## 設定とCLI

設定JSONのkey、default、validationは既存形式を維持する。主要項目は`vaultPath`、`statePath`、R2接続情報、`password`、`mode`、`remotePrefix`、`files`、`ignoreExtra`、`fetchConcurrency`、`applyConcurrency`、`requestTimeoutSeconds`、`unicodeCollisionPolicy`、`textMergeBaseMaxBytes`、`recheckRemoteBeforeApply`、`conflictResolution`である。

`conflictResolution`は`merge`（既定）、`local`、`remote`のいずれかとする。full同期では`merge`が3-way merge、`local`がVault側のPUSH、`remote`がR2側のPULLを選ぶ。CLIの`--conflict-resolution`は設定値を上書きする。R2一覧の構造的な競合はこの方針では解消しない。

`mode`は必須とし、`full`または`probe`を指定する。相対`statePath`は設定JSONのdirectoryだけを基準とする。

CLI optionは`--apply`、`--allow-delete`、`--check-ignore`、`--verbose`、`--conflict-resolution`、`--version`、`--self-update`、`--check`、`--update-repo`とする。`--config`は同期と除外判定で必須とし、`--version`と`--self-update`では不要とする。stdoutは最終JSON専用、進捗はstderrへ逐次flushする。

## 暗号化とR2

標準ライブラリでscrypt、AES-EME filename encryption、XSalsa20-Poly1305 content encryptionを実装する。AES key schedule、S-box、GF table、filename変換はbounded cacheで再利用する。

R2 accessはAWS SigV4で署名し、GET、PUT、DELETE、ListObjectsV2 paginationを提供する。request timeoutは`requestTimeoutSeconds`、read-only取得並列数は`fetchConcurrency`を使う。PUSHのPUT並列数は`applyConcurrency`を使い、Vault書込み、MERGE、DELETEは逐次実行する。

## パス、Unicode、除外

論理パスはUnicode NFCのVault相対POSIX pathへ統一し、absolute path、空要素、`.`、`..`を拒否する。実ファイル参照は完全一致を優先し、存在しない要素だけNFC同値名を探索する。Vault外へ解決されるpathは拒否する。

`unicodeCollisionPolicy=error`では、NFC正規化後にlocal、remote、stateの複数候補が同名になる場合に停止する。`prefer-nfc`では正規化前からNFCそのものの候補が一意な場合だけ採用し、aliasは変更・削除しない。除外数は`unicodeAliasesIgnored`へ記録する。

既定除外は`.git/`、`node_modules/`、`.DS_Store`、`Thumbs.db`と、basenameが`state.json`のファイルである。設定JSON、checkpoint、checkpoint更新用temp fileも強制保護する。`ignoreExtra`はVault root基準のgitignore風globで、local scan、復号後remote一覧、旧checkpointのfilterへ同じmatcherを使う。

`--check-ignore [PATH ...]`はR2 client生成前に終了し、Vault/R2/checkpointを変更しない。PATH省略ではIGNORE/INCLUDEを列挙し、通常表示は安全に集約、`--verbose`は全pathを表示する。

remote一覧の復号後、scan結果にないremote pathをVault上で直接再解決する。Files Providerの遅延列挙やUnicode表現差で見つかったregular fileはlocal mapへ補完し、`reconciledLocalFiles`へ記録する。

## checkpoint

JSON形式は`{"version": 1, "updatedAt": ..., "entries": ...}`を維持する。保存はstateと同じdirectoryのtemp fileへwrite/fsyncし、`os.replace`後に可能ならdirectoryもfsyncする。

entryは共有fieldに加え、3-way merge用の`baseContentBase64`を持てる。`textMergeBaseMaxBytes`指定時は上限以下のUTF-8だけを保存し、既存の対象外baseは成功したapply時に除去する。未指定時は従来互換のため制限しない。

## 同期計画

基本action tableはNode.js版と同じだが、Python full modeは両側変更でmergeが有効なとき、checkpoint baseを使ったUTF-8 line単位3-way mergeを先に試す。非重複変更はMERGE、重複変更、binary、baseなしは`CONFLICT_COPY`とする。`CONFLICT_COPY`はremote内容を衝突コピー名で保存し、元パスはローカル内容を正としてPUSHする。衝突コピー名が除外対象の場合とPUSH無効時だけconflictとして対象パスをactionから除外する。他パスのactionは適用し、未解決競合がある場合の最終結果は`ok=false`とする。

計画処理は次の段階に分ける。

1. local scan、remote list、checkpoint load
2. pureな存在/mtime/size/ETag比較でactionまたは内容取得candidateを分類
3. candidateだけを並列GET・復号し、内容一致、mtime、3-way mergeで最終actionへ解決
4. local全対象を内容hashで再検証
5. remote snapshotを再listして計画時identityと比較
6. PUSHを設定並列数で適用して成功分を一括checkpoint
7. その他のmutationを1件ずつ適用し、再開境界ごとにcheckpoint

NOOPは`unchanged`だけへ集計し、適用対象、事前再検証、checkpoint、適用進捗から除外する。SEEDは外部mutationを伴わないためmemory上でまとめ、次のcheckpointまたはloop終了時に保存する。

## mutationと失敗時の境界

- dry-runは取得・検証まで行えるが、Vault、R2、checkpointを変更しない。
- 全candidateの取得・復号・競合判定を完了してから最初のmutationを行う。
- 計画時のmerge競合、適用前local再検証、remote snapshot再確認で競合したパスはactionから除外し、相互に独立した他パスを適用する。対象パスを特定できない全体エラーはmutation前に中止する。
- PULLは同一directoryのtemp fileをfsyncし、mtimeを設定してから`os.replace`する。
- PUSHはbatch内の全future確定後、成功分を1回のcheckpointへ保存する。一部失敗時も成功分を保存し、以降の非PUSH操作は行わない。強制終了でbatch checkpoint前に停止した場合は、次回実行でremoteとの差分を再評価する。
- DELETE_REMOTEはR2成功後、PULL/DELETE_LOCALはlocal成功後にcheckpointする。
- MERGEはlocalをatomic replaceしてからR2へPUTする。PUT失敗時はcheckpointせず、次回に変更済みlocalを再計画する。
- CONFLICT_COPYは、衝突コピーをlocalへatomic writeし、R2へPUTしてcheckpointしてから、元パスのlocal内容をR2へPUTしてcheckpointする。途中失敗時は衝突コピーだけが残り、次回は元パスを再計画する。適用前検証では元パスの内容hashと衝突コピー先の不在を確認する。
- delete actionは計画されても`--allow-delete`なしではskipし、対象を変更しない。
- 適用途中の失敗では、それ以前に成功した操作、または成功したPUSH batchのcheckpointを保持して再開可能にする。
- `recheckRemoteBeforeApply=false`の明示時だけremote snapshot再確認を省略し、stderr警告と結果flagへ記録する。

## 同時実行と中断

正規化したVault絶対pathのSHA-256から一時領域のlock file名を作り、非待機OS lockを取得する。Windowsは`msvcrt.locking`、Unix/iOSは`fcntl.flock`を使う。lock競合時はR2 client生成前に終了し、`--check-ignore`はlock対象外とする。

並列取得中のCtrl+Cでは未開始futureをcancelし、worker終了待ちをせずCLIを終了する。この段階はmutation前なのでVault、R2、checkpointは変更済みにならない。

並列PUSH中のCtrl+Cでは未開始futureをcancelするが、開始済みPUTはprocess lockを保持したまま終了を待つ。batch結果のcheckpoint前に終了した場合はstateがremoteより古い可能性があるため、次回のfull scanで内容とremote identityを再評価する。

## 進捗と計測

Vault/mode、local/remote/state件数、action別計画、取得・適用進捗、最終集計をstderrへ出す。action pathはtypeごとに20件まで表示する。最終JSONだけをstdoutへ出す。

`timingsMs`は`scanLocal`、`listRemote`、`decodeRemote`、`reconcileLocal`、`conflictCheck`、`fetchValidate`、`snapshotCheck`、`applyRemote`、`applyCheckpoint`、`total`を必要に応じて返す。

内部結果の`ignoredRemoteObjects`は診断用に保持するが、stdout用copyではroutine ignore detailを省略し、総数・省略数と、復号不能など先頭20件の詳細だけを返す。

## テスト

Pythonテストは実R2へ接続せず、fake remoteと一時Vaultを使う。最低限、pure plannerのPUSH/PULL/MERGE/DELETE分類、dry-runの非mutation、delete guard、checkpoint保護、Unicode衝突、暗号vector、SigV4/List XML、atomic replace、fetch失敗時の非mutation、CLI stdout/stderr分離を確認する。

```powershell
python -m unittest discover -s tests/python -t .
```

## 配置例

公開リポジトリにはplaceholderだけの`py/config.example.json`を置く。利用者は`py/sync.py`と`py/r2sync/`をa-Shellの実行領域へ配置し、Shortcuts bookmarkから参照する。実値設定とcheckpointは利用者側で管理し、同期対象から保護する。

```text
<python-script-path>/
├── sync.py
└── r2sync/

<vault-path>/r2-sync-tools/
├── r2-sync-config.json
└── r2-sync-state.json
```

### sidecar manifest

任意の`manifestObjectKey`（remote prefix相対）と独立した`manifestKey`を指定すると、R2の予約objectへNode版と共通のHMAC-SHA-256 sidecar manifestを保存する。manifestは現行一覧とのkey集合、prefix、ETagを検証し、fingerprint一致のlocal/remote候補だけGETなしでSEEDする。remote-only、欠落・不正・stale・ETag不一致はbody取得へ戻る。apply成功後だけ単一PUTし、dry-runではmanifestを変更しない。

## 自己更新とリリース

`selfupdate.py`は`r2sync/`の親ディレクトリを配置先とし、そこに`sync.py`と`r2sync/__init__.py`がない場合や、親方向に`.git`がある場合は拒否する。

1. `https://api.github.com/repos/<owner>/<name>/releases/latest`を認証なしで取得し、タグ`vX.Y.Z`を現在の`__version__`と数値比較する
2. 新版がない、または`--check`の場合はここで終了する
3. 添付の`SHA256SUMS`と`r2sync-python-vX.Y.Z.zip`を、`https://github.com/<owner>/<name>/releases/download/`配下のURLからだけ取得する
4. zipのSHA-256、サイズ上限、entry名（`sync.py`と`r2sync/<識別子>.py`のみ）、必須file、内部`__version__`とタグの一致を確認する
5. 配置先直下の一時ディレクトリへ展開し、全fileを`compile()`で構文確認する（実行はしない）
6. 旧`.r2sync-backup/`を消し、現行の`sync.py`と`r2sync/`を`.r2sync-backup/`へ`os.replace`で移してから、新版を`os.replace`で配置する。途中の例外では移動済みのものを戻す。一時ディレクトリは成否にかかわらず削除する

リリースは`tools/build_python_release.py`がタグと`__version__`の一致を確認し、固定timestampのzipと`SHA256SUMS`を作る。`.github/workflows/release-python.yml`は`v*.*.*`タグのpushで`npm test`、配布物作成、`gh release create`を行う。

## 関連

- [SETUP_PYTHON.md](SETUP_PYTHON.md)
- [DESIGN.md](DESIGN.md)
- [REQUIREMENTS.md](REQUIREMENTS.md)
