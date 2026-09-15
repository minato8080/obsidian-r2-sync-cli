#!/bin/sh
set -eu

wasm_root=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
project_root=$(CDPATH= cd -- "$wasm_root/.." && pwd)

cargo build --manifest-path "$wasm_root/Cargo.toml" --release --target wasm32-wasip1
mkdir -p "$project_root/dist"
cp "$wasm_root/target/wasm32-wasip1/release/r2crypt.wasm" "$project_root/dist/r2crypt.wasm"
printf '%s\n' "$project_root/dist/r2crypt.wasm"
