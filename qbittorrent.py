"""
qBittorrent 接入：
- 使用 qBittorrent 5.x API Key（Authorization: Bearer qbt_xxx）认证
- 把 MoviePilot PT 搜索到的种子直接提交到 qB 下载
- 下载完成后由 MoviePilot 的下载目录监控整理入库
"""
import json
import logging
import os
import threading
from typing import Any, Dict, Optional, Tuple

import requests

from crypto_utils import decrypt, encrypt

logger = logging.getLogger('qbittorrent')

DATA_DIR = os.environ.get('DATA_DIR', os.path.dirname(os.path.abspath(__file__)))
CONFIG_FILE = os.path.join(DATA_DIR, 'qbittorrent_config.json')

_config_lock = threading.Lock()
DEFAULT_CONFIG: Dict[str, Any] = {
    'url': '',
    'api_key': '',
    # 需位于 MoviePilot 下载目录监控范围内，下载完成后自动整理入库
    'save_path': '/HDD4/Download',
    'tags': '订阅',
}


def _load_unlocked() -> Dict[str, Any]:
    if not os.path.exists(CONFIG_FILE):
        return {}
    try:
        with open(CONFIG_FILE, 'r', encoding='utf-8') as f:
            data = json.load(f)
            return data if isinstance(data, dict) else {}
    except (json.JSONDecodeError, IOError) as e:
        logger.warning(f'[qBittorrent] 配置文件读取失败: {e}，使用空配置')
        return {}


def _save_unlocked(config: Dict[str, Any]) -> None:
    os.makedirs(os.path.dirname(CONFIG_FILE), exist_ok=True)
    tmp = CONFIG_FILE + '.tmp'
    with open(tmp, 'w', encoding='utf-8') as f:
        json.dump(config, f, ensure_ascii=False, indent=2)
    os.replace(tmp, CONFIG_FILE)


def update_config(mutator) -> None:
    with _config_lock:
        config = _load_unlocked()
        mutator(config)
        _save_unlocked(config)


def get_config() -> Dict[str, Any]:
    out = dict(DEFAULT_CONFIG)
    out.update(load_config_raw())
    return out


def load_config_raw() -> Dict[str, Any]:
    with _config_lock:
        return _load_unlocked()


def get_api_key(config: Optional[Dict[str, Any]] = None) -> str:
    cfg = config if config is not None else get_config()
    raw = str(cfg.get('api_key') or '')
    if not raw:
        return ''
    try:
        return decrypt(raw)
    except Exception as e:
        logger.warning(f'[qBittorrent] API Key 解密失败: {e}')
        return ''


def encrypt_api_key(api_key: str) -> str:
    return encrypt(api_key) if api_key else ''


def is_configured(config: Optional[Dict[str, Any]] = None) -> bool:
    cfg = config if config is not None else get_config()
    return bool(str(cfg.get('url') or '').strip() and get_api_key(cfg))


def _headers(api_key: str) -> Dict[str, str]:
    return {'Authorization': f'Bearer {api_key}', 'Accept': 'application/json'}


def _session(api_key: str) -> requests.Session:
    s = requests.Session()
    s.trust_env = False  # 局域网 qB，直连不走代理
    s.headers.update(_headers(api_key))
    return s


def test_connection(url: str, api_key: str) -> Tuple[bool, str]:
    base = str(url or '').strip().rstrip('/')
    key = str(api_key or '').strip()
    if not base or not key:
        return False, 'qBittorrent 地址或 API Key 为空'
    s = _session(key)
    try:
        resp = s.get(f'{base}/api/v2/app/version', timeout=10)
    except requests.Timeout:
        return False, '连接 qBittorrent 超时'
    except Exception as e:
        return False, f'连接 qBittorrent 失败: {e}'
    finally:
        s.close()
    if resp.status_code in (401, 403):
        return False, 'qBittorrent API Key 无效'
    if resp.status_code != 200:
        return False, f'qBittorrent 返回状态码 {resp.status_code}'
    version = (resp.text or '').strip()
    return True, f'qBittorrent {version} 连接成功'


def get_torrents_info(hashes: Optional[list] = None,
                      config: Optional[Dict[str, Any]] = None) -> Tuple[bool, Any]:
    """查询 qBittorrent 任务状态；hashes 为空时返回全部任务"""
    cfg = config if config is not None else get_config()
    base = str(cfg.get('url') or '').strip().rstrip('/')
    key = get_api_key(cfg)
    if not base or not key:
        return False, '未配置 qBittorrent 地址或 API Key'
    params: Dict[str, Any] = {}
    if hashes:
        cleaned = [str(h).strip().lower() for h in hashes if str(h).strip()]
        if cleaned:
            params['hashes'] = '|'.join(cleaned)
    s = _session(key)
    try:
        resp = s.get(f'{base}/api/v2/torrents/info', params=params, timeout=8)
    except requests.Timeout:
        return False, '查询 qBittorrent 状态超时'
    except Exception as e:
        return False, f'查询 qBittorrent 状态失败: {e}'
    finally:
        s.close()
    if resp.status_code in (401, 403):
        return False, 'qBittorrent API Key 无效'
    if resp.status_code != 200:
        return False, f'qBittorrent 返回状态码 {resp.status_code}'
    try:
        data = resp.json()
    except Exception:
        return False, 'qBittorrent 返回非 JSON 内容'
    return True, data if isinstance(data, list) else []


def add_torrent_bytes(torrent_bytes: bytes, infohash: str = '', filename: str = '',
                      save_path: Optional[str] = None, tags: Optional[str] = None,
                      paused: bool = False, config: Optional[Dict[str, Any]] = None) -> Tuple[bool, str]:
    """把 .torrent 文件内容提交到 qBittorrent 下载"""
    cfg = config if config is not None else get_config()
    base = str(cfg.get('url') or '').strip().rstrip('/')
    key = get_api_key(cfg)
    if not base or not key:
        return False, '未配置 qBittorrent 地址或 API Key'
    if not torrent_bytes:
        return False, '种子内容为空'
    target_save_path = str(save_path if save_path is not None else cfg.get('save_path') or '').strip()
    target_tags = str(tags if tags is not None else cfg.get('tags') or '').strip()
    s = _session(key)
    try:
        if infohash:
            try:
                chk = s.get(f'{base}/api/v2/torrents/info', params={'hashes': infohash}, timeout=10)
                if chk.status_code == 200:
                    existing = chk.json() or []
                    if isinstance(existing, list) and existing:
                        return True, 'qBittorrent 已存在相同种子任务'
            except Exception:
                pass
        data: Dict[str, Any] = {
            'autoTMM': 'false',
            'paused': 'true' if paused else 'false',
            'stopped': 'true' if paused else 'false',
        }
        if target_save_path:
            data['savepath'] = target_save_path
        if target_tags:
            data['tags'] = target_tags
        fname = filename or ((infohash or 'subscription') + '.torrent')
        resp = s.post(
            f'{base}/api/v2/torrents/add',
            data=data,
            files={'torrents': (fname, torrent_bytes, 'application/x-bittorrent')},
            timeout=30,
        )
    except requests.Timeout:
        return False, '添加 qBittorrent 任务超时'
    except Exception as e:
        return False, f'添加 qBittorrent 任务失败: {e}'
    finally:
        s.close()
    if resp.status_code in (401, 403):
        return False, 'qBittorrent API Key 无效'
    if resp.status_code == 415:
        return False, 'qBittorrent 拒绝该种子（种子内容无效）'
    text = (resp.text or '').strip()
    if resp.status_code == 200:
        try:
            data = resp.json()
            if isinstance(data, dict) and ('success_count' in data or 'added_torrent_ids' in data):
                if int(data.get('success_count') or 0) > 0 or (data.get('added_torrent_ids') or []):
                    return True, '已添加到 qBittorrent 下载'
                if int(data.get('failure_count') or 0) > 0:
                    return False, 'qBittorrent 添加失败（可能种子无效或已存在）'
                return False, 'qBittorrent 未接受该种子'
        except Exception:
            pass
        if 'ok' in text.lower() or not text:
            return True, '已添加到 qBittorrent 下载'
    if 'fails' in text.lower():
        return False, 'qBittorrent 添加失败（可能种子无效或已存在）'
    return False, f'qBittorrent 返回状态码 {resp.status_code}: {text[:120]}'
