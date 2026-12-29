"""LitePan 联动：115 转存完成后触发 LitePan STRM 分支扫描。"""
import json
import os
import threading
from typing import Any, Dict, List, Optional, Tuple

import requests

from core import logger
from crypto_utils import decrypt, encrypt

DATA_DIR = os.environ.get('DATA_DIR', os.path.dirname(os.path.abspath(__file__)))
CONFIG_FILE = os.path.join(DATA_DIR, 'litepan_config.json')
_config_lock = threading.Lock()

DEFAULT_CONFIG: Dict[str, Any] = {
    'enabled': False,
    'base_url': 'http://192.168.31.52:5211',
    'username': '',
    'password': '',
}


def _load_unlocked() -> Dict[str, Any]:
    if not os.path.exists(CONFIG_FILE):
        return {}
    try:
        with open(CONFIG_FILE, 'r', encoding='utf-8') as f:
            data = json.load(f)
            return data if isinstance(data, dict) else {}
    except (json.JSONDecodeError, IOError) as e:
        logger.warning(f'[LitePan] 配置文件读取失败: {e}，使用空配置')
        return {}


def _save_unlocked(config: Dict[str, Any]) -> None:
    os.makedirs(os.path.dirname(CONFIG_FILE), exist_ok=True)
    tmp = CONFIG_FILE + '.tmp'
    with open(tmp, 'w', encoding='utf-8') as f:
        json.dump(config, f, ensure_ascii=False, indent=2)
    os.replace(tmp, CONFIG_FILE)


def get_public_config() -> Dict[str, Any]:
    with _config_lock:
        raw = {**DEFAULT_CONFIG, **_load_unlocked()}
    return {
        'enabled': bool(raw.get('enabled')),
        'base_url': str(raw.get('base_url') or ''),
        'username': str(raw.get('username') or ''),
        'password_set': bool(raw.get('password')),
    }


def get_runtime_config() -> Dict[str, Any]:
    with _config_lock:
        raw = {**DEFAULT_CONFIG, **_load_unlocked()}
    encrypted_pwd = str(raw.get('password') or '')
    pwd = ''
    if encrypted_pwd:
        try:
            pwd = decrypt(encrypted_pwd)
        except Exception as e:
            logger.warning(f'[LitePan] 密码解密失败: {e}')
    return {
        'enabled': bool(raw.get('enabled')),
        'base_url': str(raw.get('base_url') or '').strip().rstrip('/'),
        'username': str(raw.get('username') or '').strip(),
        'password': pwd,
    }


def save_config(enabled: bool, base_url: str, username: str,
                password: Optional[str] = None) -> Tuple[bool, str]:
    base = (base_url or '').strip().rstrip('/')
    user = (username or '').strip()
    new_pwd = str(password).strip() if password is not None else ''
    if base and not (base.startswith('http://') or base.startswith('https://')):
        return False, 'LitePan 地址必须以 http:// 或 https:// 开头'
    with _config_lock:
        raw = {**DEFAULT_CONFIG, **_load_unlocked()}
        if new_pwd:
            raw['password'] = encrypt(new_pwd)
        existing_pwd = str(raw.get('password') or '')
        if enabled and (not base or not user or not existing_pwd):
            return False, '启用联动前请填写完整地址、用户名和密码'
        raw['enabled'] = bool(enabled)
        raw['base_url'] = base
        raw['username'] = user
        _save_unlocked(raw)
    return True, ''


class _LitePanClient:
    def __init__(self, cfg: Dict[str, Any]) -> None:
        self.base = cfg['base_url']
        self.username = cfg['username']
        self.password = cfg['password']
        self.session = requests.Session()
        self.session.trust_env = False  # 局域网 LitePan 直连不走代理

    def _headers(self) -> Dict[str, str]:
        return {'Origin': self.base, 'Referer': self.base + '/'}

    def login(self) -> None:
        resp = self.session.post(
            self.base + '/api/auth/login',
            data={'username': self.username, 'password': self.password, 'remember': '1'},
            headers={**self._headers(), 'Referer': self.base + '/login'},
            timeout=15,
        )
        try:
            body = resp.json()
        except Exception:
            raise RuntimeError(f'LitePan 登录返回异常 (HTTP {resp.status_code})')
        if resp.status_code != 200 or not body.get('success'):
            raise RuntimeError(f'LitePan 登录失败: {body.get("message") or "用户名或密码错误"}')
        data = body.get('data') or {}
        if not data.get('is_admin'):
            raise RuntimeError('LitePan 账号没有管理员权限')

    def get(self, path: str, timeout: int = 20) -> Any:
        resp = self.session.get(self.base + '/api' + path, headers=self._headers(), timeout=timeout)
        try:
            body = resp.json()
        except Exception:
            raise RuntimeError(f'LitePan 接口返回异常 (HTTP {resp.status_code})')
        if resp.status_code != 200 or not body.get('success'):
            raise RuntimeError(body.get('message') or f'LitePan 请求失败 (HTTP {resp.status_code})')
        return body.get('data')

    def post(self, path: str, body: Optional[Dict[str, Any]] = None,
             params: Optional[Dict[str, Any]] = None, timeout: int = 20) -> Any:
        resp = self.session.post(
            self.base + '/api' + path,
            json=body if body is not None else {},
            params=params,
            headers=self._headers(),
            timeout=timeout,
        )
        try:
            res = resp.json()
        except Exception:
            raise RuntimeError(f'LitePan 接口返回异常 (HTTP {resp.status_code})')
        if resp.status_code != 200 or not res.get('success'):
            raise RuntimeError(res.get('message') or f'LitePan 请求失败 (HTTP {resp.status_code})')
        return res.get('data')


def test_connection() -> Tuple[bool, str]:
    """登录 LitePan 并读取 STRM 任务列表，验证配置是否有效"""
    cfg = get_runtime_config()
    if not cfg['base_url'] or not cfg['username'] or not cfg['password']:
        return False, 'LitePan 地址、用户名或密码未配置'
    try:
        client = _LitePanClient(cfg)
        client.login()
        tasks = client.get('/admin/strm/tasks') or []
        branch_tasks = [t for t in tasks if t.get('branch_check_enabled')]
        return True, f'连接成功，共 {len(tasks)} 个 STRM 任务，其中 {len(branch_tasks)} 个启用分支检查'
    except Exception as e:
        return False, str(e)


def trigger_branch_scan(save_cid: Optional[str] = None) -> Dict[str, Any]:
    """触发 LitePan 启用了分支检查的 STRM 任务执行分支扫描"""
    cfg = get_runtime_config()
    if not cfg['enabled']:
        return {'success': False, 'skipped': True, 'message': '未启用 LitePan 联动'}
    if not cfg['base_url'] or not cfg['username'] or not cfg['password']:
        return {'success': False, 'message': 'LitePan 配置不完整'}
    try:
        client = _LitePanClient(cfg)
        client.login()
        tasks: List[Dict[str, Any]] = client.get('/admin/strm/tasks') or []
        branch_tasks = [t for t in tasks if t.get('branch_check_enabled') and t.get('status') == 'active']
        if not branch_tasks:
            return {'success': False, 'message': 'LitePan 没有启用分支检查的 active STRM 任务'}

        target_tasks = branch_tasks
        if save_cid:
            matched: List[Dict[str, Any]] = []
            for task in branch_tasks:
                try:
                    branches = client.get(f"/admin/strm/tasks/{task.get('id')}/branches") or []
                except Exception:
                    branches = []
                if any(str(b.get('parent_id')) == str(save_cid) for b in branches):
                    matched.append(task)
            if matched:
                target_tasks = matched

        triggered: List[str] = []
        skipped: List[str] = []
        for task in target_tasks:
            tid = task.get('id')
            name = str(task.get('name') or tid)
            if task.get('is_scanning'):
                skipped.append(name)
                continue
            client.post(f'/admin/strm/tasks/{tid}/run', body={}, params={'mode': 'branch'})
            triggered.append(name)
        if triggered:
            msg = f'已触发分支扫描: {", ".join(triggered)}'
            if skipped:
                msg += f'；正在扫描中跳过: {", ".join(skipped)}'
            return {'success': True, 'message': msg, 'triggered': triggered, 'skipped': skipped}
        if skipped:
            return {'success': True, 'message': f'任务正在扫描中: {", ".join(skipped)}', 'triggered': [], 'skipped': skipped}
        return {'success': False, 'message': '没有可触发的 STRM 任务'}
    except Exception as e:
        logger.warning(f'[LitePan] 触发分支扫描失败: {e}')
        return {'success': False, 'message': str(e)}
