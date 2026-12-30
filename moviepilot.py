"""
MoviePilot 接入：
1. 调用 MoviePilot 已配置 PT 站点的标题搜索接口 /api/v1/search/title
2. 把 PT 种子下载链接（enclosure）拉取为 .torrent，解析 info 计算 infohash 并组装磁力链接，
   供 115 离线下载使用
"""
import hashlib
import json
import logging
import os
import threading
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import quote

import requests

from crypto_utils import decrypt, encrypt

logger = logging.getLogger('moviepilot')

DATA_DIR = os.environ.get('DATA_DIR', os.path.dirname(os.path.abspath(__file__)))
CONFIG_FILE = os.path.join(DATA_DIR, 'moviepilot_config.json')

_config_lock = threading.Lock()
DEFAULT_CONFIG: Dict[str, Any] = {
    'base_url': '',
    'api_token': '',
    'enabled': False,
    # PT 种子下载链接拉取代理；留空时使用容器 HTTPS_PROXY/HTTP_PROXY 环境变量
    'proxy_url': '',
    'timeout': 120,
}


def _deep_merge(base: Dict[str, Any], override: Dict[str, Any]) -> Dict[str, Any]:
    out = dict(base)
    for k, v in (override or {}).items():
        out[k] = v
    return out


def _load_unlocked() -> Dict[str, Any]:
    if not os.path.exists(CONFIG_FILE):
        return {}
    try:
        with open(CONFIG_FILE, 'r', encoding='utf-8') as f:
            data = json.load(f)
            return data if isinstance(data, dict) else {}
    except (json.JSONDecodeError, IOError) as e:
        logger.warning(f'[MoviePilot] 配置文件读取失败: {e}，使用空配置')
        return {}


def _save_unlocked(config: Dict[str, Any]) -> None:
    os.makedirs(os.path.dirname(CONFIG_FILE), exist_ok=True)
    tmp = CONFIG_FILE + '.tmp'
    with open(tmp, 'w', encoding='utf-8') as f:
        json.dump(config, f, ensure_ascii=False, indent=2)
    os.replace(tmp, CONFIG_FILE)


def load_config() -> Dict[str, Any]:
    with _config_lock:
        return _load_unlocked()


def update_config(mutator) -> None:
    with _config_lock:
        config = _load_unlocked()
        mutator(config)
        _save_unlocked(config)


def get_config() -> Dict[str, Any]:
    return _deep_merge(DEFAULT_CONFIG, load_config())


def get_api_token(config: Optional[Dict[str, Any]] = None) -> str:
    cfg = config if config is not None else get_config()
    raw = str(cfg.get('api_token') or '')
    if not raw:
        return ''
    try:
        return decrypt(raw)
    except Exception as e:
        logger.warning(f'[MoviePilot] API Token 解密失败: {e}')
        return ''


def encrypt_api_token(token: str) -> str:
    return encrypt(token) if token else ''


def is_configured(config: Optional[Dict[str, Any]] = None) -> bool:
    cfg = config if config is not None else get_config()
    return bool(
        cfg.get('enabled')
        and str(cfg.get('base_url') or '').strip()
        and get_api_token(cfg)
    )


def test_connection(base_url: str, api_token: str) -> Tuple[bool, str]:
    """用轻量系统接口验证地址和 API Token"""
    base = str(base_url or '').strip().rstrip('/')
    token = str(api_token or '').strip()
    if not base or not token:
        return False, 'MoviePilot 地址或 API Token 为空'
    s = requests.Session()
    s.trust_env = False  # MoviePilot 在局域网，直连不走代理
    try:
        resp = s.get(
            f'{base}/api/v1/system/versions',
            params={'token': token},
            headers={'Accept': 'application/json'},
            timeout=15,
        )
    except requests.Timeout:
        return False, '连接 MoviePilot 超时'
    except Exception as e:
        return False, f'连接 MoviePilot 失败: {e}'
    finally:
        s.close()
    if resp.status_code in (401, 403):
        return False, 'MoviePilot API Token 无效'
    if resp.status_code != 200:
        return False, f'MoviePilot 返回状态码 {resp.status_code}'
    try:
        data = resp.json()
    except Exception:
        return False, 'MoviePilot 返回非 JSON 内容'
    if not data.get('success'):
        return False, str(data.get('message') or 'MoviePilot 接口返回失败')
    return True, 'MoviePilot 连接成功'


def search_title(keyword: str, mtype: str = 'movie', page: int = 1,
                 sites: Optional[str] = None) -> List[Dict[str, Any]]:
    """调用 MoviePilot 已配置的 PT 站点按标题搜索种子，返回 torrent_info 列表"""
    cfg = get_config()
    if not is_configured(cfg):
        return []
    base = str(cfg.get('base_url') or '').strip().rstrip('/')
    token = get_api_token(cfg)
    params: Dict[str, Any] = {
        'token': token,
        'keyword': str(keyword or ''),
        'mtype': mtype,
        'page': page,
    }
    if sites:
        params['sites'] = sites
    timeout = max(15, min(300, int(cfg.get('timeout') or 120)))
    s = requests.Session()
    s.trust_env = False  # MoviePilot 在局域网，直连不走代理
    try:
        resp = s.get(
            f'{base}/api/v1/search/title',
            params=params,
            headers={'Accept': 'application/json'},
            timeout=timeout,
        )
    except requests.Timeout:
        logger.warning(f'[MoviePilot] 搜索「{keyword}」超时（{timeout}s）')
        return []
    except Exception as e:
        logger.warning(f'[MoviePilot] 搜索「{keyword}」失败: {e}')
        return []
    finally:
        s.close()
    if resp.status_code in (401, 403):
        logger.warning('[MoviePilot] API Token 无效或已过期')
        return []
    if resp.status_code != 200:
        logger.warning(f'[MoviePilot] 搜索「{keyword}」返回状态码 {resp.status_code}')
        return []
    try:
        payload = resp.json()
    except Exception:
        logger.warning('[MoviePilot] 搜索返回非 JSON 内容')
        return []
    if not payload.get('success'):
        msg = str(payload.get('message') or '')
        if msg and msg != '未搜索到任何资源':
            logger.warning(f'[MoviePilot] 搜索「{keyword}」无结果: {msg}')
        return []
    torrents: List[Dict[str, Any]] = []
    for item in (payload.get('data') or []):
        if not isinstance(item, dict):
            continue
        ti = item.get('torrent_info')
        if not isinstance(ti, dict) and item.get('title'):
            ti = item
        if isinstance(ti, dict) and ti.get('title'):
            torrents.append(ti)
    return torrents


def fetch_recommendations(source: str, page: int = 1, media_type: str = 'all') -> List[Dict[str, Any]]:
    """调用 MoviePilot 统一推荐接口 /api/v1/recommend/agent，返回原始推荐条目"""
    cfg = get_config()
    if not is_configured(cfg):
        return []
    base = str(cfg.get('base_url') or '').strip().rstrip('/')
    token = get_api_token(cfg)
    params: Dict[str, Any] = {
        'token': token,
        'source': str(source or '').strip(),
        'page': max(1, int(page or 1)),
        'media_type': media_type or 'all',
    }
    s = requests.Session()
    s.trust_env = False  # MoviePilot 在局域网，直连不走代理
    try:
        resp = s.get(
            f'{base}/api/v1/recommend/agent',
            params=params,
            headers={'Accept': 'application/json'},
            timeout=30,
        )
    except requests.Timeout:
        logger.warning(f'[MoviePilot] 获取推荐 {source} 第{page}页超时')
        return []
    except Exception as e:
        logger.warning(f'[MoviePilot] 获取推荐 {source} 第{page}页失败: {e}')
        return []
    finally:
        s.close()
    if resp.status_code in (401, 403):
        logger.warning('[MoviePilot] API Token 无效或已过期')
        return []
    if resp.status_code != 200:
        logger.warning(f'[MoviePilot] 获取推荐 {source} 返回状态码 {resp.status_code}')
        return []
    try:
        payload = resp.json()
    except Exception:
        logger.warning('[MoviePilot] 获取推荐返回非 JSON 内容')
        return []
    if not payload.get('success'):
        logger.warning(f'[MoviePilot] 获取推荐 {source} 失败: {payload.get("message") or ""}')
        return []
    data = payload.get('data')
    return [x for x in (data or []) if isinstance(x, dict)]


# ==================== .torrent -> 磁力链接 ====================

def _bdecode_at(data: bytes, i: int) -> Tuple[Any, int]:
    """最小 bencode 解码器，返回 (值, 下一个位置)"""
    c = data[i:i + 1]
    if c == b'i':
        end = data.index(b'e', i)
        return int(data[i + 1:end]), end + 1
    if c == b'l':
        i += 1
        out: List[Any] = []
        while data[i:i + 1] != b'e':
            v, i = _bdecode_at(data, i)
            out.append(v)
        return out, i + 1
    if c == b'd':
        i += 1
        out_d: Dict[str, Any] = {}
        while data[i:i + 1] != b'e':
            k, i = _bdecode_at(data, i)
            v, i = _bdecode_at(data, i)
            key = k.decode('utf-8', 'replace') if isinstance(k, bytes) else str(k)
            out_d[key] = v
        return out_d, i + 1
    colon = data.index(b':', i)
    length = int(data[i:colon])
    start = colon + 1
    end = start + length
    return data[start:end], end


def _torrent_infohash_and_trackers(data: bytes) -> Tuple[str, List[str]]:
    """从 .torrent 原始字节提取 infohash 与 tracker 列表"""
    if data[0:1] != b'd':
        raise ValueError('不是有效的种子文件')
    i = 1
    info_raw: Optional[bytes] = None
    trackers: List[str] = []
    while data[i:i + 1] != b'e':
        k, i = _bdecode_at(data, i)
        key = k.decode('utf-8', 'replace') if isinstance(k, bytes) else str(k)
        start = i
        v, i = _bdecode_at(data, i)
        if key == 'info':
            info_raw = data[start:i]
        elif key == 'announce' and isinstance(v, bytes):
            tr = v.decode('utf-8', 'replace').strip()
            if tr:
                trackers.append(tr)
        elif key == 'announce-list' and isinstance(v, list):
            for tier in v:
                if not isinstance(tier, list):
                    continue
                for t in tier:
                    if isinstance(t, bytes):
                        tr = t.decode('utf-8', 'replace').strip()
                        if tr:
                            trackers.append(tr)
    if not info_raw:
        raise ValueError('种子文件缺少 info 字段')
    return hashlib.sha1(info_raw).hexdigest(), trackers


def build_magnet(infohash: str, title: str = '', trackers: Optional[List[str]] = None) -> str:
    parts = [f'magnet:?xt=urn:btih:{infohash}']
    if title:
        parts.append('dn=' + quote(title, safe=''))
    seen = set()
    for tr in (trackers or []):
        tr = str(tr or '').strip()
        if not tr or tr in seen:
            continue
        seen.add(tr)
        parts.append('tr=' + quote(tr, safe=''))
        if len(seen) >= 12:
            break
    return '&'.join(parts)


def fetch_torrent_bytes(candidate: Dict[str, Any], config: Optional[Dict[str, Any]] = None) -> bytes:
    """按站点 Cookie/UA/代理拉取 .torrent 文件原始字节；失败返回空 bytes"""
    enclosure = str(candidate.get('enclosure') or '').strip()
    if not enclosure:
        return b''
    cfg = config if config is not None else get_config()
    headers = {
        'User-Agent': str(candidate.get('site_ua') or '').strip()
        or 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36',
        'Accept': '*/*',
    }
    cookie = str(candidate.get('site_cookie') or '').strip()
    if cookie:
        headers['Cookie'] = cookie
    page_url = str(candidate.get('page_url') or '').strip()
    if page_url:
        headers['Referer'] = page_url

    use_proxy = bool(candidate.get('site_proxy'))
    proxy_url = str(cfg.get('proxy_url') or '').strip()
    proxies: Optional[Dict[str, str]] = None
    if use_proxy and proxy_url:
        proxies = {'http': proxy_url, 'https': proxy_url}
    # 站点标记为代理但未单独配置时，使用容器环境代理；不代理的站点直连
    s = requests.Session()
    if use_proxy:
        s.trust_env = True
    else:
        s.trust_env = False
    try:
        resp = s.get(enclosure, headers=headers, timeout=30, proxies=proxies, allow_redirects=True)
    except requests.Timeout:
        logger.warning(f'[MoviePilot] 拉取种子超时: site={candidate.get("site_name") or ""}')
        return b''
    except Exception as e:
        logger.warning(f'[MoviePilot] 拉取种子失败: site={candidate.get("site_name") or ""} {e}')
        return b''
    finally:
        s.close()
    if resp.status_code != 200:
        logger.warning(f'[MoviePilot] 拉取种子失败: site={candidate.get("site_name") or ""} 状态码 {resp.status_code}')
        return b''
    content = resp.content or b''
    if not content:
        logger.warning(f'[MoviePilot] 拉取种子为空: site={candidate.get("site_name") or ""}')
        return b''
    return content


def prepare_torrent(candidate: Dict[str, Any], config: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """
    拉取 PT 种子并解析 infohash/tracker，供 qBittorrent 添加。
    返回 {'bytes','infohash','trackers','magnet'}，失败返回 {}。
    magnet 仅用于记录展示，不用于 115 转存。
    """
    content = fetch_torrent_bytes(candidate, config)
    if not content:
        return {}
    try:
        infohash, trackers = _torrent_infohash_and_trackers(content)
    except Exception as e:
        logger.warning(f'[MoviePilot] 解析种子失败: site={candidate.get("site_name") or ""} {e}')
        return {}
    magnet = build_magnet(infohash, str(candidate.get('title') or ''), trackers)
    logger.info(f'[MoviePilot] 种子解析成功: site={candidate.get("site_name") or ""} '
                f'infohash={infohash} trackers={min(len(trackers), 12)}')
    return {'bytes': content, 'infohash': infohash, 'trackers': trackers, 'magnet': magnet}


def resolve_magnet(candidate: Dict[str, Any], config: Optional[Dict[str, Any]] = None) -> str:
    """兼容旧调用：返回记录用磁力链接（PT 下载实际走 qBittorrent）"""
    existing = str(candidate.get('magnet') or '').strip()
    if existing:
        return existing
    enclosure = str(candidate.get('enclosure') or '').strip()
    if enclosure.startswith('magnet:'):
        return enclosure
    prepared = prepare_torrent(candidate, config)
    return str(prepared.get('magnet') or '')
