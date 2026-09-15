$ErrorActionPreference = "Stop"

$wasmRoot = Split-Path -Parent $MyInvocation.MyCommand.Path
$projectRoot = Split-Path -Parent $wasmRoot
$target = Join-Path $wasmRoot "target\wasm32-wasip1\release\r2crypt.wasm"
$dist = Join-Path $projectRoot "dist"

cargo build --manifest-path (Join-Path $wasmRoot "Cargo.toml") --release --target wasm32-wasip1
New-Item -ItemType Directory -Force $dist | Out-Null
Copy-Item -LiteralPath $target -Destination (Join-Path $dist "r2crypt.wasm") -Force
Write-Output (Join-Path $dist "r2crypt.wasm")
