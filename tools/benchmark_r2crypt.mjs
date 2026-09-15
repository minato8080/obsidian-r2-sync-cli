import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { WASI } from "node:wasi";
import { Cipher } from "@fyears/rclone-crypt";

const FILE_MAGIC = Buffer.from("RCLONE\0\0");
const KEY = Buffer.alloc(32, 0x42);
const NAME_KEY = Buffer.alloc(32, 0x23);
const NAME_TWEAK = Buffer.alloc(16, 0x11);

function option(name, fallback) {
  const index = process.argv.indexOf(`--${name}`);
  return index >= 0 ? Number(process.argv[index + 1]) : fallback;
}

function textOption(name, fallback) {
  const index = process.argv.indexOf(`--${name}`);
  return index >= 0 ? process.argv[index + 1] : fallback;
}

const wasmFlag = process.argv.indexOf("--wasm");
const wasmPath = path.resolve(wasmFlag >= 0 ? process.argv[wasmFlag + 1] : "dist/r2crypt.wasm");
const files = option("files", 256);
const bytesPerFile = option("bytes", 16 * 1024);
const repeats = option("repeats", 5);
const mode = textOption("mode", "batch");

if (![files, bytesPerFile, repeats].every((value) => Number.isInteger(value) && value > 0)) {
  throw new Error("files, bytes, and repeats must be positive integers");
}
if (!['batch', 'server'].includes(mode)) throw new Error("mode must be batch or server");

const nonceFor = (file) => {
  const nonce = Buffer.alloc(24, 0x17);
  nonce[0] = file & 0xff;
  nonce[1] = (file >> 8) & 0xff;
  return nonce;
};

const request = (operation, nonce, payload) => Buffer.concat([
  Buffer.from("R2C1"), Buffer.from([1, operation]), KEY, NAME_KEY, NAME_TWEAK, nonce, payload,
]);

const frame = (payload) => {
  const length = Buffer.alloc(4);
  length.writeUInt32LE(payload.length, 0);
  return Buffer.concat([length, payload]);
};

const reference = new Cipher("base64");
reference.updateInternalKey(new Uint8Array(KEY), new Uint8Array(NAME_KEY), new Uint8Array(NAME_TWEAK));
const plainTexts = [];
const encryptedTexts = [];
const frames = [];
for (let file = 0; file < files; file += 1) {
  const plain = Buffer.alloc(bytesPerFile);
  for (let index = 0; index < plain.length; index += 1) plain[index] = (index * 17 + file) % 251;
  const nonce = nonceFor(file);
  const encrypted = Buffer.from(await reference.encryptData(plain, new Uint8Array(nonce)));
  plainTexts.push(plain);
  encryptedTexts.push(encrypted);
  frames.push(frame(request(1, nonce, plain)));
  frames.push(frame(request(2, nonce, encrypted)));
}
const input = Buffer.concat(frames);
const moduleBytes = fs.readFileSync(wasmPath);

function runWasi() {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "r2crypt-wasi-benchmark-"));
  const inputPath = path.join(root, "in");
  const outputPath = path.join(root, "out");
  const errorPath = path.join(root, "err");
  fs.writeFileSync(inputPath, input);
  const inputFd = fs.openSync(inputPath, "r");
  const outputFd = fs.openSync(outputPath, "w");
  const errorFd = fs.openSync(errorPath, "w");
  const started = process.hrtime.bigint();
  try {
    const wasi = new WASI({
      version: "preview1",
      args: ["r2crypt.wasm", `--${mode}`],
      stdin: inputFd,
      stdout: outputFd,
      stderr: errorFd,
      returnOnExit: true,
    });
    const instance = new WebAssembly.Instance(new WebAssembly.Module(moduleBytes), wasi.getImportObject());
    wasi.start(instance);
    return { elapsedMs: Number(process.hrtime.bigint() - started) / 1e6, output: fs.readFileSync(outputPath) };
  } finally {
    fs.closeSync(inputFd);
    fs.closeSync(outputFd);
    fs.closeSync(errorFd);
    fs.rmSync(root, { recursive: true, force: true });
  }
}

function verify(output) {
  let offset = 0;
  let responseIndex = 0;
  while (offset < output.length) {
    if (offset + 4 > output.length) throw new Error("truncated response length");
    const length = output.readUInt32LE(offset);
    offset += 4;
    if (length < 1 || offset + length > output.length) throw new Error("truncated response");
    const response = output.subarray(offset, offset + length);
    offset += length;
    if (response[0] !== 0) throw new Error(`WASM operation ${responseIndex} failed`);
    const value = response.subarray(1);
    const file = Math.floor(responseIndex / 2);
    if (responseIndex % 2 === 0 && !value.equals(encryptedTexts[file])) throw new Error("encrypt mismatch");
    if (responseIndex % 2 === 1 && !value.equals(plainTexts[file])) throw new Error("decrypt mismatch");
    responseIndex += 1;
  }
  if (responseIndex !== files * 2) throw new Error(`expected ${files * 2} responses, got ${responseIndex}`);
}

const samples = [];
for (let repeat = 0; repeat < repeats; repeat += 1) {
  const result = runWasi();
  verify(result.output);
  samples.push(result.elapsedMs);
}
const sorted = [...samples].sort((left, right) => left - right);
const medianMs = sorted[Math.floor(sorted.length / 2)];
console.log(JSON.stringify({
  runtime: "Node WASI",
  wasm: wasmPath,
  wasmBytes: moduleBytes.length,
  files,
  bytesPerFile,
  totalPlainBytes: files * bytesPerFile,
  requests: files * 2,
  processInvocationsPerSample: 1,
  mode,
  samplesMs: samples.map((value) => Number(value.toFixed(2))),
  medianMs: Number(medianMs.toFixed(2)),
}));
