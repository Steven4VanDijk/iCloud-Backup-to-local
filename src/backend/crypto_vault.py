"""AES-256-GCM authenticated encryption & macOS Keychain master key vault."""

from __future__ import annotations

import base64
import ctypes
import hashlib
import hmac
import os
import shutil
import tempfile
from pathlib import Path
from typing import Optional

import keyring


KEYCHAIN_SERVICE = "iCloudVault-MasterKey"
KEYCHAIN_ACCOUNT = "vault-aes256-master-key"
MAGIC_PREFIX = b"ICV1"  # 4B magic + 12B nonce + 16B tag + ciphertext

_LIBCRYPTO: Optional[ctypes.CDLL] = None


def _get_libcrypto() -> ctypes.CDLL:
    global _LIBCRYPTO
    if _LIBCRYPTO is not None:
        return _LIBCRYPTO
    candidates = [
        "/opt/homebrew/opt/openssl@3/lib/libcrypto.3.dylib",
        "/usr/local/opt/openssl@3/lib/libcrypto.3.dylib",
        "/usr/lib/libcrypto.dylib",
    ]
    for path in candidates:
        if os.path.exists(path):
            lib = ctypes.CDLL(path)
            lib.EVP_CIPHER_CTX_new.restype = ctypes.c_void_p
            lib.EVP_CIPHER_CTX_free.argtypes = [ctypes.c_void_p]
            lib.EVP_aes_256_gcm.restype = ctypes.c_void_p
            lib.EVP_EncryptInit_ex.argtypes = [
                ctypes.c_void_p,
                ctypes.c_void_p,
                ctypes.c_void_p,
                ctypes.c_char_p,
                ctypes.c_char_p,
            ]
            lib.EVP_EncryptUpdate.argtypes = [
                ctypes.c_void_p,
                ctypes.c_void_p,
                ctypes.POINTER(ctypes.c_int),
                ctypes.c_char_p,
                ctypes.c_int,
            ]
            lib.EVP_EncryptFinal_ex.argtypes = [
                ctypes.c_void_p,
                ctypes.c_void_p,
                ctypes.POINTER(ctypes.c_int),
            ]
            lib.EVP_CIPHER_CTX_ctrl.argtypes = [
                ctypes.c_void_p,
                ctypes.c_int,
                ctypes.c_int,
                ctypes.c_void_p,
            ]
            lib.EVP_DecryptInit_ex.argtypes = [
                ctypes.c_void_p,
                ctypes.c_void_p,
                ctypes.c_void_p,
                ctypes.c_char_p,
                ctypes.c_char_p,
            ]
            lib.EVP_DecryptUpdate.argtypes = [
                ctypes.c_void_p,
                ctypes.c_void_p,
                ctypes.POINTER(ctypes.c_int),
                ctypes.c_char_p,
                ctypes.c_int,
            ]
            lib.EVP_DecryptFinal_ex.argtypes = [
                ctypes.c_void_p,
                ctypes.c_void_p,
                ctypes.POINTER(ctypes.c_int),
            ]
            _LIBCRYPTO = lib
            return lib
    raise RuntimeError("OpenSSL libcrypto not found for AES-256-GCM encryption")


def enforce_private_permissions(path: Path, is_dir: bool = False) -> None:
    """Lock sensitive vault files/directories strictly to owner (0700 dirs, 0600 files)."""
    try:
        os.chmod(path, 0o700 if is_dir else 0o600)
    except OSError:
        pass


def get_or_create_master_key(fallback_dir: Path) -> bytes:
    """Load 256-bit AES master key from macOS Keychain, generating & storing it on first run."""
    # Allow isolated per-test data dirs to stay self-contained without polluting user Keychain
    if os.environ.get("ICLOUD_VAULT_DATA_DIR"):
        key_file = fallback_dir / ".vault_test.key"
        if key_file.is_file():
            raw = bytes.fromhex(key_file.read_text(encoding="utf-8").strip())
            if len(raw) == 32:
                return raw
        key = os.urandom(32)
        fallback_dir.mkdir(parents=True, exist_ok=True)
        enforce_private_permissions(fallback_dir, is_dir=True)
        key_file.write_text(key.hex(), encoding="utf-8")
        enforce_private_permissions(key_file, is_dir=False)
        return key

    try:
        existing = keyring.get_password(KEYCHAIN_SERVICE, KEYCHAIN_ACCOUNT)
        if existing:
            raw = bytes.fromhex(existing.strip())
            if len(raw) == 32:
                return raw
    except Exception:
        pass

    key = os.urandom(32)
    try:
        keyring.set_password(KEYCHAIN_SERVICE, KEYCHAIN_ACCOUNT, key.hex())
        return key
    except Exception:
        # Strict 0600 fallback only if login Keychain is locked/unavailable
        key_file = fallback_dir / ".vault_master.key"
        fallback_dir.mkdir(parents=True, exist_ok=True)
        enforce_private_permissions(fallback_dir, is_dir=True)
        if key_file.is_file():
            raw = bytes.fromhex(key_file.read_text(encoding="utf-8").strip())
            if len(raw) == 32:
                return raw
        key_file.write_text(key.hex(), encoding="utf-8")
        enforce_private_permissions(key_file, is_dir=False)
        return key


def aes_gcm_encrypt(key: bytes, plaintext: bytes, aad: bytes = b"") -> bytes:
    """Encrypt bytes with AES-256-GCM (12B nonce + 16B tag + ciphertext)."""
    lib = _get_libcrypto()
    nonce = os.urandom(12)
    ctx = lib.EVP_CIPHER_CTX_new()
    if not ctx:
        raise RuntimeError("Failed to allocate cipher context")
    try:
        if lib.EVP_EncryptInit_ex(ctx, lib.EVP_aes_256_gcm(), None, key, nonce) != 1:
            raise RuntimeError("EVP_EncryptInit_ex failed")
        olen = ctypes.c_int()
        if aad:
            if lib.EVP_EncryptUpdate(ctx, None, ctypes.byref(olen), aad, len(aad)) != 1:
                raise RuntimeError("EVP_EncryptUpdate AAD failed")
        out_buf = ctypes.create_string_buffer(len(plaintext) + 16)
        ct_len = 0
        if plaintext:
            if lib.EVP_EncryptUpdate(ctx, out_buf, ctypes.byref(olen), plaintext, len(plaintext)) != 1:
                raise RuntimeError("EVP_EncryptUpdate failed")
            ct_len = olen.value
        flen = ctypes.c_int()
        final_ptr = ctypes.cast(ctypes.byref(out_buf, ct_len), ctypes.c_void_p)
        if lib.EVP_EncryptFinal_ex(ctx, final_ptr, ctypes.byref(flen)) != 1:
            raise RuntimeError("EVP_EncryptFinal_ex failed")
        tag = ctypes.create_string_buffer(16)
        if lib.EVP_CIPHER_CTX_ctrl(ctx, 0x10, 16, tag) != 1:
            raise RuntimeError("EVP_CTRL_GCM_GET_TAG failed")
        ciphertext = out_buf.raw[: ct_len + flen.value]
        return MAGIC_PREFIX + nonce + tag.raw + ciphertext
    finally:
        lib.EVP_CIPHER_CTX_free(ctx)


def aes_gcm_decrypt(key: bytes, blob: bytes, aad: bytes = b"") -> bytes:
    """Decrypt and verify AES-256-GCM payload; raises ValueError on tampering or bad key."""
    if len(blob) < 32 or not blob.startswith(MAGIC_PREFIX):
        raise ValueError("Invalid encrypted vault blob")
    nonce = blob[4:16]
    tag = blob[16:32]
    ciphertext = blob[32:]

    lib = _get_libcrypto()
    ctx = lib.EVP_CIPHER_CTX_new()
    if not ctx:
        raise RuntimeError("Failed to allocate cipher context")
    try:
        if lib.EVP_DecryptInit_ex(ctx, lib.EVP_aes_256_gcm(), None, key, nonce) != 1:
            raise ValueError("EVP_DecryptInit_ex failed")
        olen = ctypes.c_int()
        if aad:
            if lib.EVP_DecryptUpdate(ctx, None, ctypes.byref(olen), aad, len(aad)) != 1:
                raise ValueError("EVP_DecryptUpdate AAD failed")
        out_buf = ctypes.create_string_buffer(len(ciphertext) + 16)
        pt_len = 0
        if ciphertext:
            if lib.EVP_DecryptUpdate(ctx, out_buf, ctypes.byref(olen), ciphertext, len(ciphertext)) != 1:
                raise ValueError("EVP_DecryptUpdate failed")
            pt_len = olen.value
        tag_buf = ctypes.create_string_buffer(tag, 16)
        if lib.EVP_CIPHER_CTX_ctrl(ctx, 0x11, 16, tag_buf) != 1:
            raise ValueError("EVP_CTRL_GCM_SET_TAG failed")
        flen = ctypes.c_int()
        final_ptr = ctypes.cast(ctypes.byref(out_buf, pt_len), ctypes.c_void_p)
        if lib.EVP_DecryptFinal_ex(ctx, final_ptr, ctypes.byref(flen)) != 1:
            raise ValueError("Authentication tag verification failed (data tampered or wrong key)")
        return out_buf.raw[: pt_len + flen.value]
    finally:
        lib.EVP_CIPHER_CTX_free(ctx)


class CryptoVault:
    """Encrypts sensitive fields, cookies, and session tokens at rest."""

    def __init__(self, vault_dir: Path) -> None:
        self.vault_dir = vault_dir
        self.vault_dir.mkdir(parents=True, exist_ok=True)
        enforce_private_permissions(self.vault_dir, is_dir=True)
        self._key = get_or_create_master_key(vault_dir)

    def encrypt_str(self, value: str, context: str = "") -> str:
        if value == "":
            return ""
        blob = aes_gcm_encrypt(self._key, value.encode("utf-8"), context.encode("utf-8"))
        return "enc:" + base64.urlsafe_b64encode(blob).decode("ascii")

    def decrypt_str(self, stored: str, context: str = "") -> str:
        if not stored:
            return ""
        if not stored.startswith("enc:"):
            return stored
        blob = base64.urlsafe_b64decode(stored[4:].encode("ascii"))
        return aes_gcm_decrypt(self._key, blob, context.encode("utf-8")).decode("utf-8")

    def blind_index(self, value: str) -> str:
        """Deterministic keyed HMAC-SHA256 for unique lookups without exposing plaintext."""
        return hmac.new(self._key, value.strip().lower().encode("utf-8"), hashlib.sha256).hexdigest()

    def seal_cookie_dir(self, sealed_dir: Path, plain_dir: Path) -> None:
        """Encrypt all session/cookie files from plain_dir into sealed_dir/*.vault and scrub plain_dir."""
        sealed_dir.mkdir(parents=True, exist_ok=True)
        enforce_private_permissions(sealed_dir, is_dir=True)
        if not plain_dir.is_dir():
            return
        for entry in plain_dir.iterdir():
            if not entry.is_file() or entry.name.endswith(".vault"):
                continue
            raw = entry.read_bytes()
            enc = aes_gcm_encrypt(self._key, raw, entry.name.encode("utf-8"))
            out_file = sealed_dir / f"{entry.name}.vault"
            out_file.write_bytes(enc)
            enforce_private_permissions(out_file, is_dir=False)
            self._shred_file(entry)

    def unseal_to_runtime_dir(self, sealed_dir: Path) -> Path:
        """Decrypt *.vault session files into an ephemeral 0700 runtime directory."""
        runtime_dir = Path(tempfile.mkdtemp(prefix="icv_sess_"))
        enforce_private_permissions(runtime_dir, is_dir=True)
        if not sealed_dir.is_dir():
            return runtime_dir
        for entry in sealed_dir.iterdir():
            if not entry.is_file():
                continue
            if entry.name.endswith(".vault"):
                orig_name = entry.name[:-6]
                try:
                    raw = aes_gcm_decrypt(self._key, entry.read_bytes(), orig_name.encode("utf-8"))
                except ValueError:
                    continue
                target = runtime_dir / orig_name
                target.write_bytes(raw)
                enforce_private_permissions(target, is_dir=False)
            else:
                # Migrate any legacy unsealed cookie file transparently into sealed storage
                raw = entry.read_bytes()
                enc = aes_gcm_encrypt(self._key, raw, entry.name.encode("utf-8"))
                out_file = sealed_dir / f"{entry.name}.vault"
                out_file.write_bytes(enc)
                enforce_private_permissions(out_file, is_dir=False)
                target = runtime_dir / entry.name
                target.write_bytes(raw)
                enforce_private_permissions(target, is_dir=False)
                self._shred_file(entry)
        return runtime_dir

    def wipe_runtime_dir(self, runtime_dir: Path) -> None:
        if not runtime_dir.exists():
            return
        for entry in runtime_dir.rglob("*"):
            if entry.is_file():
                self._shred_file(entry)
        shutil.rmtree(runtime_dir, ignore_errors=True)

    @staticmethod
    def _shred_file(path: Path) -> None:
        try:
            size = path.stat().st_size
            if size > 0:
                with open(path, "r+b") as f:
                    f.write(os.urandom(size))
                    f.flush()
            path.unlink()
        except OSError:
            try:
                path.unlink()
            except OSError:
                pass
