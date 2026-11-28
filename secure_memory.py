"""Authenticated local memory storage using a local key file and OpenSSL."""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Any

FORMAT = "shopping-agent-memory-v1"
LEGACY_KEYCHAIN_SERVICE = "shopingAgent.shopping-memory"


class SecureStorageError(RuntimeError):
    pass


def _master_key(key_path: Path, *, create: bool) -> bytes:
    """Load a 256-bit local key, creating it only during a write."""
    if key_path.exists():
        try:
            key = key_path.read_bytes()
        except OSError as exc:
            raise SecureStorageError("无法读取本地购物记忆密钥。") from exc
        if len(key) != 32:
            raise SecureStorageError("本地购物记忆密钥长度错误；已停止读取，未重建密钥。")
        try:
            os.chmod(key_path, 0o600)
        except OSError:
            pass
        return key
    if not create:
        raise SecureStorageError("找不到本地购物记忆密钥；为避免丢失数据，未重建密钥。")

    key_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    key = os.urandom(32)
    fd, tmp_name = tempfile.mkstemp(prefix=".key-", suffix=".tmp", dir=key_path.parent)
    try:
        with os.fdopen(fd, "wb") as handle:
            os.fchmod(handle.fileno(), 0o600)
            handle.write(key)
            handle.flush()
            os.fsync(handle.fileno())
        try:
            # Hard-link is exclusive: concurrent first writes cannot replace a key.
            os.link(tmp_name, key_path)
            return key
        except FileExistsError:
            winner = key_path.read_bytes()
            if len(winner) != 32:
                raise SecureStorageError("本地购物记忆密钥长度错误；已停止读取，未重建密钥。")
            return winner
    except OSError as exc:
        raise SecureStorageError("无法创建本地购物记忆密钥。") from exc
    finally:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)


def _legacy_keychain_key() -> bytes | None:
    """Read the previous Keychain key only to migrate an existing demo store."""
    if os.name != "posix" or not hasattr(os, "uname") or os.uname().sysname != "Darwin":
        return None
    security = shutil.which("security")
    if not security:
        return None
    found = subprocess.run([security, "find-generic-password", "-s", LEGACY_KEYCHAIN_SERVICE,
                            "-a", str(os.getuid()), "-w"],
                           capture_output=True, text=True, check=False)
    if found.returncode != 0:
        missing = any(marker in (found.stderr + found.stdout).lower()
                      for marker in ("could not be found", "item not found", "specified item could not be found"))
        if missing:
            return None
        raise SecureStorageError("无法读取旧版 Keychain 密钥；旧记忆文件未修改。")
    try:
        key = bytes.fromhex(found.stdout.strip())
    except ValueError as exc:
        raise SecureStorageError("旧版 Keychain 密钥格式错误；旧记忆文件未修改。") from exc
    if len(key) != 32:
        raise SecureStorageError("旧版 Keychain 密钥长度错误；旧记忆文件未修改。")
    return key


def _openssl(data: bytes, key: bytes, *, decrypt: bool) -> bytes:
    openssl = shutil.which("openssl")
    if not openssl:
        raise SecureStorageError("找不到 OpenSSL，无法加密或解密购物记忆。")
    read_fd, write_fd = os.pipe()
    mode = "-d" if decrypt else "-e"
    try:
        process = subprocess.Popen(
            [openssl, "enc", "-aes-256-cbc", "-pbkdf2", "-iter", "200000", "-md", "sha256",
             mode, "-salt", "-pass", f"fd:{read_fd}"],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            pass_fds=(read_fd,),
        )
        os.close(read_fd)
        read_fd = -1
        os.write(write_fd, key.hex().encode("ascii") + b"\n")
        os.close(write_fd)
        write_fd = -1
        output, error = process.communicate(data)
        if process.returncode != 0:
            raise SecureStorageError("记忆加密/解密失败：" + error.decode("utf-8", "replace").strip())
        return output
    finally:
        if read_fd >= 0:
            os.close(read_fd)
        if write_fd >= 0:
            os.close(write_fd)


def encrypt_memory(memory: dict[str, Any], key: bytes) -> bytes:
    if len(key) != 32:
        raise SecureStorageError("购物记忆密钥必须是 256 位。")
    plaintext = json.dumps(memory, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    ciphertext = _openssl(plaintext, key, decrypt=False)
    mac_key = hmac.new(key, b"shopping-memory-mac-v1", hashlib.sha256).digest()
    envelope = {
        "format": FORMAT,
        "ciphertext": base64.b64encode(ciphertext).decode("ascii"),
        "hmac_sha256": hmac.new(mac_key, ciphertext, hashlib.sha256).hexdigest(),
    }
    return json.dumps(envelope, separators=(",", ":")).encode("utf-8")


def decrypt_memory(blob: bytes, key: bytes) -> dict[str, Any]:
    if len(key) != 32:
        raise SecureStorageError("购物记忆密钥必须是 256 位。")
    try:
        envelope = json.loads(blob.decode("utf-8"))
        if envelope.get("format") != FORMAT:
            raise SecureStorageError("记忆文件格式或版本不受支持。")
        ciphertext = base64.b64decode(envelope["ciphertext"], validate=True)
        supplied_mac = envelope["hmac_sha256"]
    except (UnicodeDecodeError, json.JSONDecodeError, KeyError, ValueError, TypeError) as exc:
        if isinstance(exc, SecureStorageError):
            raise
        raise SecureStorageError("加密记忆文件损坏或格式无效。") from exc
    mac_key = hmac.new(key, b"shopping-memory-mac-v1", hashlib.sha256).digest()
    expected = hmac.new(mac_key, ciphertext, hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected, str(supplied_mac)):
        raise SecureStorageError("记忆完整性校验失败；为避免丢失或误读数据，已停止加载。")
    try:
        payload = json.loads(_openssl(ciphertext, key, decrypt=True).decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise SecureStorageError("解密后的记忆内容无效。") from exc
    if not isinstance(payload, dict):
        raise SecureStorageError("记忆文件根节点必须是对象。")
    return payload


def write_secure(path: Path, memory: dict[str, Any], key: bytes | None = None) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    try:
        os.chmod(path.parent, 0o700)
    except OSError:
        pass
    key = key or _master_key(path.parent / "memory.key", create=True)
    blob = encrypt_memory(memory, key)
    fd, tmp_name = tempfile.mkstemp(prefix=".memory-", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as handle:
            os.fchmod(handle.fileno(), 0o600)
            handle.write(blob)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, path)
        os.chmod(path, 0o600)
    finally:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)


def read_secure(path: Path, key: bytes | None = None) -> dict[str, Any]:
    blob = path.read_bytes()
    if key is not None:
        return decrypt_memory(blob, key)
    key_path = path.parent / "memory.key"
    if key_path.exists():
        return decrypt_memory(blob, _master_key(key_path, create=False))

    legacy_key = _legacy_keychain_key()
    if legacy_key is None:
        raise SecureStorageError("找不到本地密钥或可用的旧版 macOS Keychain 密钥；记忆文件未修改。")
    # Decrypt fully before creating/replacing anything. If validation fails, the
    # old ciphertext remains untouched and the caller receives the error.
    memory = decrypt_memory(blob, legacy_key)
    new_key = _master_key(key_path, create=True)
    write_secure(path, memory, key=new_key)
    return memory
