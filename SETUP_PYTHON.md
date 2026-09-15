# Python版セットアップ

## 前提

- Python 3.9以上
- iOSのa-ShellまたはPythonを実行できる環境
- Cloudflare R2またはS3互換ストレージ
- Remotely Saveの`rclone-base64`暗号化パスワード

設定形式と初回実行の共通ルールは[SETUP.md](SETUP.md)を参照する。

## 1. Pythonファイルの配置

`py/sync.py`と`py/r2sync/`を同じ階層で、a-Shellから参照できる場所へ配置する。既定のPythonバックエンドでは外部Python packageは必要ない。

```text
<python-script-path>/
├── sync.py
└── r2sync/
```

## 2. 設定JSONの作成

[`py/config.example.json`](py/config.example.json)をコピーし、利用環境の設定JSONを作成する。設定JSONとstate JSONはVault内または実行スクリプトの配置先に置けるが、同期対象から除外される場所を選ぶ。

```text
<vault-path>/r2-sync-tools/
├── r2-sync-config.json
└── r2-sync-state.json
```

設定JSONへ接続情報、`vaultPath`、`statePath`、`password`、`mode`を記入する。実値設定、state、ログ、認証情報は公開リポジトリへ保存しない。

相対`statePath`は設定JSONのあるディレクトリ基準で解決される。

## 3. Probeの実行

`mode`を`probe`にすると、設定の`files`に指定した1〜2個のファイルだけをPULL対象にできる。

```text
python3 <python-script-path>/sync.py --config <config-path>
python3 <python-script-path>/sync.py --config <config-path> --apply
```

## 4. full syncの実行

`mode`を`full`にするとVault全走査とR2全列挙を行う。最初はdry-runで計画を確認する。

```text
python3 <python-script-path>/sync.py --config <config-path>
```

問題がなければPUSH、PULL、mergeを適用する。

```text
python3 <python-script-path>/sync.py --config <config-path> --apply
```

削除も適用する場合は、内容と対象を確認した後に`--allow-delete`を追加する。

```text
python3 <python-script-path>/sync.py --config <config-path> --apply --allow-delete
```

Shortcutsの「Run a-Shell script」またはa-Shell In Appから上記コマンドを実行する。Shortcutsへ渡す最終結果は標準出力のJSON、人向け進捗は標準エラーに分離される。

## 5. 除外結果の確認（任意）

R2へ接続せず、Vault内の除外判定だけを確認できる。

```powershell
just check-ignore <config-path>
just check-ignore-verbose <config-path>
just check-ignore-path <config-path> <vault-relative-path>
```

`check-ignore-path`は除外対象なら`IGNORE`、同期対象なら`INCLUDE`を表示する。`INCLUDE`はPUSH確定を意味しない。

## 実行時の設定

- `fetchConcurrency`はR2取得・検証の並列数（1〜16）。
- `applyConcurrency`はPUSHの並列数（1〜16）。iPhoneでは1、PCではまず4を推奨する。
- `requestTimeoutSeconds`は1リクエストのtimeout（1〜300秒）。
- PUSHだけが並列化され、Vault書き込み、MERGE、削除は逐次実行される。
- Python版は同一Vaultへの重複実行をロックで拒否する。Node.js版や別端末との排他ではないため、複数クライアントの実行時刻は分ける。
- 並列PUSHの一部が失敗した場合は成功分だけcheckpointし、残りは次回実行で再評価する。
- 実行中の進捗は標準エラー、Shortcutsが受け取る最終JSONは標準出力へ出力される。

Unicode表現差、3-way merge、Ctrl+C時の動作、stateの扱いは[DESIGN_PYTHON.md](DESIGN_PYTHON.md)を参照する。

## 任意のWASM暗号バックエンド

性能を測定してから、設定へ次を追加すると`r2crypt.wasm`を使える。`wasmPath`は設定ファイルからの相対パスとして解決される。

```json
{
  "cryptoBackend": "wasm",
  "wasmPath": "<python-script-path>/r2crypt.wasm",
  "wasmCommand": "wasm3",
  "wasmTimeoutSeconds": 300
}
```

`wasmCommand`はa-Shell miniでは`wasm3`を推奨する。`wasm3`は同梱のネイティブ
WASIインタプリタで、Pythonから呼ぶ場合もWebViewの起動待ちを経由しない。
a-Shellの`wasm`は通常のOS実行ファイルではなくWebView/JITコマンドのため、
明示的に選ぶ場合もPython版はa-Shell公式の`ios_system()`ブリッジで
`wasm ... --batch | dash -c ...`という有限パイプを構成する。WASMをパイプの
左辺（トップレベル）で実行し、右辺の`dash` builtinで出力を一時ファイルへ回収
して完了ファイルを書く。Pythonはそれを期限付きでポーリングし、ブリッジ自体も
別スレッドで呼ぶため、`ios_system()`が戻らない場合は最大5秒で診断エラーを返す。
タイムアウトやShortcut中断時は一時ファイルと共有pending manifestを残し、
次回実行が完了マーカーを確認してから回収するため、別プロセスとの二重起動を防ぐ。
WebView JITが起動できないという明示的なエラーが返った場合だけ、同じパイプ方式で
`wasm3`へ一度フォールバックする。WASIランタイムが`.wasm`を直接起動できる
Windows/Android等では、`wasmCommand`を省略できる。a-Shellで省略した場合も
`wasm3`を選ぶ。

WASMの生成はRust/WASIのビルド環境で行う。

```powershell
rustup target add wasm32-wasip1
wasm\build.ps1
```

生成後は、まず既存のNode/Pythonベクトル、次にa-Shell mini上での直接実行、最後にShortcutsからのPython呼出しを確認する。a-Shell miniで`ios_system`ブリッジを取得できない場合は、`cryptoBackend`を`python`へ戻せば従来の純Python実装へ戻る。WASMバイナリはこのリポジトリの正本ではなく、`wasm/`のソースから生成する。

a-Shell mini用の既知ベクトル受入れは、生成したWASMの自己診断モードで
実行する。`dist/r2crypt.wasm`をiPhoneの`Documents/bin/`へコピーし、次を
a-Shell miniで実行する。

```text
wasm ~/Documents/bin/r2crypt.wasm --self-test
```

`r2crypt.wasm self-test: PASS`が表示された後に、`cryptoBackend`を
`wasm`へ変更し、a-Shell miniでは`wasmCommand`を`wasm3`にしたPython版を
Shortcutsまたはa-Shell In Appから実行する。

Pythonから実際にWASMを呼べるかだけを確認する場合は、R2、Vault、stateへ
アクセスしない次の診断を実行する。`crypto check: PASS`に続いて
`crypto backend: wasm (confirmed; ...)`が出れば、PythonからWASMへの有限batch呼出しと
純Python参照実装との互換処理・往復処理まで成功している。実際の設定
パスワードで検査するため、パスワードを固定値にする必要はない。

```text
python3 ./sync.py --config ./config.json --check-crypto
```

プロセスを強制終了した直後など、完了マーカーが残らず以後の実行が
`previous a-Shell r2crypt command did not report completion`になる場合だけ、
次を明示的に実行して専用一時領域のleaseを解放する。この操作は実行中の
a-Shell WASMを停止せず、次回起動を許可するだけなので、実行中でないことを
確認してから使用する。

```text
python3 ./sync.py --config ./config.json --recover-crypto-lease
```

通常のdry-runでも、進捗と最終JSONに`cryptoBackend`が出る。WASMの場合は
`cryptoSuccessfulRequests`が1以上で、実際にその実行中のWASM要求が成功した
ことを示す。`cryptoBatchInvocations`は有限バッチの起動回数で、Vaultが大きい
場合はサイズ上限により複数回になる。`cryptoBackend: "wasm"`だけで要求数が0の
場合は、暗号対象が無かったため経路未実行である。

暗号処理だけの実機性能を測る場合は、次を実行する。表示された
`median_total_ms`と`roundtrip_throughput_mib_s`を`PERFORMANCE.md`の同一条件と
比較する。

```text
wasm ~/Documents/bin/r2crypt.wasm --benchmark --files 256 --bytes 16384 --repeats 5 --warmups 1
```
