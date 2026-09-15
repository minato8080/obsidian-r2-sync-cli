# r2crypt.wasm

`r2crypt.wasm` is a WASI command that accelerates the cryptographic part of the
Python implementation. It does not access R2, read a Vault, derive passwords,
or update checkpoint state. The canonical source is this directory; the `.wasm`
file is a generated release artifact.

## Build

Install Rust and the WASI target on a build machine, then run one of:

```powershell
rustup target add wasm32-wasip1
wasm\build.ps1
```

```sh
rustup target add wasm32-wasip1
./wasm/build.sh
```

The output is `dist/r2crypt.wasm`. This checkout does not require a prebuilt
binary and the binary is intentionally not used by default until the a-Shell
mini acceptance test is complete.

## Protocol

Without options, the command reads exactly one request from stdin and writes
exactly one result to stdout. `--batch` reads a finite sequence of framed
requests until stdin reaches EOF, writes one response for each request in the
same order, and exits. This is the normal mode used by the Python adapter and
matches a-Shell's finite-pipe execution model. Errors are written to stderr
only for process/protocol failures; an individual batch operation returns an
error response without discarding the other frames. `--server` remains
available for streaming hosts that keep stdin open, but is not used by the
Python adapter. Each frame has a little-endian `u32` request length followed by
the request below. Each response has a little-endian `u32` response length, one
status byte (`0` for success, `1` for an error), and either the result bytes or
an UTF-8 error message. The request itself is a fixed 110-byte header followed
by a payload:

| Offset | Size | Field |
|---:|---:|---|
| 0 | 4 | ASCII `R2C1` |
| 4 | 1 | Protocol version, currently `1` |
| 5 | 1 | Operation |
| 6 | 32 | `dataKey` |
| 38 | 32 | `nameKey` |
| 70 | 16 | `nameTweak` |
| 86 | 24 | Content nonce |
| 110 | ... | Operation payload |

Operation values are:

| Value | Operation | Input payload | Output |
|---:|---|---|---|
| 1 | content encrypt | plaintext bytes | complete `RCLONE\0\0` encrypted file |
| 2 | content decrypt | complete encrypted file | plaintext bytes |
| 3 | path encrypt | UTF-8 slash-separated path | UTF-8 encrypted path |
| 4 | path decrypt | UTF-8 slash-separated encrypted path | UTF-8 plaintext path |

The content operations use XSalsa20-Poly1305 with tag-first blocks and a
64 KiB plaintext block size. The nonce in the request is the first file nonce;
the encrypt operation increments it as a little-endian 24-byte integer between
blocks. The path operations use AES-256-EME, PKCS#7 padding, and URL-safe
unpadded Base64 per the existing Python implementation.

All key fields are raw bytes, not hex or Base64. The protocol avoids putting
passwords and derived keys in process arguments. The initial implementation is
whole-buffer, matching the existing Node/Python APIs; the caller must impose a
file-size limit appropriate for the host. Individual requests are limited to
128 MiB by the helper. Batch input is also bounded and the Python adapter
splits larger syncs into finite batches.

## Production status

> [!warning]
> This WASM/a-Shell integration is an experimental checkpoint, not a
> production-ready iOS backend. Direct `wasm --self-test` and the standalone
> benchmark have passed on a-Shell mini, but the Python-to-`ios_system()` bridge
> has reproduced both an interpreter-start failure and a hang. Do not use
> `cryptoBackend: "wasm"` for production a-Shell synchronization. Use the
> pure-Python backend until an external batch runner is implemented and
> accepted on the real device.

The source and protocol are the crypto-backend implementation. The iOS/Python
feature is production-ready only after the generated binary is tested on a
real a-Shell mini device, invoked from the selected Python execution path, and
validated against the existing Node/Python vectors and fallback behavior.

## a-Shell mini acceptance

Copy `dist/r2crypt.wasm` to the iPhone and put it in `~/Documents/bin/`. Run
the self-test directly from a-Shell mini; it does not wait for stdin and does
not require `sh` or Python to launch another process:

```text
wasm ~/Documents/bin/r2crypt.wasm --self-test
```

The self-test checks the existing content and path compatibility vectors, the
protocol path roundtrip, multi-block content, and authentication failure
detection. It prints `r2crypt.wasm self-test: PASS` only when all checks pass.

When the Python adapter is used on a-Shell mini, set `wasmCommand` to `wasm3`.
This bundled native interpreter is the safe choice for a Python caller. a-Shell's
`wasm` is an `ios_system` WebView/JIT command rather than an OS executable, so
the adapter calls the official `ios_system()` bridge as a finite
`wasm ... --batch | dash -c ...` pipeline when that runtime is explicitly
selected. The WASM command stays on the top-level left side; the right side
drains stdout to temporary files and writes a unique completion file. Python
polls that file with a deadline, while the bridge itself runs on a daemon thread
so a WebView launch that never returns is reported after at most five seconds.
If the WebView-backed JIT reports that its interpreter is unavailable, the
adapter retries once with a-Shell mini's bundled `wasm3` command through the
same pipeline; the selected runtime is shown in the crypto status line. After
a timeout, cancellation, or interpreter exit, a shared pending manifest
prevents another Python process from launching a second command; the next
completed run reaps the files. This waits for the detached a-Shell command
without requiring an external `sh`, `fork`, or an OS subprocess. Without
`wasmCommand`, a-Shell mini selects `wasm3`; on other hosts the adapter attempts
to execute the `.wasm` path directly through a WASI runner.

To verify the Python-to-WASM pipe without contacting R2 or changing the Vault,
run `python3 ./sync.py --config ./config.json --check-crypto`. A successful
run prints `crypto backend: wasm (confirmed; ...)` and the JSON result includes
`cryptoSuccessfulRequests`.

If the Python process was force-killed before a completion marker could be
written, an explicit recovery is available:
`python3 ./sync.py --config ./config.json --recover-crypto-lease`. Confirm that
the detached a-Shell command is no longer running first; recovery releases only
the private temporary lease and does not kill a-Shell's root session.

For a repeatable content-crypto benchmark, run the following on the device:

```text
wasm ~/Documents/bin/r2crypt.wasm --benchmark --files 256 --bytes 16384 --repeats 5 --warmups 1
```

The benchmark reports separate encryption/decryption medians and the combined
roundtrip throughput. It measures the WASM crypto core in one process and does
not include Python startup, R2 I/O, or the a-Shell command launch. `--bench` is
accepted as a short alias for `--benchmark`; the total input is limited to
128 MiB per run.
