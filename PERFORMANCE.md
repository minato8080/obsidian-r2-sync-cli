# Performance notes

## 比較対象

現在のNode.js版とPython版を比較した測定結果です。

| 実装種別 | 対象ソース | 測定日 |
|---|---|---|
| Node.js | `src/` | 2026-09-12 |
| Python | `py/` | 2026-09-12 |

## 測定条件

- Windows上で測定
- Node.js `v24.20.0`
- Python `3.9.13`
- 一時Vault、256ファイル、1ファイル1KiB
- 各処理を5回実行し、中央値を採用
- 実R2への通信は行わない
- 測定項目は、ファイル走査、暗号化済みパスの復号とNOOP差分計画、256ファイル分の内容暗号化・復号

「合算トータル」は、3項目の中央値を合算した値である。Node/Pythonのプロセス起動、テストデータ生成、実R2通信は含まない。

## 結果

単位はmsです。

| 実装種別 | 対象ソース | ファイル走査 | 差分計画 | 暗号化・復号 | 合算トータル |
|---|---|---:|---:|---:|---:|
| Node.js | `src/` | 62.80 | 57.31 | 30.37 | **150.48** |
| Python | `py/` | 14.25 | 4.16 | 3,406.59 | **3,425.00** |

## 比較

| 比較 | ファイル走査 | 差分計画 | 暗号化・復号 | 合算トータル |
|---|---:|---:|---:|---:|
| Python / Node.js | -77.31% | -92.74% | +11,116.33% | **+2,176.06%** |

## 解釈

- Python版はファイル走査と差分計画が高速である。
- Python版は内容暗号化・復号が大幅なボトルネックになっており、合算トータルではNode.js版より遅い。
- この比較はローカル処理の比較であり、R2のネットワーク待ち時間や実際のPUT/GET並列性は評価していない。

## 再測定

ベンチマーク実装は次のファイルにある。

- `tools/benchmark-runtime.mjs`
- `tools/benchmark_runtime.py`
- `tools/benchmark_r2crypt.mjs`

共通条件での実行例は次の通り。

```powershell
node tools/benchmark-runtime.mjs --profile windows --files 256 --bytes 1024 --repeats 5
python tools/benchmark_runtime.py --profile windows --files 256 --bytes 1024 --repeats 5
node tools/benchmark_r2crypt.mjs --files 256 --bytes 16384 --repeats 5
node tools/benchmark_r2crypt.mjs --mode server --files 256 --bytes 16384 --repeats 5
```

## r2cryptバックエンドの測定

同じWindows環境で、256ファイル×16 KiB（合計4 MiB）の内容暗号化・復号を測定した。各サンプルは暗号化・復号を合計512要求、WASM/Rustは1プロセスで実行している。下表のWASM/Rust値はbatch統一前の基準値で、生成済み`dist/r2crypt.wasm`をNode.jsのWASI preview1ランタイムで実行した値であり、a-Shell mini上の性能を意味しない。

| 実装 | 実行方式 | 中央値 |
|---|---|---:|
| Node.js | 既存実装 | 103.74 ms |
| Python | 純Python実装 | 30,594.89 ms |
| Rust helper | 旧server、1プロセス・512要求 | 190.50 ms |
| r2crypt.wasm | Node.js WASI、旧server・1プロセス・512要求 | 62.12 ms |

旧server測定では生成済みWASMは純Python比で約492.7倍、既存Node.js比で約1.67倍高速だった。Rust native helperは純Python比で約160.6倍、Node.js比では約1.84倍遅い。1ファイルごとに起動する方式では同条件で5,743.08 msだったため、複数要求を1プロセスへまとめる方式を採用した。WASMの実機測定は未実施なので、a-Shell miniでの実効性能はこの値から断定しない。

### batch/server比較

`tools/benchmark_r2crypt.mjs`の既定値は`--mode batch`で、`--mode server`を指定すると旧方式も比較できる。同じWindows環境で256ファイル×16 KiB、512要求、各10回を順番に測定した参考値は次の通りだった。

| 方式 | 中央値 |
|---|---:|
| batch | 80.45 ms |
| server | 110.41 ms |

この測定ではbatchが約27%短かったが、プロセス負荷によるばらつきがあるため、方式の優劣を固定値として扱わず、利用端末で再測定する。どちらも1回の測定で1プロセスだけを起動している。

### WASMベンチマークモード

生成したWASMには、a-Shell mini上で標準入力を使わずに暗号コアを測る
`--benchmark`モードを追加した。実行例は次の通り。

```text
wasm ~/Documents/bin/r2crypt.wasm --benchmark --files 256 --bytes 16384 --repeats 5 --warmups 1
```

このモードはファイルごとの内容暗号化・復号を同一プロセス内で測定し、WASM
の起動、Python、R2通信、ファイルI/O、batchプロセスの起動・IPC時間は含めない。
Windows上のNode WASI preview1での基準値は次の通りである。

| 条件 | 暗号化中央値 | 復号中央値 | 合算中央値 | 往復スループット |
|---|---:|---:|---:|---:|
| 256ファイル×16 KiB、5回、warmup 1回 | 27.682 ms | 28.890 ms | **56.572 ms** | **70.707 MiB/s** |

この値はa-Shell mini実機の値ではない。iPhoneで同じコマンドを実行し、出力された
`median_total_ms`を実機値として記録する。
