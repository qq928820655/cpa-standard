"""
Key 账户登录密码的可逆加密工具。

设计：
- 口令不保存；只保存 scrypt 盐/KDF 参数和 X25519 公钥。
- 私钥仅在输入口令时派生到内存；可选按管理员会话短期缓存（默认 1 小时）。
- 每个密码用 X25519 SealedBox 加密，密文格式 enc:v1:<base64>。
- 口令丢失不可恢复；修改口令必须重新加密全部密文。
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import secrets
import threading
import time
from typing import Any, Optional

from nacl.exceptions import CryptoError
from nacl.public import PrivateKey, PublicKey, SealedBox

ENC_PREFIX = "enc:v1:"
VERIFIER_TEXT = "cpa-password-encryption-v1"
DEFAULT_KDF_PARAMS = {"n": 32768, "r": 8, "p": 1, "dklen": 32}
UNLOCK_TTL_SECONDS = 3600

_UNLOCKED: dict[str, tuple[bytes, float]] = {}
_SERVICE_UNLOCKED: Optional[tuple[bytes, float]] = None
_UNLOCK_LOCK = threading.Lock()


class PasswordCryptoError(Exception):
    pass


class InvalidPassphrase(PasswordCryptoError):
    pass


class EncryptionNotConfigured(PasswordCryptoError):
    pass


def b64e(value: bytes) -> str:
    return base64.b64encode(value).decode("ascii")


def b64d(value: str) -> bytes:
    return base64.b64decode(value.encode("ascii"))


def is_encrypted(value: Any) -> bool:
    return isinstance(value, str) and value.startswith(ENC_PREFIX)


def _kdf_params(config: dict) -> dict:
    params = dict(DEFAULT_KDF_PARAMS)
    raw = config.get("kdf_params")
    if isinstance(raw, str):
        import json
        try:
            raw = json.loads(raw)
        except Exception:
            raw = None
    if isinstance(raw, dict):
        for key in ("n", "r", "p", "dklen"):
            if key in raw:
                params[key] = int(raw[key])
    return params


def derive_seed(passphrase: str, salt: bytes, params: dict) -> bytes:
    if not passphrase:
        raise InvalidPassphrase("口令不能为空")
    n = int(params.get("n", DEFAULT_KDF_PARAMS["n"]))
    r = int(params.get("r", DEFAULT_KDF_PARAMS["r"]))
    p = int(params.get("p", DEFAULT_KDF_PARAMS["p"]))
    dklen = int(params.get("dklen", DEFAULT_KDF_PARAMS["dklen"]))
    # 防御异常大的参数导致内存/CPU 爆炸；配置由管理员写入
    if n < 2 or n > 2 ** 20 or r < 1 or r > 32 or p < 1 or p > 8 or dklen < 16 or dklen > 64:
        raise PasswordCryptoError("无效的 KDF 参数")
    maxmem = max(64 * 1024 * 1024, 128 * n * r * 2)
    try:
        return hashlib.scrypt(
            passphrase.encode("utf-8"),
            salt=salt,
            n=n,
            r=r,
            p=p,
            dklen=dklen,
            maxmem=maxmem,
        )
    except ValueError as exc:
        raise PasswordCryptoError("KDF 计算失败") from exc


def derive_private_key(passphrase: str, config: dict) -> PrivateKey:
    salt_raw = config.get("salt")
    if not salt_raw:
        raise EncryptionNotConfigured("未配置加密盐")
    seed = derive_seed(passphrase, b64d(str(salt_raw)), _kdf_params(config))
    return PrivateKey(seed)


def encrypt_with_public_key(public_key_b64: str, plaintext: str) -> str:
    if plaintext is None:
        return plaintext
    if plaintext == "":
        return ""
    public_key = PublicKey(b64d(public_key_b64))
    ciphertext = SealedBox(public_key).encrypt(str(plaintext).encode("utf-8"))
    return ENC_PREFIX + b64e(ciphertext)


def decrypt_with_private_key(private_key: PrivateKey, token: str) -> str:
    if not is_encrypted(token):
        return token
    try:
        raw = b64d(token[len(ENC_PREFIX):])
        plaintext = SealedBox(private_key).decrypt(raw)
    except (CryptoError, ValueError, TypeError) as exc:
        raise InvalidPassphrase("口令错误或密文损坏") from exc
    try:
        return plaintext.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise PasswordCryptoError("密文内容无法解码") from exc


def make_config(passphrase: str) -> dict:
    if not isinstance(passphrase, str) or len(passphrase) < 8:
        raise InvalidPassphrase("口令至少 8 个字符")
    salt = secrets.token_bytes(16)
    params = dict(DEFAULT_KDF_PARAMS)
    seed = derive_seed(passphrase, salt, params)
    private_key = PrivateKey(seed)
    public_key = private_key.public_key.encode()
    public_b64 = b64e(public_key)
    verifier = encrypt_with_public_key(public_b64, VERIFIER_TEXT)
    return {
        "enabled": True,
        "version": 1,
        "alg": "x25519-sealedbox",
        "kdf": "scrypt",
        "kdf_params": params,
        "salt": b64e(salt),
        "public_key": public_b64,
        "verifier": verifier,
    }


def verify_passphrase(passphrase: str, config: dict) -> PrivateKey:
    if not config or not config.get("enabled") or not config.get("salt") or not config.get("verifier"):
        raise EncryptionNotConfigured("密码加密模块未开启")
    private_key = derive_private_key(passphrase, config)
    try:
        verifier = decrypt_with_private_key(private_key, str(config["verifier"]))
    except PasswordCryptoError as exc:
        raise InvalidPassphrase("口令错误") from exc
    if not hmac.compare_digest(verifier.encode("utf-8"), VERIFIER_TEXT.encode("utf-8")):
        raise InvalidPassphrase("口令错误")
    return private_key


def encrypt_value(value: Optional[str], config: dict) -> Optional[str]:
    if value is None:
        return None
    if value == "":
        return ""
    if is_encrypted(value):
        return value
    if not config or not config.get("public_key"):
        raise EncryptionNotConfigured("缺少加密公钥")
    return encrypt_with_public_key(str(config["public_key"]), str(value))


def decrypt_value(
    value: Optional[str],
    config: Optional[dict] = None,
    *,
    private_key: Optional[PrivateKey] = None,
    passphrase: Optional[str] = None,
) -> Optional[str]:
    if value is None or value == "":
        return value
    if not is_encrypted(value):
        return value
    if private_key is None:
        if config is None or passphrase is None:
            raise InvalidPassphrase("需要解密口令")
        private_key = verify_passphrase(passphrase, config)
    return decrypt_with_private_key(private_key, value)


def export_config(config: dict) -> dict:
    """导出给 JSON 使用的非秘密参数；不包含口令/私钥/verifier。"""
    return {
        "version": int(config.get("version") or 1),
        "alg": config.get("alg") or "x25519-sealedbox",
        "kdf": config.get("kdf") or "scrypt",
        "kdf_params": _kdf_params(config),
        "salt": config.get("salt"),
        "public_key": config.get("public_key"),
    }


def validate_export_config(meta: Optional[dict]) -> dict:
    if not isinstance(meta, dict):
        raise InvalidPassphrase("缺少导出加密元数据")
    salt = meta.get("salt")
    if not isinstance(salt, str) or not salt:
        raise InvalidPassphrase("导出加密元数据缺少 salt")
    params = meta.get("kdf_params") if isinstance(meta.get("kdf_params"), dict) else {}
    merged = dict(DEFAULT_KDF_PARAMS)
    for key in ("n", "r", "p", "dklen"):
        if key in params:
            merged[key] = int(params[key])
    # 校验参数范围，避免导入文件把 KDF 参数设得过大
    if merged["n"] < 2 or merged["n"] > 2 ** 20 or merged["r"] < 1 or merged["r"] > 32 or merged["p"] < 1 or merged["p"] > 8:
        raise InvalidPassphrase("导出加密 KDF 参数无效")
    return {
        "enabled": True,
        "version": int(meta.get("version") or 1),
        "alg": str(meta.get("alg") or "x25519-sealedbox"),
        "kdf": str(meta.get("kdf") or "scrypt"),
        "kdf_params": merged,
        "salt": salt,
        "public_key": meta.get("public_key"),
    }


def _auth_token_hash(authorization: Optional[str]) -> Optional[str]:
    if not authorization:
        return None
    token = authorization.replace("Bearer ", "", 1).strip()
    if not token:
        return None
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def cache_private_key(authorization: Optional[str], private_key: PrivateKey, ttl: int = UNLOCK_TTL_SECONDS) -> None:
    global _SERVICE_UNLOCKED
    seed = private_key.encode()
    expires = time.time() + ttl
    with _UNLOCK_LOCK:
        # 同一进程内的后台余额/回填服务也需要使用解密后的 Key 密码；
        # 仅在管理员输入口令解锁后短期缓存，不落盘。
        _SERVICE_UNLOCKED = (seed, expires)
        key_hash = _auth_token_hash(authorization)
        if key_hash:
            _UNLOCKED[key_hash] = (seed, expires)


def get_cached_private_key(authorization: Optional[str]) -> Optional[PrivateKey]:
    key_hash = _auth_token_hash(authorization)
    if not key_hash:
        return None
    now = time.time()
    with _UNLOCK_LOCK:
        item = _UNLOCKED.get(key_hash)
        if not item:
            return None
        seed, expires = item
        if expires <= now:
            _UNLOCKED.pop(key_hash, None)
            return None
        return PrivateKey(seed)


def get_service_private_key() -> Optional[PrivateKey]:
    global _SERVICE_UNLOCKED
    now = time.time()
    with _UNLOCK_LOCK:
        if not _SERVICE_UNLOCKED:
            return None
        seed, expires = _SERVICE_UNLOCKED
        if expires <= now:
            _SERVICE_UNLOCKED = None
            return None
        return PrivateKey(seed)


def decrypt_stored_password(value: Optional[str], private_key: Optional[PrivateKey] = None) -> Optional[str]:
    """供后台服务读取 Key 密码；密文且未解锁时返回 None，不抛出。"""
    if value is None or value == "" or not is_encrypted(value):
        return value
    key = private_key or get_service_private_key()
    if key is None:
        return None
    try:
        return decrypt_with_private_key(key, value)
    except PasswordCryptoError:
        return None


def clear_unlock_cache(authorization: Optional[str] = None) -> None:
    global _SERVICE_UNLOCKED
    with _UNLOCK_LOCK:
        if authorization is None:
            _UNLOCKED.clear()
            _SERVICE_UNLOCKED = None
        else:
            key_hash = _auth_token_hash(authorization)
            if key_hash:
                _UNLOCKED.pop(key_hash, None)
