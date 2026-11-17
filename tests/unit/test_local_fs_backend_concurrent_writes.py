"""Concurrent write_json to one key must not fail (2026-11-17).

Dreaming indexes clusters in worker threads; with a shared '<name>.tmp' the second
writer's rename raised ENOENT and multi-model storage logged 'falling back'.
"""
import threading

from mojo_memory.storage.local_fs_backend import LocalFileStorageBackend


def test_parallel_writes_to_same_key_all_succeed(tmp_path):
    backend = LocalFileStorageBackend(tmp_path)
    errors = []

    def writer(n):
        try:
            for i in range(30):
                backend.write_json("roles/x/knowledge.json", {"n": n, "i": i, "pad": "x" * 20000})
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=writer, args=(n,)) for n in range(6)]
    [t.start() for t in threads]
    [t.join() for t in threads]

    assert errors == []
    assert backend.read_json("roles/x/knowledge.json")["i"] == 29
    assert not list((tmp_path / "roles" / "x").glob("*.tmp"))
