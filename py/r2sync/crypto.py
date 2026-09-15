"""Remotely Save compatible filename and content encryption."""

from __future__ import annotations

import base64
import contextlib
import functools
import hashlib
import hmac
import json
import os
from pathlib import Path
import secrets
import stat
import struct
import subprocess
import sys
import tempfile
import time
import threading

from . import PullError


DEFAULT_SALT = bytes.fromhex("a80df43a8fbd0308a7cab83e581f86b1")
MAGIC = b"RCLONE\x00\x00"
BLOCK_DATA_SIZE = 64 * 1024
BLOCK_TAG_SIZE = 16
HEADER_SIZE = len(MAGIC) + 24

WASM_PROTOCOL_MAGIC = b"R2C1"
WASM_PROTOCOL_VERSION = 1
WASM_HEADER_SIZE = 110
WASM_OP_CONTENT_ENCRYPT = 1
WASM_OP_CONTENT_DECRYPT = 2
WASM_OP_PATH_ENCRYPT = 3
WASM_OP_PATH_DECRYPT = 4
WASM_MAX_REQUEST_SIZE = 128 * 1024 * 1024
WASM_MAX_BATCH_INPUT_SIZE = WASM_MAX_REQUEST_SIZE + WASM_HEADER_SIZE + 4
WASM_OPERATION_NAMES = {
    WASM_OP_CONTENT_ENCRYPT: "contentEncrypt",
    WASM_OP_CONTENT_DECRYPT: "contentDecrypt",
    WASM_OP_PATH_ENCRYPT: "pathEncrypt",
    WASM_OP_PATH_DECRYPT: "pathDecrypt",
}


def _running_in_ashell() -> bool:
    """Return whether this Python interpreter is hosted by a-Shell."""
    app_name = os.environ.get("APPNAME", "").lower()
    return (
        os.environ.get("TERM_PROGRAM") == "a-Shell"
        or app_name.startswith("a-shell")
        or sys.platform in ("ios", "ios-simulator")
    )


def _gf_mul(a: int, b: int) -> int:
    out = 0
    for _ in range(8):
        if b & 1:
            out ^= a
        a = ((a << 1) ^ 0x11B) if a & 0x80 else a << 1
        b >>= 1
    return out & 0xFF


def _rotl8(value: int, count: int) -> int:
    return ((value << count) | (value >> (8 - count))) & 0xFF


def _make_sbox() -> tuple[int, ...]:
    values = []
    for x in range(256):
        inverse = 0
        if x:
            inverse = 1
            exponent = 254
            base = x
            while exponent:
                if exponent & 1:
                    inverse = _gf_mul(inverse, base)
                base = _gf_mul(base, base)
                exponent >>= 1
        values.append(
            inverse
            ^ _rotl8(inverse, 1)
            ^ _rotl8(inverse, 2)
            ^ _rotl8(inverse, 3)
            ^ _rotl8(inverse, 4)
            ^ 0x63
        )
    return tuple(values)


SBOX = _make_sbox()
INV_SBOX = tuple(SBOX.index(value) for value in range(256))
GF_MUL_2 = tuple(_gf_mul(value, 2) for value in range(256))
GF_MUL_3 = tuple(_gf_mul(value, 3) for value in range(256))
GF_MUL_9 = tuple(_gf_mul(value, 9) for value in range(256))
GF_MUL_11 = tuple(_gf_mul(value, 11) for value in range(256))
GF_MUL_13 = tuple(_gf_mul(value, 13) for value in range(256))
GF_MUL_14 = tuple(_gf_mul(value, 14) for value in range(256))


@functools.lru_cache(maxsize=8)
def _aes_round_keys(key: bytes) -> tuple[bytes, ...]:
    if len(key) not in (16, 24, 32):
        raise PullError("AES key length is invalid")
    nk = len(key) // 4
    rounds = nk + 6
    words = [list(key[i : i + 4]) for i in range(0, len(key), 4)]
    rcon = 1
    for i in range(nk, 4 * (rounds + 1)):
        word = words[i - 1][:]
        if i % nk == 0:
            word = word[1:] + word[:1]
            word = [SBOX[x] for x in word]
            word[0] ^= rcon
            rcon = _gf_mul(rcon, 2)
        elif nk > 6 and i % nk == 4:
            word = [SBOX[x] for x in word]
        words.append([a ^ b for a, b in zip(words[i - nk], word)])
    return tuple(bytes(sum(words[i : i + 4], [])) for i in range(0, len(words), 4))


def _add_key(state: list[int], key: bytes) -> None:
    for i, value in enumerate(key):
        state[i] ^= value


def _sub_bytes(state: list[int], inverse: bool = False) -> None:
    table = INV_SBOX if inverse else SBOX
    for i, value in enumerate(state):
        state[i] = table[value]


def _shift_rows(state: list[int], inverse: bool = False) -> None:
    old = state[:]
    for row in range(4):
        for col in range(4):
            source_col = (col + row if not inverse else col - row) % 4
            state[4 * col + row] = old[4 * source_col + row]


def _mix_columns(state: list[int], inverse: bool = False) -> None:
    for col in range(4):
        i = 4 * col
        a0, a1, a2, a3 = state[i : i + 4]
        if inverse:
            state[i : i + 4] = [
                GF_MUL_14[a0] ^ GF_MUL_11[a1] ^ GF_MUL_13[a2] ^ GF_MUL_9[a3],
                GF_MUL_9[a0] ^ GF_MUL_14[a1] ^ GF_MUL_11[a2] ^ GF_MUL_13[a3],
                GF_MUL_13[a0] ^ GF_MUL_9[a1] ^ GF_MUL_14[a2] ^ GF_MUL_11[a3],
                GF_MUL_11[a0] ^ GF_MUL_13[a1] ^ GF_MUL_9[a2] ^ GF_MUL_14[a3],
            ]
        else:
            state[i : i + 4] = [
                GF_MUL_2[a0] ^ GF_MUL_3[a1] ^ a2 ^ a3,
                a0 ^ GF_MUL_2[a1] ^ GF_MUL_3[a2] ^ a3,
                a0 ^ a1 ^ GF_MUL_2[a2] ^ GF_MUL_3[a3],
                GF_MUL_3[a0] ^ a1 ^ a2 ^ GF_MUL_2[a3],
            ]


def _aes_block(block: bytes, key: bytes, decrypt: bool = False) -> bytes:
    if len(block) != 16:
        raise PullError("AES input must be one block")
    keys = _aes_round_keys(key)
    state = list(block)
    if not decrypt:
        _add_key(state, keys[0])
        for round_key in keys[1:-1]:
            _sub_bytes(state)
            _shift_rows(state)
            _mix_columns(state)
            _add_key(state, round_key)
        _sub_bytes(state)
        _shift_rows(state)
        _add_key(state, keys[-1])
    else:
        _add_key(state, keys[-1])
        for round_key in reversed(keys[1:-1]):
            _shift_rows(state, inverse=True)
            _sub_bytes(state, inverse=True)
            _add_key(state, round_key)
            _mix_columns(state, inverse=True)
        _shift_rows(state, inverse=True)
        _sub_bytes(state, inverse=True)
        _add_key(state, keys[0])
    return bytes(state)


def _double_block(value: bytes) -> bytes:
    out = bytearray(16)
    carry = 0
    for i, current in enumerate(value):
        out[i] = ((current << 1) & 0xFF) | carry
        carry = 1 if current & 0x80 else 0
    out[0] ^= 0x87 if carry else 0
    return bytes(out)


def _eme_transform(data: bytes, tweak: bytes, key: bytes, decrypt: bool) -> bytes:
    if len(tweak) != 16 or not data or len(data) % 16:
        raise PullError("invalid EME input")
    blocks = [data[i : i + 16] for i in range(0, len(data), 16)]
    l_table = []
    current = _double_block(_aes_block(b"\x00" * 16, key))
    for _ in blocks:
        l_table.append(current)
        current = _double_block(current)
    transformed = []
    for block, l_value in zip(blocks, l_table):
        mixed = bytes(a ^ b for a, b in zip(block, l_value))
        transformed.append(_aes_block(mixed, key, decrypt))
    mp = bytearray(tweak)
    for block in transformed:
        for i, value in enumerate(block):
            mp[i] ^= value
    mc = _aes_block(bytes(mp), key, decrypt)
    mask = bytes(a ^ b for a, b in zip(mp, mc))
    for i in range(1, len(transformed)):
        mask = _double_block(mask)
        transformed[i] = bytes(a ^ b for a, b in zip(transformed[i], mask))
    first = bytearray(mc)
    for i, value in enumerate(tweak):
        first[i] ^= value
    for block in transformed[1:]:
        for i, value in enumerate(block):
            first[i] ^= value
    transformed[0] = bytes(first)
    return b"".join(
        bytes(a ^ b for a, b in zip(_aes_block(block, key, decrypt), l_value))
        for block, l_value in zip(transformed, l_table)
    )


def _salsa_round(state: list[int], add_original: bool = True) -> list[int]:
    x = state[:]

    def rotate(value: int, count: int) -> int:
        value &= 0xFFFFFFFF
        return ((value << count) | (value >> (32 - count))) & 0xFFFFFFFF

    def mix(index: int, left: int, right: int, count: int) -> None:
        x[index] = (x[index] ^ rotate((x[left] + x[right]) & 0xFFFFFFFF, count)) & 0xFFFFFFFF

    for _ in range(10):
        mix(4, 0, 12, 7)
        mix(8, 4, 0, 9)
        mix(12, 8, 4, 13)
        mix(0, 12, 8, 18)
        mix(9, 5, 1, 7)
        mix(13, 9, 5, 9)
        mix(1, 13, 9, 13)
        mix(5, 1, 13, 18)
        mix(14, 10, 6, 7)
        mix(2, 14, 10, 9)
        mix(6, 2, 14, 13)
        mix(10, 6, 2, 18)
        mix(3, 15, 11, 7)
        mix(7, 3, 15, 9)
        mix(11, 7, 3, 13)
        mix(15, 11, 7, 18)
        mix(1, 0, 3, 7)
        mix(2, 1, 0, 9)
        mix(3, 2, 1, 13)
        mix(0, 3, 2, 18)
        mix(6, 5, 4, 7)
        mix(7, 6, 5, 9)
        mix(4, 7, 6, 13)
        mix(5, 4, 7, 18)
        mix(11, 10, 9, 7)
        mix(8, 11, 10, 9)
        mix(9, 8, 11, 13)
        mix(10, 9, 8, 18)
        mix(12, 15, 14, 7)
        mix(13, 12, 15, 9)
        mix(14, 13, 12, 13)
        mix(15, 14, 13, 18)
    if add_original:
        return [(a + b) & 0xFFFFFFFF for a, b in zip(x, state)]
    return x


def _words(data: bytes) -> list[int]:
    return [int.from_bytes(data[i : i + 4], "little") for i in range(0, len(data), 4)]


def _salsa_block(key: bytes, nonce8: bytes, counter: int) -> bytes:
    constants = _words(b"expand 32-byte k")
    k = _words(key)
    n = _words(nonce8)
    state = [constants[0], k[0], k[1], k[2], k[3], constants[1], n[0], n[1], counter & 0xFFFFFFFF, counter >> 32, constants[2], k[4], k[5], k[6], k[7], constants[3]]
    return b"".join(value.to_bytes(4, "little") for value in _salsa_round(state))


def _hsalsa(key: bytes, nonce16: bytes) -> bytes:
    constants = _words(b"expand 32-byte k")
    k = _words(key)
    n = _words(nonce16)
    state = [constants[0], k[0], k[1], k[2], k[3], constants[1], n[0], n[1], n[2], n[3], constants[2], k[4], k[5], k[6], k[7], constants[3]]
    x = _salsa_round(state, add_original=False)
    return b"".join(x[i].to_bytes(4, "little") for i in (0, 5, 10, 15, 6, 7, 8, 9))


def _xsalsa_stream(key: bytes, nonce: bytes, length: int) -> bytes:
    if len(key) != 32 or len(nonce) != 24:
        raise PullError("invalid XSalsa20 key or nonce")
    subkey = _hsalsa(key, nonce[:16])
    result = bytearray()
    counter = 0
    while len(result) < length:
        result.extend(_salsa_block(subkey, nonce[16:], counter))
        counter += 1
    return bytes(result[:length])


def _poly1305(message: bytes, key: bytes) -> bytes:
    if len(key) != 32:
        raise PullError("invalid Poly1305 key")
    r = int.from_bytes(key[:16], "little") & 0x0FFFFFFC0FFFFFFC0FFFFFFC0FFFFFFF
    s = int.from_bytes(key[16:], "little")
    acc = 0
    modulus = (1 << 130) - 5
    for offset in range(0, len(message), 16):
        block = message[offset : offset + 16]
        acc = ((acc + int.from_bytes(block + b"\x01", "little")) * r) % modulus
    return ((acc + s) % (1 << 128)).to_bytes(16, "little")


def _secretbox_decrypt(data: bytes, key: bytes, nonce: bytes) -> bytes:
    if len(data) < 16:
        raise PullError("encrypted block is too short")
    # noble's xsalsa20poly1305 (and NaCl secretbox) serializes tag first.
    tag, ciphertext = data[:16], data[16:]
    stream = _xsalsa_stream(key, nonce, len(ciphertext) + 32)
    expected = _poly1305(ciphertext, stream[:32])
    if not hmac.compare_digest(tag, expected):
        raise PullError("encrypted block authentication failed")
    return bytes(a ^ b for a, b in zip(ciphertext, stream[32:]))


def _secretbox_encrypt(plain: bytes, key: bytes, nonce: bytes) -> bytes:
    if len(key) != 32 or len(nonce) != 24:
        raise PullError("invalid XSalsa20 key or nonce")
    stream = _xsalsa_stream(key, nonce, len(plain) + 32)
    ciphertext = bytes(a ^ b for a, b in zip(plain, stream[32:]))
    return _poly1305(ciphertext, stream[:32]) + ciphertext


class RcloneBase64:
    """rclone-base64 filename and content decoder used by Remotely Save."""

    def __init__(self, password: str):
        if not isinstance(password, str):
            raise PullError("password must be text")
        key = b"\x00" * 80 if password == "" else hashlib.scrypt(
            password.encode("utf-8"), salt=DEFAULT_SALT, n=16384, r=8, p=1, dklen=80
        )
        self.data_key = key[:32]
        self.name_key = key[32:64]
        self.name_tweak = key[64:80]
        self._decrypted_name_cache = {}
        self._encrypted_name_cache = {}

    @staticmethod
    def _cache_name(cache: dict[str, str], key: str, value: str) -> str:
        # A full Vault comfortably fits while still bounding memory for an
        # unexpectedly large or hostile remote listing.
        if len(cache) >= 16_384:
            cache.clear()
        cache[key] = value
        return value

    def decrypt_path(self, encrypted: str) -> str:
        parts = encrypted.split("/")
        result = []
        for part in parts:
            cached = self._decrypted_name_cache.get(part)
            if cached is not None:
                result.append(cached)
                continue
            raw = base64.urlsafe_b64decode(part + "=" * (-len(part) % 4))
            if not raw or len(raw) % 16:
                raise PullError("invalid encrypted filename")
            padded = _eme_transform(raw, self.name_tweak, self.name_key, True)
            pad_size = padded[-1]
            if not 1 <= pad_size <= 16 or padded[-pad_size:] != bytes([pad_size]) * pad_size:
                raise PullError("invalid encrypted filename padding")
            plain_part = padded[:-pad_size].decode("utf-8")
            result.append(self._cache_name(self._decrypted_name_cache, part, plain_part))
        return "/".join(result)

    def encrypt_path(self, plain: str) -> str:
        result = []
        for part in plain.replace("\\", "/").split("/"):
            cached = self._encrypted_name_cache.get(part)
            if cached is not None:
                result.append(cached)
                continue
            padded_size = 16 - (len(part.encode("utf-8")) % 16)
            padded = part.encode("utf-8") + bytes([padded_size]) * padded_size
            encrypted = _eme_transform(padded, self.name_tweak, self.name_key, False)
            encrypted_part = base64.urlsafe_b64encode(encrypted).decode("ascii").rstrip("=")
            result.append(self._cache_name(self._encrypted_name_cache, part, encrypted_part))
        return "/".join(result)

    def decrypt_content(self, data: bytes) -> bytes:
        if len(data) < HEADER_SIZE or data[: len(MAGIC)] != MAGIC:
            raise PullError("not an rclone encrypted file")
        nonce = bytearray(data[len(MAGIC) : HEADER_SIZE])
        payload = data[HEADER_SIZE:]
        output = bytearray()
        offset = 0
        while offset < len(payload):
            block_size = min(BLOCK_DATA_SIZE + BLOCK_TAG_SIZE, len(payload) - offset)
            if block_size <= BLOCK_TAG_SIZE:
                raise PullError("truncated encrypted block")
            encrypted_block = payload[offset : offset + block_size]
            output.extend(_secretbox_decrypt(bytes(encrypted_block), self.data_key, bytes(nonce)))
            offset += block_size
            for i in range(24):
                nonce[i] = (nonce[i] + 1) & 0xFF
                if nonce[i]:
                    break
        return bytes(output)

    def encrypt_content(self, data: bytes) -> bytes:
        if not isinstance(data, bytes):
            data = bytes(data)
        nonce = bytearray(os.urandom(24))
        output = bytearray(MAGIC + nonce)
        for offset in range(0, len(data), BLOCK_DATA_SIZE):
            block = data[offset : offset + BLOCK_DATA_SIZE]
            output.extend(_secretbox_encrypt(block, self.data_key, bytes(nonce)))
            for index in range(24):
                nonce[index] = (nonce[index] + 1) & 0xFF
                if nonce[index]:
                    break
        return bytes(output)

    def decrypt_paths_batch(self, encrypted_paths: list[str]) -> list[str | Exception]:
        results: list[str | Exception] = []
        for encrypted in encrypted_paths:
            try:
                results.append(self.decrypt_path(encrypted))
            except Exception as error:
                results.append(error)
        return results

    def encrypt_paths_batch(self, plain_paths: list[str]) -> list[str | Exception]:
        results: list[str | Exception] = []
        for plain in plain_paths:
            try:
                results.append(self.encrypt_path(plain))
            except Exception as error:
                results.append(error)
        return results

    def decrypt_contents_batch(self, encrypted_contents: list[bytes]) -> list[bytes | Exception]:
        results: list[bytes | Exception] = []
        for encrypted in encrypted_contents:
            try:
                results.append(self.decrypt_content(encrypted))
            except Exception as error:
                results.append(error)
        return results

    def encrypt_contents_batch(self, plain_contents: list[bytes]) -> list[bytes | Exception]:
        results: list[bytes | Exception] = []
        for plain in plain_contents:
            try:
                results.append(self.encrypt_content(plain))
            except Exception as error:
                results.append(error)
        return results


class WasmRcloneBase64(RcloneBase64):
    """rclone-base64 cipher using the optional r2crypt.wasm accelerator."""

    batch_enabled = True
    _ashell_process_lease_lock = threading.Lock()

    def __init__(
        self,
        password: str,
        wasm_path: str | os.PathLike[str],
        timeout_seconds: float = 300,
        wasm_command: str | None = None,
    ):
        super().__init__(password)
        path = Path(wasm_path).expanduser()
        if not path.is_file():
            raise PullError("wasmPath does not exist or is not a file")
        if isinstance(timeout_seconds, bool) or not isinstance(timeout_seconds, (int, float)) or not 0 < timeout_seconds:
            raise PullError("wasm timeout must be positive")
        if wasm_command is not None and (
            not isinstance(wasm_command, str) or not wasm_command.strip()
        ):
            raise PullError("wasmCommand must be a non-empty command")
        self.wasm_path = path
        self.wasm_timeout_seconds = timeout_seconds
        self.wasm_command = wasm_command.strip() if wasm_command is not None else None
        self._decrypted_path_cache = {}
        self._encrypted_path_cache = {}
        self._batch_lock = threading.Lock()
        self._batch_invocations = 0
        self._attempted_requests = 0
        self._successful_requests = 0
        self._successful_operations = {}
        # In a-Shell mini, ``wasm`` is Apple's WebView-backed JIT command and
        # ``wasm3`` is the bundled native interpreter.  The native interpreter
        # is the safe default for a Python caller because a nested ios_system
        # call can leave the WebView command waiting on the main thread. Keep
        # an explicit ``wasm`` selection available for compatibility testing,
        # and remember a runtime fallback for a known JIT startup failure.
        if self.wasm_command in ("wasm", "wasm3"):
            self._ashell_runtime_command = self.wasm_command
        elif _running_in_ashell():
            self._ashell_runtime_command = "wasm3"
        else:
            self._ashell_runtime_command = "wasm"
        self._ashell_runtime_fallback = False
        self._ashell_command_pending = False
        self._ashell_pending_paths: tuple[str, ...] | None = None
        self._ashell_pending_job_id: str | None = None
        self._ashell_pending_manifest: str | None = None

    def diagnostics(self) -> dict:
        """Return non-sensitive runtime counters for confirming the WASM path."""
        with self._batch_lock:
            return {
                "batchInvocations": self._batch_invocations,
                # Keep the old field for callers that only used it as a
                # process-start counter. It now counts finite batch starts.
                "workerStarts": self._batch_invocations,
                "attemptedRequests": self._attempted_requests,
                "successfulRequests": self._successful_requests,
                "successfulOperations": dict(self._successful_operations),
            }

    def close(self) -> None:
        # Batch invocations are finite. The a-Shell bridge waits for a
        # pipeline-completion file; regular hosts use a finite subprocess.
        self._reap_ashell_command()
        return None

    def __del__(self):
        try:
            self.close()
        except Exception:
            pass

    def _command(self) -> list[str]:
        if self.wasm_command is not None:
            return [self.wasm_command, os.fspath(self.wasm_path), "--batch"]
        return [os.fspath(self.wasm_path), "--batch"]

    def _uses_ashell_launcher(self) -> bool:
        # a-Shell's `wasm` is registered in ios_system and is not an OS file.
        # Calling it through Python's subprocess/exec path cannot launch it.
        # The bundled `wasm3` command is registered in the same way. A missing
        # wasmCommand is also safe here: a-Shell resolves the native default.
        return self.wasm_command in (None, "wasm", "wasm3") and _running_in_ashell()

    def _ashell_launcher_description(self) -> str:
        if not self._uses_ashell_launcher():
            return "subprocess"
        suffix = " fallback" if self._ashell_runtime_fallback else ""
        return f"a-Shell ios_system pipeline/{self._ashell_runtime_command}{suffix}"

    def _can_fallback_to_wasm3(self, error: PullError) -> bool:
        if self._ashell_runtime_command != "wasm":
            return False
        message = str(error).lower()
        return (
            "webassembly interpreter is not running" in message
            or "jit webassembly is not available" in message
        )

    @staticmethod
    def _load_ios_system():
        """Load a-Shell's ios_system() bridge without making it mandatory."""
        try:
            import ctypes
        except ImportError as error:
            raise PullError("a-Shell ios_system bridge is unavailable") from error

        candidates = [None, "ios_system", "ios_system.framework/ios_system"]
        framework_paths = os.environ.get("DYLD_FRAMEWORK_PATH", "")
        for framework_path in framework_paths.split(os.pathsep):
            if framework_path:
                candidates.append(os.path.join(framework_path, "ios_system.framework", "ios_system"))
        app_dir = os.environ.get("APPDIR")
        if app_dir:
            candidates.extend([
                os.path.join(app_dir, "Frameworks", "ios_system.framework", "ios_system"),
                os.path.join(app_dir, "ios_system.framework", "ios_system"),
            ])
        for candidate in candidates:
            try:
                library = ctypes.CDLL(None if candidate is None else candidate)
                function = getattr(library, "ios_system")
            except (AttributeError, OSError):
                continue
            function.argtypes = [ctypes.c_char_p]
            function.restype = ctypes.c_int
            return ctypes, function
        raise PullError(
            "a-Shell ios_system bridge is unavailable; set cryptoBackend to python"
        )

    @staticmethod
    def _shell_quote(value: str) -> str:
        # ios_system parses POSIX-style single-quoted arguments.  Keep the
        # paths generated by tempfile and the user config as data.
        return "'" + value.replace("'", "'\\''") + "'"

    @staticmethod
    def _completion_code(path: str) -> int | None:
        try:
            if not stat.S_ISREG(os.lstat(path).st_mode):
                return None
            marker = Path(path).read_bytes()
        except OSError:
            return None
        if not marker.endswith(b"\n"):
            return None
        value = marker[:-1]
        if not value or not (value.isdigit() or (value.startswith(b"-") and value[1:].isdigit())):
            return None
        return int(value)

    @staticmethod
    def _ashell_manifest_path() -> Path:
        """Return the process-independent a-Shell command lease path."""
        return Path(tempfile.gettempdir()) / "r2crypt-ashell.pending.json"

    @staticmethod
    def _ashell_lock_path() -> Path:
        return Path(tempfile.gettempdir()) / "r2crypt-ashell.lock"

    @staticmethod
    def _ashell_workspace_path() -> Path:
        root = Path(tempfile.gettempdir()) / "r2crypt-ashell"
        try:
            root.mkdir(mode=0o700, exist_ok=True)
            if not stat.S_ISDIR(os.lstat(root).st_mode):
                raise OSError("a-Shell r2crypt temporary workspace is not a directory")
            os.chmod(root, 0o700)
        except OSError as error:
            raise PullError("cannot prepare a-Shell r2crypt temporary workspace") from error
        return root

    @classmethod
    @contextlib.contextmanager
    def _ashell_lease_lock(cls):
        """Serialize manifest claim/reap across threads and interpreters."""
        acquired_in_process = cls._ashell_process_lease_lock.acquire(timeout=2.0)
        if not acquired_in_process:
            raise PullError("a-Shell r2crypt lease lock is busy")
        descriptor = None
        windows_handle = None
        acquired = False
        try:
            deadline = time.monotonic() + 2.0
            if os.name == "nt":
                import ctypes

                kernel32 = ctypes.windll.kernel32
                kernel32.CreateFileW.argtypes = [
                    ctypes.c_wchar_p,
                    ctypes.c_uint32,
                    ctypes.c_uint32,
                    ctypes.c_void_p,
                    ctypes.c_uint32,
                    ctypes.c_uint32,
                    ctypes.c_void_p,
                ]
                kernel32.CreateFileW.restype = ctypes.c_void_p
                kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
                kernel32.CloseHandle.restype = ctypes.c_int
                invalid_handle = ctypes.c_void_p(-1).value
                while True:
                    candidate = kernel32.CreateFileW(
                        os.fspath(cls._ashell_lock_path()),
                        0xC0000000,  # GENERIC_READ | GENERIC_WRITE
                        0,  # no sharing: the handle itself is the lease
                        None,
                        4,  # OPEN_ALWAYS
                        0x80,  # FILE_ATTRIBUTE_NORMAL
                        None,
                    )
                    if candidate not in (None, invalid_handle):
                        windows_handle = candidate
                        acquired = True
                        break
                    if time.monotonic() >= deadline:
                        break
                    time.sleep(0.01)
            else:
                descriptor = os.open(
                    os.fspath(cls._ashell_lock_path()),
                    os.O_CREAT | os.O_RDWR,
                    0o600,
                )
                try:
                    import fcntl
                except ImportError as error:
                    raise PullError("a-Shell r2crypt lease locking is unavailable") from error
                while True:
                    try:
                        fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        acquired = True
                        break
                    except (BlockingIOError, OSError):
                        if time.monotonic() >= deadline:
                            break
                        time.sleep(0.01)
            if not acquired:
                raise PullError("a-Shell r2crypt lease lock is busy")
            yield
        finally:
            if acquired and os.name == "nt" and windows_handle is not None:
                try:
                    import ctypes

                    ctypes.windll.kernel32.CloseHandle(windows_handle)
                except (AttributeError, OSError):
                    pass
            if acquired and os.name != "nt" and descriptor is not None:
                try:
                    import fcntl

                    fcntl.flock(descriptor, fcntl.LOCK_UN)
                except (ImportError, OSError):
                    pass
            if descriptor is not None:
                try:
                    os.close(descriptor)
                except OSError:
                    pass
            if acquired_in_process:
                cls._ashell_process_lease_lock.release()

    @staticmethod
    def _unlink_paths(paths: tuple[str, ...] | list[str]) -> bool:
        success = True
        for path in paths:
            try:
                os.unlink(path)
            except FileNotFoundError:
                pass
            except OSError:
                success = False
        return success

    @staticmethod
    def _valid_ashell_job_id(value: object) -> bool:
        return (
            isinstance(value, str)
            and len(value) == 32
            and all(character in "0123456789abcdef" for character in value)
        )

    @classmethod
    def _ashell_job_paths(cls, job_id: object) -> tuple[str, ...] | None:
        if not cls._valid_ashell_job_id(job_id):
            return None
        root = cls._ashell_workspace_path()
        job_path = root / job_id
        try:
            job_stat = os.lstat(job_path)
        except OSError:
            return None
        if not stat.S_ISDIR(job_stat.st_mode):
            return None
        return tuple(os.fspath(job_path / name) for name in ("input", "output", "error", "done"))

    @classmethod
    def _create_ashell_job(cls) -> tuple[str, tuple[str, ...]]:
        root = cls._ashell_workspace_path()
        for _ in range(4):
            job_id = secrets.token_hex(16)
            job_path = root / job_id
            try:
                job_path.mkdir(mode=0o700)
                os.chmod(job_path, 0o700)
            except FileExistsError:
                continue
            except OSError as error:
                raise PullError("cannot create a-Shell r2crypt job workspace") from error
            paths = tuple(os.fspath(job_path / name) for name in ("input", "output", "error", "done"))
            return job_id, paths
        raise PullError("cannot allocate a-Shell r2crypt job id")

    @classmethod
    def _create_ashell_job_files(cls, paths: tuple[str, ...]) -> None:
        flags = os.O_CREAT | os.O_EXCL | os.O_RDWR
        if hasattr(os, "O_NOFOLLOW"):
            flags |= os.O_NOFOLLOW
        try:
            for path in paths:
                descriptor = os.open(path, flags, 0o600)
                os.close(descriptor)
        except OSError as error:
            cls._unlink_paths(paths)
            raise PullError("cannot create a-Shell r2crypt job files") from error

    @classmethod
    def _load_ashell_manifest(cls) -> dict | None:
        manifest_path = cls._ashell_manifest_path()
        try:
            raw = manifest_path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return None
        except OSError:
            # Fail closed. A partially inaccessible lease must not permit a
            # second detached wasm command to overlap the first one.
            return {"invalid": True}
        try:
            record = json.loads(raw)
        except (TypeError, json.JSONDecodeError):
            return {"invalid": True}
        if not isinstance(record, dict):
            return {"invalid": True}
        if record.get("version") != 1 or not cls._valid_ashell_job_id(record.get("jobId")):
            return {"invalid": True}
        return record

    @classmethod
    def _unlink_ashell_manifest(cls) -> bool:
        try:
            cls._ashell_manifest_path().unlink()
        except FileNotFoundError:
            return True
        except OSError:
            return False
        return not cls._ashell_manifest_path().exists()

    @classmethod
    def _cleanup_manifest_temps_locked(cls) -> None:
        manifest_path = cls._ashell_manifest_path()
        prefix = manifest_path.name + "."
        try:
            entries = list(manifest_path.parent.iterdir())
        except OSError:
            return
        for entry in entries:
            if not entry.name.startswith(prefix) or not entry.name.endswith(".tmp"):
                continue
            try:
                if stat.S_ISREG(os.lstat(entry).st_mode):
                    entry.unlink()
            except OSError:
                pass

    @classmethod
    def _cleanup_orphan_ashell_jobs_locked(cls, active_job_id: str | None) -> None:
        """Remove only abandoned files in the private job workspace."""
        try:
            entries = list(cls._ashell_workspace_path().iterdir())
        except OSError:
            return
        for entry in entries:
            if entry.name == active_job_id or not cls._valid_ashell_job_id(entry.name):
                continue
            try:
                if not stat.S_ISDIR(os.lstat(entry).st_mode):
                    continue
            except OSError:
                continue
            paths = tuple(os.fspath(entry / name) for name in ("input", "output", "error", "done"))
            cls._unlink_paths(paths)
            try:
                entry.rmdir()
            except OSError:
                pass

    def _claim_ashell_manifest_locked(self, job_id: str) -> None:
        """Claim the single detached a-Shell slot across Python processes.

        A Shortcut can start a fresh Python interpreter while a previous
        a-Shell command is still detached. The manifest makes that state
        visible across interpreters, so the new invocation cannot launch a
        second command until the old completion marker is present.
        """
        manifest_path = self._ashell_manifest_path()
        record = {
            "version": 1,
            "jobId": job_id,
            "state": "launched",
            "createdAt": time.time(),
        }
        payload = json.dumps(record, ensure_ascii=True, separators=(",", ":")).encode("utf-8")
        if os.path.lexists(os.fspath(manifest_path)):
            raise PullError(
                "previous a-Shell r2crypt command did not report completion"
            )
        temporary_manifest = manifest_path.with_name(
            f"{manifest_path.name}.{job_id}.tmp"
        )
        try:
            descriptor = os.open(
                os.fspath(temporary_manifest),
                os.O_CREAT | os.O_EXCL | os.O_WRONLY,
                0o600,
            )
        except FileExistsError as error:
            raise PullError("a-Shell r2crypt manifest staging file is busy") from error
        try:
            written = 0
            while written < len(payload):
                count = os.write(descriptor, payload[written:])
                if count <= 0:
                    raise OSError("could not write a-Shell lease manifest")
                written += count
            os.fsync(descriptor)
        except OSError:
            try:
                os.unlink(temporary_manifest)
            except OSError:
                pass
            raise
        finally:
            os.close(descriptor)
        if os.path.lexists(os.fspath(manifest_path)):
            try:
                os.unlink(temporary_manifest)
            except OSError:
                pass
            raise PullError(
                "previous a-Shell r2crypt command did not report completion"
            )
        try:
            os.replace(temporary_manifest, manifest_path)
        except OSError:
            try:
                os.unlink(temporary_manifest)
            except OSError:
                pass
            raise
        self._ashell_pending_manifest = os.fspath(manifest_path)

    def _reap_ashell_command(self) -> bool:
        try:
            with self._ashell_lease_lock():
                return self._reap_ashell_command_locked()
        except PullError:
            return False

    @classmethod
    def recover_ashell_lease(cls) -> bool:
        """Explicitly release a stuck private a-Shell lease.

        This is an operator action for a process that was killed before it
        could leave a completion marker. It never recursively deletes the
        temporary workspace and does not attempt to kill a-Shell's root
        session.
        """
        with cls._ashell_lease_lock():
            cls._cleanup_manifest_temps_locked()
            record = cls._load_ashell_manifest()
            if record is None:
                return False
            if not record.get("invalid"):
                paths = cls._ashell_job_paths(record["jobId"])
                if paths is not None:
                    if not cls._unlink_paths(paths) or any(Path(path).exists() for path in paths):
                        return False
                    try:
                        Path(paths[0]).parent.rmdir()
                    except OSError:
                        pass
            return cls._unlink_ashell_manifest()

    def _cleanup_ashell_job_locked(self, job_id: str, paths: tuple[str, ...]) -> bool:
        # Remove sensitive input/output files first, but keep the completion
        # marker and manifest until those deletions succeed. If manifest
        # removal then fails, the marker remains available for a later reap.
        record = self._load_ashell_manifest()
        if record is not None and (
            record.get("invalid") or record.get("jobId") != job_id
        ):
            return False
        if not self._unlink_paths(paths[:-1]) or any(
            Path(path).exists() for path in paths[:-1]
        ):
            return False
        if not self._unlink_ashell_manifest():
            return False
        if not self._unlink_paths(paths[-1:]) or Path(paths[-1]).exists():
            return False
        try:
            Path(paths[0]).parent.rmdir()
        except OSError:
            # The job directory is private and empty in the normal case. An
            # unexpected extra entry is left in place, but never traversed or
            # recursively deleted.
            pass
        return True

    def _reap_ashell_command_locked(self) -> bool:
        self._cleanup_manifest_temps_locked()
        if self._ashell_command_pending:
            if not self._ashell_pending_paths or not self._ashell_pending_job_id:
                return False
            if self._completion_code(self._ashell_pending_paths[-1]) is None:
                return False
            if not self._cleanup_ashell_job_locked(
                self._ashell_pending_job_id, self._ashell_pending_paths
            ):
                return False
            self._ashell_pending_paths = None
            self._ashell_pending_job_id = None
            self._ashell_pending_manifest = None
            self._ashell_command_pending = False
            return True

        record = self._load_ashell_manifest()
        if record is None:
            self._cleanup_orphan_ashell_jobs_locked(
                self._ashell_pending_job_id if self._ashell_command_pending else None
            )
            return True
        if record.get("invalid"):
            return False
        job_id = record["jobId"]
        self._cleanup_orphan_ashell_jobs_locked(job_id)
        paths = self._ashell_job_paths(job_id)
        if paths is None or self._completion_code(paths[-1]) is None:
            return False
        return self._cleanup_ashell_job_locked(job_id, paths)

    def _run_batch_via_ashell(
        self, frame: bytes, runtime_command: str | None = None
    ) -> tuple[int, bytes, bytes]:
        """Run a finite batch through a-Shell's detached command bridge.

        a-Shell's ``wasm`` command is registered by the app and is backed by a
        WebView/Worker, rather than being an executable that ``dash`` can
        launch as a child. Keep it as the top-level left side of an
        ``ios_system`` pipeline. The right side drains the finite output and
        writes a completion marker, which also avoids waiting on a pipe EOF in
        the Python thread while ``joinMainThread`` is false.
        """
        ctypes, ios_system = self._load_ios_system()
        temporary_paths: list[str] = []
        job_id: str | None = None
        launch_started = False
        try:
            with self._ashell_lease_lock():
                if not self._reap_ashell_command_locked():
                    raise PullError(
                        "previous a-Shell r2crypt command did not report completion"
                    )
                job_id, paths = self._create_ashell_job()
                temporary_paths = list(paths)
                input_path, output_path, error_path, done_path = paths
                self._claim_ashell_manifest_locked(job_id)
                self._ashell_command_pending = True
                self._ashell_pending_job_id = job_id
                self._ashell_pending_paths = paths
                try:
                    self._create_ashell_job_files(paths)
                    Path(input_path).write_bytes(frame)
                    wasm_command = (
                        f"{runtime_command or self._ashell_runtime_command} "
                        f"{self._shell_quote(os.fspath(self.wasm_path))} --batch"
                    )
                    script = (
                        f"cat > {self._shell_quote(output_path)}; "
                        f"test -s {self._shell_quote(output_path)}; "
                        f"printf \"%s\\n\" \"$?\" > {self._shell_quote(done_path)}"
                    )
                    command = (
                        f"{wasm_command}"
                        f" < {self._shell_quote(input_path)}"
                        f" 2> {self._shell_quote(error_path)}"
                        f" | dash -c {self._shell_quote(script)}"
                    )
                    command_buffer = ctypes.create_string_buffer(command.encode("utf-8"))
                    # Calling ios_system() synchronously is unsafe here. In
                    # a-Shell, the nested WebView-backed `wasm` command can
                    # wait for the main-thread WebAssembly interpreter while
                    # Python is still waiting inside this very call. Run the
                    # bridge on a daemon thread and observe the completion
                    # marker from Python instead. ctypes releases the GIL for
                    # the native call, so this also works with the real bridge.
                    launch_result: dict[str, object] = {}
                    launch_finished = threading.Event()

                    def invoke_ios_system() -> None:
                        try:
                            launch_result["code"] = int(ios_system(command_buffer))
                        except BaseException as error:
                            launch_result["error"] = error
                        finally:
                            launch_finished.set()

                    launcher_thread = threading.Thread(
                        target=invoke_ios_system,
                        name="r2crypt-ashell-ios-system",
                        daemon=True,
                    )
                    launcher_thread.start()
                    # From this point the detached pipeline may exist even
                    # if ios_system itself raises or the Python process stops.
                    launch_started = True
                except BaseException:
                    if not launch_started and self._cleanup_ashell_job_locked(job_id, paths):
                        self._ashell_pending_manifest = None
                        self._ashell_pending_job_id = None
                        self._ashell_pending_paths = None
                        self._ashell_command_pending = False
                    raise
                deadline = time.monotonic() + float(self.wasm_timeout_seconds)
                # A WebView/JIT launch that never returns is different from a
                # slow finite batch. Bound only that bridge-start condition so
                # a-Shell cannot appear frozen for the full 300-second WASM
                # operation timeout. The lease is intentionally retained on
                # this path; a later run must reap it after a marker appears
                # or the user must explicitly recover it after stopping the
                # stale a-Shell command.
                launch_deadline = time.monotonic() + min(
                    float(self.wasm_timeout_seconds), 5.0
                )
                return_code = None
                while True:
                    completion_code = self._completion_code(done_path)
                    if completion_code is not None and launch_finished.is_set():
                        return_code = completion_code
                        break
                    if launch_finished.is_set():
                        launch_error = launch_result.get("error")
                        if launch_error is not None:
                            raise PullError(
                                "cannot invoke a-Shell ios_system launcher"
                            ) from launch_error
                        launch_code = int(launch_result.get("code", 0))
                        if launch_code != 0 and completion_code is None:
                            raise PullError(
                                "a-Shell ios_system did not start r2crypt.wasm"
                            )
                    if (
                        self._ashell_runtime_command == "wasm"
                        and not launch_finished.is_set()
                        and time.monotonic() >= launch_deadline
                    ):
                        raise PullError(
                            "a-Shell ios_system did not return; set "
                            '"wasmCommand": "wasm3" and retry'
                        )
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise PullError(
                            "r2crypt.wasm timed out; a-Shell command may still be running"
                        )
                    time.sleep(min(0.01, remaining))

                output = Path(output_path).read_bytes()
                error_output = Path(error_path).read_bytes()
                if not self._cleanup_ashell_job_locked(job_id, paths):
                    raise PullError("cannot clean up completed a-Shell r2crypt job")
                self._ashell_pending_manifest = None
                self._ashell_pending_job_id = None
                self._ashell_pending_paths = None
                self._ashell_command_pending = False
                return return_code, output, error_output
        except PullError:
            raise
        except (OSError, TypeError, UnicodeError, ValueError) as error:
            raise PullError("cannot invoke a-Shell ios_system launcher") from error
        finally:
            # Do not delete files after a timeout: the detached pipeline
            # may still be using them. They are retained for the next-call
            # reaper to remove after the completion marker appears.
            if not self._ashell_command_pending:
                self._unlink_paths(temporary_paths)
                if job_id is not None and temporary_paths:
                    try:
                        Path(temporary_paths[0]).parent.rmdir()
                    except OSError:
                        pass

    def _make_request(self, operation: int, payload: bytes, nonce: bytes) -> bytes:
        if len(nonce) != 24:
            raise PullError("WASM nonce must be 24 bytes")
        request = (
            WASM_PROTOCOL_MAGIC
            + bytes((WASM_PROTOCOL_VERSION, operation))
            + self.data_key
            + self.name_key
            + self.name_tweak
            + nonce
            + payload
        )
        if len(request) < WASM_HEADER_SIZE:
            raise PullError("WASM request is truncated")
        if len(request) > WASM_MAX_REQUEST_SIZE:
            raise PullError("WASM request is too large")
        return request

    def _run_batch(self, requests: list[tuple[int, bytes]]) -> list[bytes | PullError]:
        if not requests:
            return []
        frame = bytearray()
        for _, request in requests:
            frame.extend(struct.pack("<I", len(request)))
            frame.extend(request)
        with self._batch_lock:
            if self._uses_ashell_launcher() and not self._reap_ashell_command():
                raise PullError("previous a-Shell r2crypt command did not report completion")
            self._batch_invocations += 1
            self._attempted_requests += len(requests)
            if self._uses_ashell_launcher():
                try:
                    return_code, output, error_output = self._run_batch_via_ashell(bytes(frame))
                    if return_code != 0:
                        detail = ""
                        if isinstance(error_output, bytes):
                            detail = error_output.decode("utf-8", "replace").strip()
                        suffix = f": {detail[:200]}" if detail else ""
                        raise PullError(f"r2crypt.wasm failed{suffix}")
                except PullError as error:
                    if not self._can_fallback_to_wasm3(error):
                        raise
                    self._ashell_runtime_command = "wasm3"
                    self._ashell_runtime_fallback = True
                    return_code, output, error_output = self._run_batch_via_ashell(
                        bytes(frame), runtime_command="wasm3"
                    )
            else:
                try:
                    completed = subprocess.run(
                        self._command(),
                        input=bytes(frame),
                        stdout=subprocess.PIPE,
                        stderr=subprocess.PIPE,
                        timeout=self.wasm_timeout_seconds,
                        check=False,
                    )
                except subprocess.TimeoutExpired as error:
                    raise PullError("r2crypt.wasm timed out") from error
                except (OSError, ValueError) as error:
                    raise PullError("cannot execute r2crypt.wasm") from error
                return_code = completed.returncode
                output = completed.stdout
                error_output = completed.stderr
            if return_code != 0:
                detail = ""
                if isinstance(error_output, bytes):
                    detail = error_output.decode("utf-8", "replace").strip()
                suffix = f": {detail[:200]}" if detail else ""
                raise PullError(f"r2crypt.wasm failed{suffix}")
            if not isinstance(output, bytes):
                raise PullError("r2crypt.wasm returned invalid stdout")
            results: list[bytes | PullError] = []
            offset = 0
            while offset < len(output):
                if len(output) - offset < 4:
                    raise PullError("r2crypt.wasm returned a truncated response length")
                response_length = struct.unpack("<I", output[offset : offset + 4])[0]
                offset += 4
                if response_length < 1 or response_length > WASM_MAX_REQUEST_SIZE:
                    raise PullError("r2crypt.wasm returned an invalid response size")
                if len(output) - offset < response_length:
                    raise PullError("r2crypt.wasm returned a truncated response")
                response = output[offset : offset + response_length]
                offset += response_length
                response_index = len(results)
                if response_index >= len(requests):
                    raise PullError("r2crypt.wasm returned an unexpected response count")
                if response[0] == 0:
                    value = response[1:]
                    results.append(value)
                    self._successful_requests += 1
                    operation = requests[response_index][0]
                    operation_name = WASM_OPERATION_NAMES.get(operation, f"operation{operation}")
                    self._successful_operations[operation_name] = (
                        self._successful_operations.get(operation_name, 0) + 1
                    )
                elif response[0] == 1:
                    message = response[1:].decode("utf-8", "replace").strip()
                    results.append(PullError(message or "r2crypt.wasm operation failed"))
                else:
                    raise PullError("r2crypt.wasm returned an invalid response status")
            if len(results) != len(requests):
                raise PullError("r2crypt.wasm returned an unexpected response count")
            return results

    def _run_requests(
        self, requests: list[tuple[int, bytes, bytes]]
    ) -> list[bytes | PullError]:
        pending: list[tuple[int, bytes]] = []
        pending_size = 0
        results: list[bytes | PullError] = []
        for operation, payload, nonce in requests:
            request = self._make_request(operation, payload, nonce)
            frame_size = 4 + len(request)
            if frame_size > WASM_MAX_BATCH_INPUT_SIZE:
                raise PullError("WASM batch request is too large")
            if pending and pending_size + frame_size > WASM_MAX_BATCH_INPUT_SIZE:
                results.extend(self._run_batch(pending))
                pending = []
                pending_size = 0
            pending.append((operation, request))
            pending_size += frame_size
        if pending:
            results.extend(self._run_batch(pending))
        return results

    def run_batch_operations(
        self, operations: list[tuple[int, bytes, bytes]]
    ) -> list[bytes | Exception]:
        """Run mixed crypto operations through finite batches.

        This is used by diagnostics and by callers that already have a
        complete operation set. The higher-level typed batch methods below
        retain path/content validation and caching.
        """
        return self._run_requests(operations)

    def _request(self, operation: int, payload: bytes, nonce: bytes = b"\x00" * 24) -> bytes:
        result = self._run_requests([(operation, payload, nonce)])[0]
        if isinstance(result, PullError):
            raise result
        return result

    def decrypt_path(self, encrypted: str) -> str:
        cached = self._decrypted_path_cache.get(encrypted)
        if cached is not None:
            return cached
        if not encrypted:
            return ""
        output = self._request(WASM_OP_PATH_DECRYPT, encrypted.encode("utf-8"))
        try:
            plain_path = output.decode("utf-8")
        except UnicodeDecodeError as error:
            raise PullError("r2crypt.wasm returned invalid filename UTF-8") from error
        return self._cache_name(self._decrypted_path_cache, encrypted, plain_path)

    def encrypt_path(self, plain: str) -> str:
        normalized = plain.replace("\\", "/")
        cached = self._encrypted_path_cache.get(normalized)
        if cached is not None:
            return cached
        if not normalized:
            return ""
        output = self._request(WASM_OP_PATH_ENCRYPT, normalized.encode("utf-8"))
        try:
            encrypted_path = output.decode("ascii")
        except UnicodeDecodeError as error:
            raise PullError("r2crypt.wasm returned invalid filename encoding") from error
        return self._cache_name(self._encrypted_path_cache, normalized, encrypted_path)

    def decrypt_content(self, data: bytes) -> bytes:
        if not isinstance(data, bytes):
            data = bytes(data)
        if len(data) < HEADER_SIZE or data[: len(MAGIC)] != MAGIC:
            raise PullError("not an rclone encrypted file")
        nonce = data[len(MAGIC) : HEADER_SIZE]
        return self._request(WASM_OP_CONTENT_DECRYPT, data, nonce)

    def encrypt_content(self, data: bytes) -> bytes:
        if not isinstance(data, bytes):
            data = bytes(data)
        nonce = os.urandom(24)
        output = self._request(WASM_OP_CONTENT_ENCRYPT, data, nonce)
        if len(output) < HEADER_SIZE or output[: len(MAGIC)] != MAGIC or output[len(MAGIC) : HEADER_SIZE] != nonce:
            raise PullError("r2crypt.wasm returned an invalid encrypted file")
        return output

    def decrypt_paths_batch(self, encrypted_paths: list[str]) -> list[str | Exception]:
        results: list[str | Exception | None] = [None] * len(encrypted_paths)
        requests = []
        for index, encrypted in enumerate(encrypted_paths):
            cached = self._decrypted_path_cache.get(encrypted)
            if cached is not None:
                results[index] = cached
            elif not encrypted:
                results[index] = ""
            else:
                requests.append((index, encrypted))
        raw_results = self._run_requests([
            (WASM_OP_PATH_DECRYPT, encrypted.encode("utf-8"), b"\x00" * 24)
            for _, encrypted in requests
        ])
        for (index, encrypted), result in zip(requests, raw_results):
            if isinstance(result, PullError):
                results[index] = result
                continue
            try:
                plain_path = result.decode("utf-8")
            except UnicodeDecodeError:
                results[index] = PullError("r2crypt.wasm returned invalid filename UTF-8")
                continue
            results[index] = self._cache_name(self._decrypted_path_cache, encrypted, plain_path)
        return [result if result is not None else PullError("r2crypt batch result is missing") for result in results]

    def encrypt_paths_batch(self, plain_paths: list[str]) -> list[str | Exception]:
        normalized_paths = [plain.replace("\\", "/") for plain in plain_paths]
        results: list[str | Exception | None] = [None] * len(normalized_paths)
        requests = []
        for index, normalized in enumerate(normalized_paths):
            cached = self._encrypted_path_cache.get(normalized)
            if cached is not None:
                results[index] = cached
            elif not normalized:
                results[index] = ""
            else:
                requests.append((index, normalized))
        raw_results = self._run_requests([
            (WASM_OP_PATH_ENCRYPT, normalized.encode("utf-8"), b"\x00" * 24)
            for _, normalized in requests
        ])
        for (index, normalized), result in zip(requests, raw_results):
            if isinstance(result, PullError):
                results[index] = result
                continue
            try:
                encrypted_path = result.decode("ascii")
            except UnicodeDecodeError:
                results[index] = PullError("r2crypt.wasm returned invalid filename encoding")
                continue
            results[index] = self._cache_name(self._encrypted_path_cache, normalized, encrypted_path)
        return [result if result is not None else PullError("r2crypt batch result is missing") for result in results]

    def decrypt_contents_batch(self, encrypted_contents: list[bytes]) -> list[bytes | Exception]:
        results: list[bytes | Exception | None] = [None] * len(encrypted_contents)
        requests = []
        for index, data in enumerate(encrypted_contents):
            if not isinstance(data, bytes):
                data = bytes(data)
            if len(data) < HEADER_SIZE or data[: len(MAGIC)] != MAGIC:
                results[index] = PullError("not an rclone encrypted file")
                continue
            nonce = data[len(MAGIC) : HEADER_SIZE]
            requests.append((index, data, nonce))
        raw_results = self._run_requests([
            (WASM_OP_CONTENT_DECRYPT, data, nonce)
            for _, data, nonce in requests
        ])
        for (index, _, _), result in zip(requests, raw_results):
            results[index] = result
        return [result if result is not None else PullError("r2crypt batch result is missing") for result in results]

    def encrypt_contents_batch(self, plain_contents: list[bytes]) -> list[bytes | Exception]:
        normalized_contents = [data if isinstance(data, bytes) else bytes(data) for data in plain_contents]
        nonces = [os.urandom(24) for _ in normalized_contents]
        raw_results = self._run_requests([
            (WASM_OP_CONTENT_ENCRYPT, data, nonce)
            for data, nonce in zip(normalized_contents, nonces)
        ])
        results: list[bytes | Exception] = []
        for result, nonce in zip(raw_results, nonces):
            if isinstance(result, PullError):
                results.append(result)
                continue
            if len(result) < HEADER_SIZE or result[: len(MAGIC)] != MAGIC or result[len(MAGIC) : HEADER_SIZE] != nonce:
                results.append(PullError("r2crypt.wasm returned an invalid encrypted file"))
            else:
                results.append(result)
        return results

class PlainContent:
    def decrypt_content(self, data: bytes) -> bytes:
        return data

    def encrypt_content(self, data: bytes) -> bytes:
        return data

    def decrypt_contents_batch(self, encrypted_contents: list[bytes]) -> list[bytes]:
        return [self.decrypt_content(data) for data in encrypted_contents]

    def encrypt_contents_batch(self, plain_contents: list[bytes]) -> list[bytes]:
        return [self.encrypt_content(data) for data in plain_contents]
