"""好友分享访问配置：独立访客密码的哈希存储与校验。"""
import hashlib
import hmac
import secrets
from typing import Any, Dict, Optional, Tuple

import emby

_PBKDF2_ITERATIONS = 200000


def hash_password(password: str) -> str:
    salt = secrets.token_hex(16)
    dk = hashlib.pbkdf2_hmac(
        'sha256', str(password).encode('utf-8'), salt.encode('utf-8'), _PBKDF2_ITERATIONS
    )
    return f'pbkdf2_sha256${_PBKDF2_ITERATIONS}${salt}${dk.hex()}'


def verify_password(password: str, stored: str) -> bool:
    try:
        algo, iterations, salt, expected = str(stored).split('$', 3)
        if algo != 'pbkdf2_sha256':
            return False
        dk = hashlib.pbkdf2_hmac(
            'sha256', str(password).encode('utf-8'), salt.encode('utf-8'), int(iterations)
        )
        return hmac.compare_digest(dk.hex(), expected)
    except Exception:
        return False


def session_signature() -> str:
    cfg = emby.get_config()
    stored = str(cfg.get('guest_password_hash') or '')
    nonce = str(cfg.get('guest_session_nonce') or '')
    return hashlib.sha256(f'{stored}|{nonce}'.encode('utf-8')).hexdigest()[:24]


def get_config() -> Dict[str, Any]:
    cfg = emby.get_config()
    return {
        'enabled': bool(cfg.get('guest_enabled')),
        'password_set': bool(cfg.get('guest_password_hash')),
    }


def is_enabled() -> Tuple[bool, str]:
    cfg = emby.get_config()
    stored = str(cfg.get('guest_password_hash') or '')
    if not bool(cfg.get('guest_enabled')) or not stored:
        return False, ''
    return True, stored


def set_config(enabled: bool, new_password: Optional[str] = None) -> Tuple[bool, str]:
    new_hash = ''
    if new_password is not None and str(new_password) != '':
        pwd = str(new_password)
        if len(pwd) < 6:
            return False, '访客密码至少 6 位'
        if len(pwd) > 128:
            return False, '访客密码不能超过 128 位'
        new_hash = hash_password(pwd)
    cfg = emby.get_config()
    existing = str(cfg.get('guest_password_hash') or '')
    if enabled and not (new_hash or existing):
        return False, '启用分享访问前请先设置访客密码'

    nonce = secrets.token_hex(8)

    def _update(c: Dict[str, Any]) -> None:
        c['guest_enabled'] = bool(enabled)
        if new_hash:
            c['guest_password_hash'] = new_hash
        # 每次保存都更换 nonce，让旧访客会话立即失效
        c['guest_session_nonce'] = nonce

    emby.update_config(_update)
    return True, ''
