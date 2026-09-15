from support import *
import ctypes
import shlex
import subprocess
import sys
import threading


class InfrastructureTests(unittest.TestCase):
    def setUp(self):
            self._ashell_test_temp = tempfile.TemporaryDirectory()
            self.addCleanup(self._ashell_test_temp.cleanup)
            lease_root = Path(self._ashell_test_temp.name)
            workspace = lease_root / "workspace"
            workspace.mkdir()
            patchers = [
                mock.patch.object(
                    WasmRcloneBase64,
                    "_ashell_manifest_path",
                    return_value=lease_root / "pending.json",
                ),
                mock.patch.object(
                    WasmRcloneBase64,
                    "_ashell_lock_path",
                    return_value=lease_root / "lease.lock",
                ),
                mock.patch.object(
                    WasmRcloneBase64,
                    "_ashell_workspace_path",
                    return_value=workspace,
                ),
            ]
            for patcher in patchers:
                patcher.start()
                self.addCleanup(patcher.stop)

    def test_r2_list_all_parses_and_pages_s3_xml(self):
            client = R2Client("https://<account-id>.r2.cloudflarestorage.com", "<bucket-name>", "key", "secret")
            calls = []
            pages = [
                b'''<ListBucketResult xmlns="http://s3.amazonaws.com/doc/2006-03-01/"><Contents><Key>one</Key><ETag>&quot;e1&quot;</ETag><Size>3</Size><LastModified>2023-11-14T22:13:20.000Z</LastModified></Contents><IsTruncated>true</IsTruncated><NextContinuationToken>next-token</NextContinuationToken></ListBucketResult>''',
                b'''<ListBucketResult><Contents><Key>two</Key><ETag>e2</ETag><Size>4</Size></Contents><IsTruncated>false</IsTruncated></ListBucketResult>''',
            ]

            def fake_request(method, key, query):
                calls.append((method, key, query))
                return pages[len(calls) - 1], None

            client._request = fake_request
            self.assertEqual(client.list_all("prefix/"), [
                {"key": "one", "etag": '"e1"', "size": 3, "lastModified": "2023-11-14T22:13:20.000Z"},
                {"key": "two", "etag": "e2", "size": 4, "lastModified": None},
            ])
            self.assertEqual(calls[0][2], {"list-type": "2", "prefix": "prefix/"})
            self.assertEqual(calls[1][2], {"list-type": "2", "prefix": "prefix/", "continuation-token": "next-token"})

    def test_aes_and_filename_roundtrip(self):
            key = bytes.fromhex("000102030405060708090a0b0c0d0e0f")
            plain = bytes.fromhex("00112233445566778899aabbccddeeff")
            self.assertEqual(_aes_block(plain, key).hex(), "69c4e0d86a7b0430d8cdb78070b4c55a")
            self.assertEqual(_aes_block(_aes_block(plain, key), key, True), plain)

            cipher = RcloneBase64("test-password")
            name = "深い階層/note 日本語.md"
            self.assertEqual(cipher.decrypt_path(cipher.encrypt_path(name)), name)

    def test_rclone_content_roundtrip_and_authentication(self):
            cipher = RcloneBase64("test-password")
            node_vector = bytes.fromhex(
                "52434c4f4e450000000102030405060708090a0b0c0d0e0f"
                "1011121314151617"
                "1d840608f1e4c1ee2dc861e09e08b19eca3219482673c21456f82d579c4e62e60c6f452aff0b"
            )
            self.assertEqual(cipher.decrypt_content(node_vector), bytes.fromhex("e697a5e69cace8aa9ee381ae4d61726b646f776e5c6e"))
            clear = ("日本語のMarkdown\n" * 20).encode("utf-8")
            encrypted = encrypt_content_for_test(clear, cipher, bytes(range(24)))
            self.assertEqual(cipher.decrypt_content(encrypted), clear)
            self.assertEqual(cipher.decrypt_content(cipher.encrypt_content(clear)), clear)
            tampered = bytearray(encrypted)
            tampered[-1] ^= 1
            with self.assertRaises(Exception):
                cipher.decrypt_content(bytes(tampered))

    def test_rclone_filename_components_are_cached(self):
            cipher = RcloneBase64("test-password")
            encrypted = cipher.encrypt_path("shared/note.md")

            with mock.patch.object(crypto_module, "_eme_transform", wraps=crypto_module._eme_transform) as transform:
                self.assertEqual(cipher.decrypt_path(encrypted), "shared/note.md")
                first_call_count = transform.call_count
                self.assertGreater(first_call_count, 0)
                self.assertEqual(cipher.decrypt_path(encrypted), "shared/note.md")
                self.assertEqual(transform.call_count, first_call_count)

    def test_filename_matches_node_vector(self):
            cipher = RcloneBase64("test-password")
            self.assertEqual(cipher.encrypt_path("深い階層/note 日本語.md"), "-onHdzFTWqw_CLt0KW16rw/GcYc3DaSITf6jaTJoLooEyruftqJY7KDGYnUwQy3MrA")

    def test_full_sync_uses_batch_crypto_hooks(self):
            class BatchSpyCipher(RcloneBase64):
                batch_enabled = True

                def __init__(self, password):
                    super().__init__(password)
                    self.calls = []

                def decrypt_paths_batch(self, values):
                    self.calls.append(("decrypt_paths", len(values)))
                    return super().decrypt_paths_batch(values)

                def decrypt_contents_batch(self, values):
                    self.calls.append(("decrypt_contents", len(values)))
                    return super().decrypt_contents_batch(values)

                def encrypt_paths_batch(self, values):
                    self.calls.append(("encrypt_paths", len(values)))
                    return super().encrypt_paths_batch(values)

                def encrypt_contents_batch(self, values):
                    self.calls.append(("encrypt_contents", len(values)))
                    return super().encrypt_contents_batch(values)

            with tempfile.TemporaryDirectory() as root:
                vault = Path(root) / "vault"
                state = Path(root) / "state.json"
                cipher = BatchSpyCipher("test-password")
                remote_key = cipher.encrypt_path("remote.md")
                remote = FakeRemote({
                    remote_key: RemoteObject(cipher.encrypt_content(b"remote\n"), "e1", {}),
                })
                result = execute_full_sync(
                    vault, state, remote.list, remote.get, remote.put, remote.delete,
                    cipher, apply=False, push=True,
                )
                self.assertTrue(result["ok"], result)
                self.assertIn(("decrypt_paths", 1), cipher.calls)
                self.assertIn(("decrypt_contents", 1), cipher.calls)

            with tempfile.TemporaryDirectory() as root:
                vault = Path(root) / "vault"
                vault.mkdir()
                (vault / "local.md").write_text("local\n", encoding="utf-8")
                state = Path(root) / "state.json"
                cipher = BatchSpyCipher("test-password")
                remote = FakeRemote({})
                result = execute_full_sync(
                    vault, state, remote.list, remote.get, remote.put, remote.delete,
                    cipher, apply=True, push=True, recheck_remote_before_apply=False,
                )
                self.assertTrue(result["ok"], result)
                self.assertIn(("encrypt_paths", 1), cipher.calls)
                self.assertIn(("encrypt_contents", 1), cipher.calls)

    def test_wasm_adapter_uses_binary_protocol_and_validates_encrypted_output(self):
            with tempfile.TemporaryDirectory() as root:
                wasm_path = Path(root) / "r2crypt.wasm"
                wasm_path.write_bytes(b"test placeholder")
                cipher = WasmRcloneBase64("test-password", wasm_path)
                nonces = [bytes(range(24)), bytes([7]) * 24]
                requests = []

                def fake_run(command, *, input, stdout, stderr, timeout, check):
                    self.assertEqual(command, [os.fspath(wasm_path), "--batch"])
                    output = bytearray()
                    offset = 0
                    while offset < len(input):
                        length = struct.unpack("<I", input[offset : offset + 4])[0]
                        offset += 4
                        request = input[offset : offset + length]
                        offset += length
                        requests.append(request)
                        if request[5] == WASM_OP_CONTENT_ENCRYPT:
                            value = MAGIC + request[86:110]
                        else:
                            value = f"encrypted-name-{len(requests)}".encode("ascii")
                        response = b"\x00" + value
                        output.extend(struct.pack("<I", len(response)) + response)
                    return mock.Mock(returncode=0, stdout=bytes(output), stderr=b"")

                with mock.patch.object(crypto_module.os, "urandom", side_effect=nonces):
                    with mock.patch.object(crypto_module.subprocess, "run", side_effect=fake_run) as run:
                        encrypted = cipher.encrypt_contents_batch([b"clear", b"clear-2"])
                        paths = cipher.encrypt_paths_batch(["nested/note.md", "other.md"])

                self.assertEqual(encrypted, [MAGIC + nonces[0], MAGIC + nonces[1]])
                self.assertEqual(paths, [b"encrypted-name-3".decode(), b"encrypted-name-4".decode()])
                self.assertEqual(len(run.call_args_list), 2)
                self.assertEqual(len(requests), 4)
                content_request, content_request_2, path_request, path_request_2 = requests
                self.assertEqual(content_request[:6], b"R2C1\x01\x01")
                self.assertEqual(content_request[6:38], cipher.data_key)
                self.assertEqual(content_request[38:70], cipher.name_key)
                self.assertEqual(content_request[70:86], cipher.name_tweak)
                self.assertEqual(content_request[86:110], nonces[0])
                self.assertEqual(content_request[110:], b"clear")
                self.assertEqual(content_request_2[110:], b"clear-2")
                self.assertEqual(path_request[5], WASM_OP_PATH_ENCRYPT)
                self.assertEqual(path_request[110:], b"nested/note.md")
                self.assertEqual(path_request_2[110:], b"other.md")
                self.assertEqual(cipher.diagnostics(), {
                    "batchInvocations": 2,
                    "workerStarts": 2,
                    "attemptedRequests": 4,
                    "successfulRequests": 4,
                    "successfulOperations": {
                        "contentEncrypt": 2,
                        "pathEncrypt": 2,
                    },
                })
                cipher.close()

    def test_wasm_adapter_can_use_a_shell_command_launcher(self):
            with tempfile.TemporaryDirectory() as root:
                wasm_path = Path(root) / "r2crypt.wasm"
                wasm_path.write_bytes(b"test placeholder")
                cipher = WasmRcloneBase64(
                    "test-password", wasm_path, wasm_command="wasm"
                )
                self.assertEqual(
                    cipher._command(),
                    ["wasm", os.fspath(wasm_path), "--batch"],
                )

    def test_wasm_adapter_defaults_to_wasm3_in_ashell(self):
            with tempfile.TemporaryDirectory() as root:
                wasm_path = Path(root) / "r2crypt.wasm"
                wasm_path.write_bytes(b"test placeholder")
                with mock.patch.object(crypto_module, "_running_in_ashell", return_value=True):
                    cipher = WasmRcloneBase64("test-password", wasm_path)
                    self.assertEqual(
                        cipher._ashell_launcher_description(),
                        "a-Shell ios_system pipeline/wasm3",
                    )

    def test_wasm_adapter_uses_ashell_ios_system_pipeline_completion_bridge(self):
            with tempfile.TemporaryDirectory() as root:
                wasm_path = Path(root) / "r2crypt.wasm"
                wasm_path.write_bytes(b"test placeholder")
                cipher = WasmRcloneBase64(
                    "test-password", wasm_path, wasm_command="wasm"
                )
                temporary_paths = []
                def fake_ios_system(command_buffer):
                    command = ctypes.string_at(command_buffer).decode("utf-8")
                    arguments = shlex.split(command)
                    self.assertEqual(arguments[0], "wasm")
                    self.assertEqual(arguments[1], os.fspath(wasm_path))
                    pipe_index = arguments.index("|")
                    self.assertEqual(arguments[pipe_index + 1], "dash")
                    self.assertEqual(arguments[pipe_index + 2], "-c")
                    input_path = arguments[arguments.index("<") + 1]
                    error_path = arguments[arguments.index("2>") + 1]
                    script = arguments[pipe_index + 3]
                    output_path = script.split("cat > ", 1)[1].split("; ", 1)[0].strip("'")
                    done_path = script.rsplit(" > ", 1)[1].strip("'")
                    temporary_paths.extend([input_path, output_path, error_path, done_path])
                    frame = Path(input_path).read_bytes()
                    request_length = struct.unpack("<I", frame[:4])[0]
                    request = frame[4 : 4 + request_length]
                    self.assertEqual(request[5], WASM_OP_PATH_ENCRYPT)
                    response = b"\x00encrypted-name"
                    Path(output_path).write_bytes(struct.pack("<I", len(response)) + response)
                    Path(error_path).write_bytes(b"")
                    Path(done_path).write_bytes(b"0\n")
                    return 0

                with mock.patch.object(crypto_module, "_running_in_ashell", return_value=True):
                    with mock.patch.object(
                        WasmRcloneBase64,
                        "_load_ios_system",
                        return_value=(ctypes, fake_ios_system),
                    ):
                        with mock.patch.object(crypto_module.subprocess, "run") as run:
                            self.assertEqual(
                                cipher.encrypt_paths_batch(["note.md"]),
                                ["encrypted-name"],
                            )
                            run.assert_not_called()
                self.assertEqual(len(temporary_paths), 4)
                self.assertTrue(all(not Path(path).exists() for path in temporary_paths))

    def test_wasm_adapter_falls_back_to_ashell_wasm3_when_jit_is_unavailable(self):
            with tempfile.TemporaryDirectory() as root:
                wasm_path = Path(root) / "r2crypt.wasm"
                wasm_path.write_bytes(b"test placeholder")
                cipher = WasmRcloneBase64(
                    "test-password", wasm_path, wasm_command="wasm"
                )
                commands = []

                def fake_ios_system(command_buffer):
                    command = ctypes.string_at(command_buffer).decode("utf-8")
                    arguments = shlex.split(command)
                    commands.append(arguments[0])
                    self.assertEqual(arguments[1], os.fspath(wasm_path))
                    input_path = arguments[arguments.index("<") + 1]
                    error_path = arguments[arguments.index("2>") + 1]
                    pipe_index = arguments.index("|")
                    self.assertEqual(arguments[pipe_index + 1], "dash")
                    script = arguments[pipe_index + 3]
                    output_path = script.split("cat > ", 1)[1].split("; ", 1)[0].strip("'")
                    done_path = script.rsplit(" > ", 1)[1].strip("'")
                    if arguments[0] == "wasm":
                        Path(output_path).write_bytes(b"")
                        Path(error_path).write_bytes(
                            b"The WebAssembly interpreter is not running (either crashed or not yet started).\n"
                        )
                        Path(done_path).write_bytes(b"1\n")
                        return 0
                    self.assertEqual(arguments[0], "wasm3")
                    frame = Path(input_path).read_bytes()
                    request_length = struct.unpack("<I", frame[:4])[0]
                    request = frame[4 : 4 + request_length]
                    self.assertEqual(request[5], WASM_OP_PATH_ENCRYPT)
                    response = b"\x00encrypted-name"
                    Path(output_path).write_bytes(struct.pack("<I", len(response)) + response)
                    Path(error_path).write_bytes(b"")
                    Path(done_path).write_bytes(b"0\n")
                    return 0

                with mock.patch.object(crypto_module, "_running_in_ashell", return_value=True):
                    with mock.patch.object(
                        WasmRcloneBase64,
                        "_load_ios_system",
                        return_value=(ctypes, fake_ios_system),
                    ):
                        self.assertEqual(
                            cipher.encrypt_paths_batch(["note.md"]),
                            ["encrypted-name"],
                        )
                        self.assertEqual(
                            cipher._ashell_launcher_description(),
                            "a-Shell ios_system pipeline/wasm3 fallback",
                        )
                self.assertEqual(commands, ["wasm", "wasm3"])
                self.assertTrue(cipher._ashell_runtime_fallback)

    def test_wasm_adapter_bounds_ashell_completion_wait_on_timeout(self):
            with tempfile.TemporaryDirectory() as root:
                wasm_path = Path(root) / "r2crypt.wasm"
                wasm_path.write_bytes(b"test placeholder")
                cipher = WasmRcloneBase64(
                    "test-password", wasm_path, wasm_command="wasm", timeout_seconds=0.01
                )
                other_cipher = WasmRcloneBase64(
                    "test-password", wasm_path, wasm_command="wasm", timeout_seconds=0.01
                )
                temporary_paths = []

                def fake_ios_system(command_buffer):
                    command = ctypes.string_at(command_buffer).decode("utf-8")
                    arguments = shlex.split(command)
                    self.assertEqual(arguments[0], "wasm")
                    input_path = arguments[arguments.index("<") + 1]
                    error_path = arguments[arguments.index("2>") + 1]
                    pipe_index = arguments.index("|")
                    script = arguments[pipe_index + 3]
                    output_path = script.split("cat > ", 1)[1].split("; ", 1)[0].strip("'")
                    done_path = script.rsplit(" > ", 1)[1].strip("'")
                    temporary_paths.extend([input_path, output_path, error_path, done_path])
                    Path(error_path).write_bytes(b"")
                    Path(output_path).write_bytes(b"")
                    return 0

                with mock.patch.object(crypto_module, "_running_in_ashell", return_value=True):
                    with mock.patch.object(
                        WasmRcloneBase64,
                        "_load_ios_system",
                        return_value=(ctypes, fake_ios_system),
                    ):
                        with self.assertRaisesRegex(PullError, "timed out"):
                            cipher.encrypt_paths_batch(["note.md"])
                        self.assertTrue(cipher._ashell_command_pending)
                        self.assertTrue(WasmRcloneBase64._ashell_manifest_path().exists())
                        with self.assertRaisesRegex(PullError, "did not report completion"):
                            other_cipher.encrypt_paths_batch(["note.md"])
                        Path(temporary_paths[-1]).write_bytes(b"0\n")
                        self.assertTrue(other_cipher._reap_ashell_command())
                        self.assertFalse(WasmRcloneBase64._ashell_manifest_path().exists())
                cipher._ashell_command_pending = False
                cipher._ashell_pending_paths = None
                cipher._ashell_pending_manifest = None

    def test_wasm_adapter_does_not_block_on_ashell_launcher(self):
            with tempfile.TemporaryDirectory() as root:
                wasm_path = Path(root) / "r2crypt.wasm"
                wasm_path.write_bytes(b"test placeholder")
                cipher = WasmRcloneBase64(
                    "test-password", wasm_path, wasm_command="wasm", timeout_seconds=0.02
                )
                temporary_paths = []
                entered = threading.Event()
                release = threading.Event()
                launcher_finished = threading.Event()

                def fake_ios_system(command_buffer):
                    command = ctypes.string_at(command_buffer).decode("utf-8")
                    arguments = shlex.split(command)
                    input_path = arguments[arguments.index("<") + 1]
                    error_path = arguments[arguments.index("2>") + 1]
                    pipe_index = arguments.index("|")
                    script = arguments[pipe_index + 3]
                    output_path = script.split("cat > ", 1)[1].split("; ", 1)[0].strip("'")
                    done_path = script.rsplit(" > ", 1)[1].strip("'")
                    temporary_paths.extend([input_path, output_path, error_path, done_path])
                    Path(output_path).write_bytes(b"")
                    Path(error_path).write_bytes(b"")
                    entered.set()
                    release.wait(1)
                    launcher_finished.set()
                    return 0

                with mock.patch.object(crypto_module, "_running_in_ashell", return_value=True):
                    with mock.patch.object(
                        WasmRcloneBase64,
                        "_load_ios_system",
                        return_value=(ctypes, fake_ios_system),
                    ):
                        with self.assertRaisesRegex(PullError, "did not return"):
                            cipher.encrypt_paths_batch(["note.md"])
                self.assertTrue(entered.is_set())
                self.assertTrue(cipher._ashell_command_pending)
                release.set()
                self.assertTrue(launcher_finished.wait(1))
                Path(temporary_paths[-1]).write_bytes(b"0\n")
                self.assertTrue(cipher._reap_ashell_command())
                self.assertFalse(WasmRcloneBase64._ashell_manifest_path().exists())

    def test_wasm_adapter_keeps_ashell_lease_after_interrupt(self):
            with tempfile.TemporaryDirectory() as root:
                wasm_path = Path(root) / "r2crypt.wasm"
                wasm_path.write_bytes(b"test placeholder")
                cipher = WasmRcloneBase64(
                    "test-password", wasm_path, wasm_command="wasm", timeout_seconds=1
                )
                temporary_paths = []

                def fake_ios_system(command_buffer):
                    command = ctypes.string_at(command_buffer).decode("utf-8")
                    arguments = shlex.split(command)
                    input_path = arguments[arguments.index("<") + 1]
                    error_path = arguments[arguments.index("2>") + 1]
                    pipe_index = arguments.index("|")
                    script = arguments[pipe_index + 3]
                    output_path = script.split("cat > ", 1)[1].split("; ", 1)[0].strip("'")
                    done_path = script.rsplit(" > ", 1)[1].strip("'")
                    temporary_paths.extend([input_path, output_path, error_path, done_path])
                    Path(output_path).write_bytes(b"")
                    Path(error_path).write_bytes(b"")
                    return 0

                with mock.patch.object(crypto_module, "_running_in_ashell", return_value=True):
                    with mock.patch.object(
                        WasmRcloneBase64,
                        "_load_ios_system",
                        return_value=(ctypes, fake_ios_system),
                    ):
                        with mock.patch.object(
                            crypto_module.time, "sleep", side_effect=KeyboardInterrupt
                        ):
                            with self.assertRaises(KeyboardInterrupt):
                                cipher.encrypt_paths_batch(["note.md"])
                self.assertTrue(cipher._ashell_command_pending)
                self.assertTrue(WasmRcloneBase64._ashell_manifest_path().exists())
                self.assertTrue(all(Path(path).exists() for path in temporary_paths))
                Path(temporary_paths[-1]).write_bytes(b"0\n")
                self.assertTrue(cipher._reap_ashell_command())
                self.assertFalse(WasmRcloneBase64._ashell_manifest_path().exists())

    def test_wasm_adapter_rejects_legacy_or_arbitrary_manifest_paths(self):
            with tempfile.TemporaryDirectory() as root:
                wasm_path = Path(root) / "r2crypt.wasm"
                wasm_path.write_bytes(b"test placeholder")
                outside = Path(root) / "must-survive.txt"
                outside.write_bytes(b"keep")
                WasmRcloneBase64._ashell_manifest_path().write_text(json.dumps({
                    "version": 1,
                    "paths": [os.fspath(outside)],
                    "donePath": os.fspath(outside),
                }), encoding="utf-8")
                cipher = WasmRcloneBase64("test-password", wasm_path, wasm_command="wasm")
                self.assertFalse(cipher._reap_ashell_command())
                self.assertTrue(outside.exists())
                self.assertTrue(WasmRcloneBase64.recover_ashell_lease())
                self.assertTrue(outside.exists())
                self.assertFalse(WasmRcloneBase64._ashell_manifest_path().exists())
                orphan = WasmRcloneBase64._ashell_workspace_path() / ("a" * 32)
                orphan.mkdir()
                for name in ("input", "output", "error", "done"):
                    (orphan / name).write_bytes(b"orphan")
                self.assertTrue(cipher._reap_ashell_command())
                self.assertFalse(orphan.exists())

    def test_ashell_lease_lock_is_bounded_across_python_processes(self):
            lock_path = Path(self._ashell_test_temp.name) / "cross-process.lock"
            package_root = Path(__file__).resolve().parents[2] / "py"
            child = (
                "import pathlib, sys\n"
                "sys.path.insert(0, sys.argv[2])\n"
                "from r2sync.crypto import WasmRcloneBase64\n"
                "WasmRcloneBase64._ashell_lock_path = "
                "staticmethod(lambda: pathlib.Path(sys.argv[1]))\n"
                "try:\n"
                "    with WasmRcloneBase64._ashell_lease_lock():\n"
                "        print('acquired')\n"
                "except Exception as error:\n"
                "    print(type(error).__name__)"
            )
            with mock.patch.object(
                WasmRcloneBase64, "_ashell_lock_path", return_value=lock_path
            ):
                with WasmRcloneBase64._ashell_lease_lock():
                    result = subprocess.run(
                        [sys.executable, "-c", child, os.fspath(lock_path), os.fspath(package_root)],
                        capture_output=True,
                        text=True,
                        timeout=5,
                        check=False,
                    )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertNotIn("acquired", result.stdout)
            self.assertIn("PullError", result.stdout)

    def test_completed_ashell_manifest_can_be_reaped_by_another_process(self):
            package_root = Path(__file__).resolve().parents[2] / "py"
            job_id = None
            paths = None
            with WasmRcloneBase64._ashell_lease_lock():
                job_id, paths = WasmRcloneBase64._create_ashell_job()
                WasmRcloneBase64._create_ashell_job_files(paths)
                Path(paths[-1]).write_bytes(b"0\n")
                owner = object.__new__(WasmRcloneBase64)
                owner._ashell_pending_manifest = None
                owner._claim_ashell_manifest_locked(job_id)

            child = (
                "import pathlib, sys\n"
                "sys.path.insert(0, sys.argv[4])\n"
                "from r2sync.crypto import WasmRcloneBase64\n"
                "WasmRcloneBase64._ashell_manifest_path = "
                "staticmethod(lambda: pathlib.Path(sys.argv[1]))\n"
                "WasmRcloneBase64._ashell_lock_path = "
                "staticmethod(lambda: pathlib.Path(sys.argv[2]))\n"
                "WasmRcloneBase64._ashell_workspace_path = "
                "staticmethod(lambda: pathlib.Path(sys.argv[3]))\n"
                "obj = object.__new__(WasmRcloneBase64)\n"
                "obj._ashell_command_pending = False\n"
                "obj._ashell_pending_job_id = None\n"
                "obj._ashell_pending_paths = None\n"
                "print(obj._reap_ashell_command())\n"
            )
            manifest_path = WasmRcloneBase64._ashell_manifest_path()
            lock_path = WasmRcloneBase64._ashell_lock_path()
            workspace = WasmRcloneBase64._ashell_workspace_path()
            result = subprocess.run(
                [
                    sys.executable,
                    "-c",
                    child,
                    os.fspath(manifest_path),
                    os.fspath(lock_path),
                    os.fspath(workspace),
                    os.fspath(package_root),
                ],
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(result.stdout.strip(), "True")
            self.assertFalse(manifest_path.exists())
            self.assertFalse(Path(paths[0]).parent.exists())

    def test_apply_is_atomic_and_restores_mtime(self):
            with tempfile.TemporaryDirectory() as root:
                vault = Path(root) / "vault"
                state = Path(root) / "app-data" / "state.json"
                remote = FakeRemote({"note": RemoteObject("新しい内容\n".encode(), '"etag-1"', {"mtime": "1700000000"})})
                result = execute_probe(vault, state, [{"path": "深い/note.md", "key": "note"}], remote.get, PlainContent(), apply=True)
                self.assertTrue(result["ok"])
                target = vault / "深い" / "note.md"
                self.assertEqual(target.read_text(encoding="utf-8"), "新しい内容\n")
                self.assertAlmostEqual(target.stat().st_mtime, 1700000000, delta=0.01)
                entries = load_state(state)
                self.assertEqual(entries["深い/note.md"]["remoteETag"], '"etag-1"')
                self.assertEqual(entries["深い/note.md"]["localContentHash"], hashlib.sha256(target.read_bytes()).hexdigest())
                self.assertFalse(any(path.name.startswith(".r2-sync-") for path in target.parent.iterdir()))


if __name__ == "__main__":
    unittest.main()
