"""Emby API 适配（订阅平台专用）

职责：
1. Emby 连接配置读写（emby_config.json，API Key 加密存储）
2. 媒体库列表、影片条目（ProviderIds）、用户收藏读取
3. 触发 Emby 媒体库刷新

鉴权：Emby 使用 X-Emby-Token 请求头；同时兼容地址末尾带 /emby 的写法。
"""
import json
import logging
import os
import re
import threading
from typing import Any, Dict, List, Optional, Tuple

import requests

from crypto_utils import decrypt, encrypt

logger = logging.getLogger('emby')

DATA_DIR = os.environ.get('DATA_DIR', os.path.dirname(os.path.abspath(__file__)))
CONFIG_FILE = os.path.join(DATA_DIR, 'emby_config.json')

_config_lock = threading.Lock()
_SESSION = requests.Session()
_SESSION.trust_env = False  # 局域网 Emby，直连不走代理

DEFAULT_CONFIG: Dict[str, Any] = {
    'base_url': '',
    'api_key': '',
    'enabled': False,
    # 占位发现库
    'discover_library_name': '待订阅',
    'discover_library_id': '',
    # 真实媒体库 ID 列表（空 = 除占位库之外的全部库）
    'real_library_ids': [],
    # 参与收藏同步的 Emby 用户 ID（空 = 全部用户）
    'user_ids': [],
    # 占位文件输出目录（需与 Emby 媒体库目录映射为同一路径）
    'library_dir': os.path.join(DATA_DIR, 'discover_library'),
    # 电视剧占位库（Emby 电影库无法展示剧集，单独建一个剧集占位库）
    'discover_tv_library_id': '',
    'discover_tv_library_name': '待订阅剧集',
    'discover_tv_library_dir': os.path.join(DATA_DIR, 'discover_tv_library'),
    'discover_tv_emby_path': '',
    # 占位播放地址：Emby 可访问的 115transfer 占位视频 URL
    'placeholder_video_url': '',
    'max_items': 120,
    'lists': ['trending', 'popular', 'upcoming', 'top_rated', 'now_playing'],
    # 搜索来源与画质偏好
    # 订阅统一只匹配本地库；PT 站点搜索独立到搜索页
    'search_sources': ['local'],
    'prefer_resolutions': ['2160p', '1080p', '720p'],
    # 自定义匹配规则
    'match_keywords': [],
    'match_include_keywords': [
        'DreamHD', 'QuickIO', 'PandaQT', 'MOMOWEB', 'ParkHD', 'Xiaomi',
        'CTRLWEB', 'CTRLHD', 'MOMOHD', 'GPTHD', 'MiniHD', 'ALT',
        'FGT', 'CHD', 'MaxHD',
    ],
    'match_exclude_keywords': [],
    'match_min_size_gb': 0,
    'match_max_size_gb': 0,
    'match_min_seeders': 0,
    'auto_transfer': True,
    # 本地库无资源时通过企业微信提醒（同一订阅 12 小时内不重复）
    'notify_no_resource': True,
    'save_dir_name': '订阅待整理',
    'save_dir_cid': '',
    'save_dir_path': '',
    # 调度与宽限
    'auto_discovery': True,
    'auto_favorites': True,
    'auto_process': True,
    'discovery_interval_hours': 6,
    'favorite_poll_minutes': 2,
    'process_interval_minutes': 5,
    'release_grace_days': 7,
    # 好友分享访问（独立访客密码，仅可访问海报墙订阅页）
    'guest_enabled': False,
    'guest_password_hash': '',
    'guest_session_nonce': '',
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
        logger.warning(f'[Emby] 配置文件读取失败: {e}，使用空配置')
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


def save_config(config: Dict[str, Any]) -> None:
    with _config_lock:
        _save_unlocked(config)


def update_config(mutator) -> None:
    with _config_lock:
        config = _load_unlocked()
        mutator(config)
        _save_unlocked(config)


def get_config() -> Dict[str, Any]:
    """返回带默认值的完整配置（api_key 仍为加密串）"""
    return _deep_merge(DEFAULT_CONFIG, load_config())


def get_api_key(config: Optional[Dict[str, Any]] = None) -> str:
    cfg = config if config is not None else get_config()
    raw = cfg.get('api_key') or ''
    if not raw:
        return ''
    try:
        return decrypt(raw)
    except Exception as e:
        logger.warning(f'[Emby] API Key 解密失败: {e}')
        return ''


def encrypt_api_key(api_key: str) -> str:
    return encrypt(api_key) if api_key else ''


def is_configured(config: Optional[Dict[str, Any]] = None) -> bool:
    cfg = config if config is not None else get_config()
    return bool((cfg.get('base_url') or '').strip() and get_api_key(cfg))


def _auth_headers(api_key: str) -> Dict[str, str]:
    return {
        'X-Emby-Token': api_key,
        'Accept': 'application/json',
    }


def _candidate_bases(base_url: str) -> List[str]:
    base = (base_url or '').strip().rstrip('/')
    if not base:
        return []
    if base.lower().endswith('/emby'):
        return [base]
    return [base + '/emby', base]


def _request(method: str, path: str, base_url: str, api_key: str,
             params: Optional[Dict[str, Any]] = None,
             timeout: int = 15) -> requests.Response:
    """按 /emby 前缀优先、根路径兜底发起请求；401/404/405 尝试下一个前缀"""
    last_resp = None
    last_exc: Optional[Exception] = None
    for base in _candidate_bases(base_url):
        url = base + path
        try:
            resp = _SESSION.request(method, url, headers=_auth_headers(api_key),
                                    params=params, timeout=timeout)
            last_resp = resp
            if resp.status_code not in (404, 405):
                return resp
        except requests.RequestException as e:
            last_exc = e
            continue
    if last_resp is not None:
        return last_resp
    raise last_exc or requests.RequestException('Emby 请求失败')


def _get_admin_user_id(base_url: str, api_key: str) -> Optional[str]:
    users, err = get_users(base_url, api_key)
    if err:
        return None
    for u in users:
        if u.get('is_admin'):
            return u.get('id') or None
    return users[0].get('id') if users else None


def get_users(base_url: str, api_key: str) -> Tuple[List[Dict[str, Any]], Optional[str]]:
    """获取 Emby 用户列表：[{'id', 'name', 'is_admin'}]"""
    if not base_url or not api_key:
        return [], '未配置 Emby'
    try:
        resp = _request('GET', '/Users', base_url, api_key, timeout=10)
        if resp.status_code == 401:
            return [], 'API Key 无效'
        if resp.status_code != 200:
            return [], f'获取用户失败，状态码: {resp.status_code}'
        data = resp.json()
        if not isinstance(data, list):
            return [], '用户接口返回格式异常'
        users = []
        for u in data:
            users.append({
                'id': str(u.get('Id') or ''),
                'name': str(u.get('Name') or ''),
                'is_admin': bool((u.get('Policy') or {}).get('IsAdministrator')),
            })
        return users, None
    except requests.Timeout:
        return [], '连接 Emby 超时'
    except requests.exceptions.ConnectionError:
        return [], '连接失败，请检查地址'
    except Exception as e:
        return [], f'连接失败: {e}'


def get_libraries(base_url: str, api_key: str) -> Tuple[List[Dict[str, Any]], Optional[str]]:
    """获取 Emby 媒体库列表：[{'id', 'name', 'type'}]"""
    if not base_url or not api_key:
        return [], '未配置地址或 API Key'
    try:
        resp = _request('GET', '/Library/VirtualFolders', base_url, api_key, timeout=10)
        if resp.status_code == 401:
            return [], 'API Key 无效'
        libs: List[Dict[str, Any]] = []
        if resp.status_code == 200:
            data = resp.json()
            entries = data if isinstance(data, list) else (data.get('Items') if isinstance(data, dict) else [])
            for it in entries or []:
                if not isinstance(it, dict):
                    continue
                lib_id = it.get('ItemId') or it.get('Id') or ''
                name = it.get('Name') or ''
                if lib_id and name:
                    libs.append({
                        'id': str(lib_id),
                        'name': str(name),
                        'type': str(it.get('CollectionType') or ''),
                    })
            if libs:
                return libs, None

        resp = _request('GET', '/Library/MediaFolders', base_url, api_key, timeout=10)
        if resp.status_code == 401:
            return [], 'API Key 无效'
        if resp.status_code != 200:
            return [], f'请求失败，状态码: {resp.status_code}'
        data = resp.json() if resp.content else {}
        for it in (data.get('Items') or []):
            lib_id = it.get('Id') or ''
            name = it.get('Name') or ''
            if lib_id and name:
                libs.append({
                    'id': str(lib_id),
                    'name': str(name),
                    'type': str(it.get('CollectionType') or ''),
                })
        return libs, None
    except requests.Timeout:
        return [], '连接 Emby 超时'
    except requests.exceptions.ConnectionError:
        return [], '连接失败，请检查地址'
    except Exception as e:
        return [], f'连接失败: {e}'


def _parse_item(it: Dict[str, Any]) -> Dict[str, Any]:
    raw_pids = it.get('ProviderIds') or {}
    pids = {str(k).lower(): str(v) for k, v in raw_pids.items() if v}
    item_type = it.get('Type') or ''
    media_type = ''
    if item_type == 'Movie':
        media_type = 'movie'
    elif item_type == 'Series':
        media_type = 'tv'
    user_data = it.get('UserData') or {}
    return {
        'id': str(it.get('Id') or ''),
        'title': str(it.get('Name') or ''),
        'year': str(it.get('ProductionYear') or ''),
        'tmdb_id': pids.get('tmdb', ''),
        'imdb_id': pids.get('imdb', ''),
        'tvdb_id': pids.get('tvdb', ''),
        'media_type': media_type,
        'is_favorite': bool(user_data.get('IsFavorite')),
        'parent_id': str(it.get('ParentId') or ''),
    }


def get_library_items(base_url: str, api_key: str,
                      library_ids: Optional[List[str]] = None,
                      include_types: str = 'Movie,Series') -> Tuple[List[Dict[str, Any]], Optional[str]]:
    """拉取指定媒体库的全部影片条目（用户视角接口，含合集成员）"""
    if not base_url or not api_key:
        return [], '未配置 Emby'
    admin_uid = _get_admin_user_id(base_url, api_key)
    path = f'/Users/{admin_uid}/Items' if admin_uid else '/Items'
    params: Dict[str, Any] = {
        'IncludeItemTypes': include_types,
        'Recursive': 'true',
        'Fields': 'ProviderIds,ProductionYear,UserData',
        'EnableImages': 'false',
        'Limit': 20000,
    }
    items: List[Dict[str, Any]] = []
    libs: List[Optional[str]] = list(library_ids) if library_ids else [None]
    for lib_id in libs:
        if lib_id:
            params['ParentId'] = lib_id
        else:
            params.pop('ParentId', None)
        try:
            resp = _request('GET', path, base_url, api_key, params=params, timeout=20)
        except requests.Timeout:
            return [], '请求 Emby 超时'
        except Exception as e:
            return [], f'连接失败: {e}'
        if resp.status_code == 401:
            return [], 'API Key 无效'
        if resp.status_code != 200:
            return [], f'请求失败，状态码: {resp.status_code}'
        try:
            data = resp.json() or {}
        except Exception:
            return [], 'Emby 返回非 JSON 内容'
        for it in (data.get('Items') or []):
            if isinstance(it, dict):
                items.append(_parse_item(it))
    return items, None


def get_favorites_in_library(user_id: str, library_id: str,
                             base_url: str, api_key: str) -> Tuple[List[Dict[str, Any]], Optional[str]]:
    """获取某用户在指定媒体库内的收藏影片（按 UserData.IsFavorite 过滤）"""
    items, err = _get_items_in_library_for_user(user_id, library_id, base_url, api_key)
    if err:
        return [], err
    return [it for it in items if it.get('is_favorite')], None


def remove_favorite_by_tmdb(tmdb_id: int, library_id: str,
                            base_url: str, api_key: str,
                            title: str = '', year: str = '') -> int:
    """取消占位库中指定条目的收藏，避免收藏轮询重新订阅

    优先按 TMDB ID 匹配；未映射 TMDB 的合成条目回退按规范化片名+年份匹配。
    """
    if not base_url or not api_key or not library_id:
        return 0
    users, err = get_users(base_url, api_key)
    if err:
        logger.warning(f'[Emby] 取消收藏时获取用户失败: {err}')
        return 0
    removed = 0
    target = str(tmdb_id)
    target_title = re.sub(r'[\s\W_]+', '', str(title or '').lower(), flags=re.UNICODE)
    target_year = str(year or '').strip()[:4]

    def _matches(it: Dict[str, Any]) -> bool:
        if str(it.get('tmdb_id') or '') == target:
            return True
        if not target_title:
            return False
        it_title = re.sub(r'[\s\W_]+', '', str(it.get('title') or '').lower(), flags=re.UNICODE)
        if it_title != target_title:
            return False
        if target_year.isdigit():
            it_year = str(it.get('year') or '').strip()[:4]
            if it_year.isdigit():
                return abs(int(it_year) - int(target_year)) <= 1
        return True

    for u in users:
        uid = u.get('id') or ''
        if not uid:
            continue
        favs, ferr = get_favorites_in_library(uid, library_id, base_url, api_key)
        if ferr:
            continue
        for it in favs:
            if not _matches(it):
                continue
            item_id = str(it.get('id') or '')
            if not item_id:
                continue
            try:
                resp = _request('DELETE', f'/Users/{uid}/FavoriteItems/{item_id}',
                                base_url, api_key, timeout=10)
                if resp.status_code in (200, 204):
                    removed += 1
                else:
                    logger.warning(f'[Emby] 取消收藏返回状态码 {resp.status_code}: user={uid} item={item_id}')
            except Exception as e:
                logger.warning(f'[Emby] 取消收藏失败: user={uid} item={item_id} err={e}')
    return removed


def _get_items_in_library_for_user(user_id: str, library_id: str,
                                   base_url: str, api_key: str) -> Tuple[List[Dict[str, Any]], Optional[str]]:
    params = {
        'ParentId': library_id,
        'IncludeItemTypes': 'Movie,Series',
        'Recursive': 'true',
        'Fields': 'ProviderIds,ProductionYear,UserData',
        'EnableImages': 'false',
        'Limit': 5000,
    }
    try:
        resp = _request('GET', f'/Users/{user_id}/Items', base_url, api_key,
                        params=params, timeout=20)
    except requests.Timeout:
        return [], '请求 Emby 收藏超时'
    except Exception as e:
        return [], f'连接失败: {e}'
    if resp.status_code == 401:
        return [], 'API Key 无效'
    if resp.status_code != 200:
        return [], f'请求收藏失败，状态码: {resp.status_code}'
    try:
        data = resp.json() or {}
    except Exception:
        return [], 'Emby 返回非 JSON 内容'
    return [_parse_item(it) for it in (data.get('Items') or []) if isinstance(it, dict)], None


def refresh_library(base_url: Optional[str] = None,
                    api_key: Optional[str] = None) -> Tuple[bool, str]:
    """触发 Emby 媒体库扫描"""
    if not base_url or not api_key:
        cfg = get_config()
        base_url = base_url or (cfg.get('base_url') or '').strip()
        api_key = api_key or get_api_key(cfg)
    if not base_url or not api_key:
        return False, '未配置 Emby'
    try:
        resp = _request('POST', '/Library/Refresh', base_url, api_key, timeout=15)
        if resp.status_code in (200, 204):
            return True, '已触发 Emby 媒体库刷新'
        if resp.status_code == 401:
            return False, 'API Key 无效'
        return False, f'刷新失败，状态码: {resp.status_code}'
    except requests.Timeout:
        return False, '刷新请求超时'
    except Exception as e:
        return False, f'刷新失败: {e}'


def resolve_discover_library_id(config: Optional[Dict[str, Any]] = None,
                                base_url: Optional[str] = None,
                                api_key: Optional[str] = None) -> Tuple[str, Optional[str]]:
    """解析「待订阅」占位媒体库 ID；未配置时按库名从 Emby 查询并写回配置"""
    cfg = config if config is not None else get_config()
    cached = str(cfg.get('discover_library_id') or '').strip()
    if cached:
        return cached, None
    base = base_url or (cfg.get('base_url') or '').strip()
    key = api_key or get_api_key(cfg)
    if not base or not key:
        return '', '未配置 Emby'
    libs, err = get_libraries(base, key)
    if err:
        return '', err
    target = str(cfg.get('discover_library_name') or '待订阅').strip()
    for lib in libs:
        if lib.get('name') == target:
            lib_id = lib.get('id') or ''
            if lib_id:
                def _save(c: Dict[str, Any]) -> None:
                    c['discover_library_id'] = lib_id
                update_config(_save)
            return lib_id, None
    return '', f'未在 Emby 找到名为「{target}」的媒体库，请先在 Emby 创建并添加该媒体库'


def _get_virtual_folders_raw(base_url: str, api_key: str) -> List[Dict[str, Any]]:
    try:
        resp = _request('GET', '/Library/VirtualFolders', base_url, api_key, timeout=10)
        if resp.status_code != 200:
            return []
        data = resp.json()
        entries = data if isinstance(data, list) else (data.get('Items') if isinstance(data, dict) else [])
        return [x for x in (entries or []) if isinstance(x, dict)]
    except Exception:
        return []


def resolve_discover_tv_library_id(config: Optional[Dict[str, Any]] = None,
                                   base_url: Optional[str] = None,
                                   api_key: Optional[str] = None,
                                   create: bool = True) -> Tuple[str, Optional[str]]:
    """解析（必要时自动创建）Emby 剧集占位库「待订阅剧集」"""
    cfg = config if config is not None else get_config()
    cached = str(cfg.get('discover_tv_library_id') or '').strip()
    if cached:
        return cached, None
    base = base_url or (cfg.get('base_url') or '').strip()
    key = api_key or get_api_key(cfg)
    if not base or not key:
        return '', '未配置 Emby'
    target_name = str(cfg.get('discover_tv_library_name') or '待订阅剧集').strip()
    folders = _get_virtual_folders_raw(base, key)
    for it in folders:
        if str(it.get('Name') or '') == target_name:
            lib_id = str(it.get('ItemId') or it.get('Id') or '')
            if lib_id:
                locs = it.get('Locations') or []
                def _save(c: Dict[str, Any]) -> None:
                    c['discover_tv_library_id'] = lib_id
                    if locs:
                        c['discover_tv_emby_path'] = str(locs[0])
                update_config(_save)
                return lib_id, None
    if not create:
        return '', f'未在 Emby 找到名为「{target_name}」的剧集占位库'
    tv_dir = str(cfg.get('discover_tv_library_dir') or os.path.join(DATA_DIR, 'discover_tv_library')).strip()
    try:
        os.makedirs(tv_dir, exist_ok=True)
    except Exception:
        pass
    emby_tv_path = str(cfg.get('discover_tv_emby_path') or '').strip()
    if not emby_tv_path:
        movie_id = str(cfg.get('discover_library_id') or '').strip()
        target_movie_name = str(cfg.get('discover_library_name') or '待订阅').strip()
        movie_path = ''
        for it in folders:
            if (movie_id and str(it.get('ItemId') or '') == movie_id) or str(it.get('Name') or '') == target_movie_name:
                locs = it.get('Locations') or []
                if locs:
                    movie_path = str(locs[0])
                    break
        if movie_path:
            emby_tv_path = os.path.dirname(movie_path).rstrip('/') + '/' + os.path.basename(tv_dir)
    if not emby_tv_path:
        return '', '无法推导 Emby 剧集占位库路径'
    resp = _request('POST', '/Library/VirtualFolders', base, key, params={
        'name': target_name,
        'collectionType': 'tvshows',
        'paths': emby_tv_path,
        'refreshLibrary': 'true',
    }, timeout=30)
    if resp.status_code not in (200, 204):
        return '', f'创建 Emby 剧集占位库失败，状态码: {resp.status_code}'
    folders = _get_virtual_folders_raw(base, key)
    for it in folders:
        if str(it.get('Name') or '') == target_name:
            lib_id = str(it.get('ItemId') or it.get('Id') or '')
            if lib_id:
                def _save2(c: Dict[str, Any]) -> None:
                    c['discover_tv_library_id'] = lib_id
                    c['discover_tv_emby_path'] = emby_tv_path
                update_config(_save2)
                return lib_id, None
    return '', '创建 Emby 剧集占位库后未找到该库'


def test_connection(base_url: str, api_key: str) -> Tuple[bool, str]:
    libs, err = get_libraries(base_url, api_key)
    if err:
        return False, err
    names = '、'.join(l.get('name', '') for l in libs)
    return True, f'连接成功，共{len(libs)}个媒体库：{names}'
