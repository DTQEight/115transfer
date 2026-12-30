"""Emby 占位发现库 + 收藏即订阅 引擎

流程：
1. sync_discovery: 拉取 TMDB 热门/待映电影，排除 Emby 真实库已有条目，
   生成占位条目（NFO + 海报 + .strm）写入「待订阅」媒体库目录，并刷新 Emby
2. sync_favorites: 轮询 Emby 用户在占位库里的收藏，新增收藏 → 创建订阅，
   取消收藏 → 取消尚未转存的订阅
3. process_pending: 对到期订阅仅在本地库匹配资源，命中磁力直接转存 115；无资源时可通过企业微信提醒。
   PT 站点搜索已独立到搜索页；Emby 真实库出现对应影片后标记完成并移除占位条目
"""
import concurrent.futures
import copy
import hashlib
import json
import logging
import os
import re
import shutil
import sqlite3
import threading
import time
from contextlib import contextmanager
from datetime import datetime, time as dtime, timedelta
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import quote
from xml.sax.saxutils import escape
from zoneinfo import ZoneInfo

import requests

import cloud115
import emby

logger = logging.getLogger('subscription')

DATA_DIR = os.environ.get('DATA_DIR', os.path.dirname(os.path.abspath(__file__)))
DB_FILE = os.path.join(DATA_DIR, 'subscriptions.db')
DETAIL_CACHE_FILE = os.path.join(DATA_DIR, 'discovery_detail_cache.json')
COMPLETED_POSTER_DIR = os.path.join(DATA_DIR, 'completed_posters')

BJ_TZ = ZoneInfo('Asia/Shanghai')
TMDB_BASE_URL = 'https://api.themoviedb.org/3'
TMDB_IMAGE_BASE = 'https://image.tmdb.org/t/p'

_SESSION = requests.Session()
_SESSION.trust_env = True  # TMDB 访问沿用系统代理配置（与 media/tmdb.py 一致）

_DB_INIT_LOCK = threading.Lock()
_DB_READY = False
_DETAIL_CACHE_LOCK = threading.Lock()

_JOB_LOCKS: Dict[str, threading.Lock] = {
    'discovery': threading.Lock(),
    'favorites': threading.Lock(),
    'process': threading.Lock(),
}
_RUNTIME_STATUS: Dict[str, Dict[str, Any]] = {
    'discovery': {'running': False, 'last_time': '', 'last_result': ''},
    'favorites': {'running': False, 'last_time': '', 'last_result': ''},
    'process': {'running': False, 'last_time': '', 'last_result': ''},
}

_LIST_SPECS = {
    'trending': ('/trending/movie/week', 1),
    'popular': ('/movie/popular', 2),
    'upcoming': ('/movie/upcoming', 2),
    'now_playing': ('/movie/now_playing', 1),
    'top_rated': ('/movie/top_rated', 1),
}

# MoviePilot 探索分类（海报墙横向分类行 + 点击更多进入分类详情）
CATALOG_CATEGORIES: List[Dict[str, str]] = [
    {'key': 'mp_trending', 'title': '流行趋势', 'source': 'tmdb_trending'},
    {'key': 'mp_douban_top250', 'title': '豆瓣电影TOP250', 'source': 'douban_movie_top250'},
    {'key': 'mp_douban_showing', 'title': '正在热映', 'source': 'douban_movie_showing'},
    {'key': 'mp_tmdb_movies', 'title': 'TMDB热门电影', 'source': 'tmdb_movies'},
    {'key': 'mp_tmdb_tvs', 'title': 'TMDB热门电视剧', 'source': 'tmdb_tvs'},
    {'key': 'mp_douban_movie_hot', 'title': '豆瓣热门电影', 'source': 'douban_movie_hot'},
    {'key': 'mp_douban_tv_hot', 'title': '豆瓣热门电视剧', 'source': 'douban_tv_hot'},
    {'key': 'mp_douban_movies', 'title': '豆瓣最新电影', 'source': 'douban_movies'},
    {'key': 'mp_douban_tvs', 'title': '豆瓣最新电视剧', 'source': 'douban_tvs'},
]
_CATALOG_BY_KEY = {c['key']: c for c in CATALOG_CATEGORIES}
CATALOG_CACHE_FILE = os.path.join(DATA_DIR, 'mp_catalog_cache.json')
CATALOG_TMDB_MAP_FILE = os.path.join(DATA_DIR, 'catalog_tmdb_map.json')
_CATALOG_CACHE_TTL = 1800
_CATALOG_TMDB_TTL = 90 * 86400
_CATALOG_TMDB_NEG_TTL = 86400
_CATALOG_CACHE_LOCK = threading.Lock()
_CATALOG_TMDB_LOCK = threading.Lock()
_CATALOG_REAL_LIB_CACHE: Dict[str, Any] = {'ts': 0.0, 'ids': set(), 'title_years': {}}
_CATALOG_REAL_LIB_TTL = 600
_CATALOG_REAL_LIB_LOCK = threading.Lock()
_SOURCE_ORDER = ['mp', 'bt0', 'local', 'remote']
_BAD_TITLE_KEYWORDS = (
    '预告', '花絮', '幕后', '解说', '枪版', '抢先', '偷拍',
    'trailer', 'teaser', 'featurette', 'hdcam', 'camrip', 'hdts', 'telesync',
)


# ==================== 基础工具 ====================

def _now() -> datetime:
    return datetime.now(BJ_TZ)


def _fmt(dt: datetime) -> str:
    return dt.strftime('%Y-%m-%d %H:%M:%S')


def _now_str() -> str:
    return _fmt(_now())


def _parse_dt(s: str) -> Optional[datetime]:
    if not s:
        return None
    for fmt in ('%Y-%m-%d %H:%M:%S', '%Y-%m-%d'):
        try:
            dt = datetime.strptime(s.strip(), fmt)
            if fmt == '%Y-%m-%d':
                dt = datetime.combine(dt.date(), dtime(0, 0, 0))
            return dt.replace(tzinfo=BJ_TZ)
        except ValueError:
            continue
    return None


@contextmanager
def _db():
    _ensure_db()
    conn = sqlite3.connect(DB_FILE, timeout=30)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute('PRAGMA foreign_keys=ON')
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def _ensure_db() -> None:
    global _DB_READY
    if _DB_READY:
        return
    with _DB_INIT_LOCK:
        if _DB_READY:
            return
        os.makedirs(os.path.dirname(DB_FILE), exist_ok=True)
        conn = sqlite3.connect(DB_FILE, timeout=30)
        try:
            conn.execute('PRAGMA journal_mode=WAL')
            conn.execute('''
                CREATE TABLE IF NOT EXISTS discovery_items (
                    tmdb_id INTEGER PRIMARY KEY,
                    title TEXT NOT NULL DEFAULT '',
                    original_title TEXT NOT NULL DEFAULT '',
                    year TEXT NOT NULL DEFAULT '',
                    release_date TEXT NOT NULL DEFAULT '',
                    folder_name TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL DEFAULT 'active',
                    created_at TEXT NOT NULL DEFAULT '',
                    updated_at TEXT NOT NULL DEFAULT '',
                    media_type TEXT NOT NULL DEFAULT 'movie'
                )
            ''')
            conn.execute('''
                CREATE TABLE IF NOT EXISTS subscriptions (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    tmdb_id INTEGER NOT NULL,
                    title TEXT NOT NULL DEFAULT '',
                    original_title TEXT NOT NULL DEFAULT '',
                    year TEXT NOT NULL DEFAULT '',
                    release_date TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL DEFAULT 'pending',
                    source TEXT NOT NULL DEFAULT 'emby_favorite',
                    emby_user_id TEXT NOT NULL DEFAULT '',
                    attempts INTEGER NOT NULL DEFAULT 0,
                    next_run_at TEXT NOT NULL DEFAULT '',
                    magnet TEXT NOT NULL DEFAULT '',
                    magnet_hash TEXT NOT NULL DEFAULT '',
                    candidate_title TEXT NOT NULL DEFAULT '',
                    candidate_source TEXT NOT NULL DEFAULT '',
                    save_path_id TEXT NOT NULL DEFAULT '',
                    last_error TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL DEFAULT '',
                    updated_at TEXT NOT NULL DEFAULT '',
                    completed_at TEXT NOT NULL DEFAULT '',
                    media_type TEXT NOT NULL DEFAULT 'movie'
                )
            ''')
            conn.execute('''
                CREATE UNIQUE INDEX IF NOT EXISTS idx_sub_active_tmdb
                ON subscriptions(tmdb_id) WHERE status != 'cancelled'
            ''')
            conn.execute('''
                CREATE TABLE IF NOT EXISTS subscription_events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    subscription_id INTEGER NOT NULL DEFAULT 0,
                    tmdb_id INTEGER NOT NULL DEFAULT 0,
                    event TEXT NOT NULL DEFAULT '',
                    message TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL DEFAULT ''
                )
            ''')
            for tbl in ('discovery_items', 'subscriptions'):
                cols = {r[1] for r in conn.execute(f'PRAGMA table_info({tbl})').fetchall()}
                if 'media_type' not in cols:
                    conn.execute(f"ALTER TABLE {tbl} ADD COLUMN media_type TEXT NOT NULL DEFAULT 'movie'")
            conn.commit()
        finally:
            conn.close()
        _DB_READY = True


def _add_event(conn: sqlite3.Connection, subscription_id: int, tmdb_id: int,
               event: str, message: str) -> None:
    conn.execute(
        'INSERT INTO subscription_events(subscription_id, tmdb_id, event, message, created_at) '
        'VALUES (?, ?, ?, ?, ?)',
        (subscription_id, tmdb_id, event, message, _now_str()),
    )


def _set_status(job: str, running: bool, result: str = '') -> None:
    st = _RUNTIME_STATUS.setdefault(job, {})
    st['running'] = running
    if not running:
        st['last_time'] = _now_str()
        st['last_result'] = result or ''


def get_runtime_status() -> Dict[str, Dict[str, Any]]:
    return copy.deepcopy(_RUNTIME_STATUS)


def _run_sync_job(job: str, impl, *args, **kwargs) -> Dict[str, Any]:
    lock = _JOB_LOCKS[job]
    if not lock.acquire(blocking=False):
        return {'success': False, 'busy': True, 'message': f'{job} 任务正在运行中，请稍后再试'}
    _set_status(job, True)
    try:
        res = impl(*args, **kwargs)
        _set_status(job, False, str(res.get('message') or res.get('last_error') or ''))
        return res
    except Exception as e:
        logger.error(f'[订阅] {job} 执行失败: {e}')
        _set_status(job, False, f'失败: {e}')
        return {'success': False, 'message': f'执行失败: {e}'}
    finally:
        lock.release()


def _trigger_async(job: str, force: bool = False) -> bool:
    def _worker():
        try:
            if job == 'discovery':
                sync_discovery()
            elif job == 'favorites':
                sync_favorites()
            elif job == 'process':
                process_pending(force=force)
        except Exception as e:
            logger.error(f'[订阅] 后台任务 {job} 异常: {e}')
            _set_status(job, False, f'异常: {e}')

    threading.Thread(target=_worker, name=f'subscription-{job}', daemon=True).start()
    return True


# ==================== TMDB 发现数据 ====================

def _tmdb_get(path: str, params: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    from media.tmdb import get_tmdb_api_key
    api_key = get_tmdb_api_key()
    if not api_key:
        raise RuntimeError('未配置 TMDB API Key，请先在媒体整理页配置')
    q = {'api_key': api_key, 'language': 'zh-CN'}
    if params:
        q.update(params)
    resp = _SESSION.get(TMDB_BASE_URL + path, params=q, timeout=15)
    if resp.status_code == 401:
        raise RuntimeError('TMDB API Key 无效')
    if resp.status_code != 200:
        try:
            msg = resp.json().get('status_message') or f'HTTP {resp.status_code}'
        except Exception:
            msg = f'HTTP {resp.status_code}'
        raise RuntimeError(f'TMDB 请求失败: {msg}')
    return resp.json() or {}


def _load_detail_cache() -> Dict[str, Any]:
    if not os.path.exists(DETAIL_CACHE_FILE):
        return {}
    try:
        with open(DETAIL_CACHE_FILE, 'r', encoding='utf-8') as f:
            data = json.load(f)
            return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _save_detail_cache(cache: Dict[str, Any]) -> None:
    try:
        os.makedirs(os.path.dirname(DETAIL_CACHE_FILE), exist_ok=True)
        tmp = DETAIL_CACHE_FILE + '.tmp'
        with open(tmp, 'w', encoding='utf-8') as f:
            json.dump(cache, f, ensure_ascii=False)
        os.replace(tmp, DETAIL_CACHE_FILE)
    except Exception as e:
        logger.warning(f'[订阅发现库] 写入 TMDB 详情缓存失败: {e}')


def _fetch_detail(tmdb_id: int, cache: Dict[str, Any], media_type: str = 'movie') -> Dict[str, Any]:
    mt = 'tv' if str(media_type or '').lower() == 'tv' else 'movie'
    key = f'tv:{tmdb_id}' if mt == 'tv' else str(tmdb_id)
    now_ts = time.time()
    cached = cache.get(key)
    if isinstance(cached, dict) and cached.get('data') and now_ts - float(cached.get('ts') or 0) < 7 * 86400:
        return cached['data']
    data: Dict[str, Any] = {}
    try:
        if mt == 'tv':
            detail = _tmdb_get(f'/tv/{tmdb_id}', {'append_to_response': 'external_ids'})
            runtimes = detail.get('episode_run_time') or []
            data = {
                'title': detail.get('name') or detail.get('original_name') or '',
                'original_title': detail.get('original_name') or '',
                'overview': detail.get('overview') or '',
                'release_date': detail.get('first_air_date') or '',
                'poster_path': detail.get('poster_path') or '',
                'backdrop_path': detail.get('backdrop_path') or '',
                'vote_average': detail.get('vote_average') or 0,
                'runtime': runtimes[0] if runtimes else 0,
                'tagline': detail.get('tagline') or '',
                'status': detail.get('status') or '',
                'genres': [g.get('name') for g in (detail.get('genres') or []) if g.get('name')],
                'imdb_id': ((detail.get('external_ids') or {}).get('imdb_id')) or '',
            }
        else:
            detail = _tmdb_get(f'/movie/{tmdb_id}', {'append_to_response': 'external_ids'})
            data = {
                'title': detail.get('title') or detail.get('original_title') or '',
                'original_title': detail.get('original_title') or '',
                'overview': detail.get('overview') or '',
                'release_date': detail.get('release_date') or '',
                'poster_path': detail.get('poster_path') or '',
                'backdrop_path': detail.get('backdrop_path') or '',
                'vote_average': detail.get('vote_average') or 0,
                'runtime': detail.get('runtime') or 0,
                'tagline': detail.get('tagline') or '',
                'status': detail.get('status') or '',
                'genres': [g.get('name') for g in (detail.get('genres') or []) if g.get('name')],
                'imdb_id': ((detail.get('external_ids') or {}).get('imdb_id')) or '',
            }
        cache[key] = {'ts': now_ts, 'data': data}
    except Exception as e:
        logger.warning(f'[订阅发现库] 获取 TMDB 详情失败 {mt} tmdb_id={tmdb_id}: {e}')
        if isinstance(cached, dict) and cached.get('data'):
            return cached['data']
    return data


def _collect_mp_catalog_raw_items(cfg: Dict[str, Any], max_items: int) -> Optional[List[Dict[str, Any]]]:
    """从 MoviePilot 探索分类海报墙收集全部电影+电视剧候选（含暂未映射 TMDB 的豆瓣条目）。

    未映射 TMDB 的豆瓣条目使用稳定的负数占位 ID 进入占位库并支持收藏/订阅。
    """
    import moviepilot
    if not moviepilot.is_configured(moviepilot.get_config()):
        return None
    overview = get_catalog_overview()

    def _cat_mt(it: Dict[str, Any]) -> str:
        return 'tv' if str(it.get('media_type') or it.get('type') or '').lower() in ('tv', 'series') else 'movie'

    # 豆瓣 TOP250 是完整榜单（共 250 部），分类首屏只返回前 20 部，其余分页一并纳入占位同步
    top250_raw: List[Dict[str, Any]] = []
    for page in range(2, 20):
        try:
            page_raw = _catalog_fetch_raw('douban_movie_top250', page)
        except Exception as e:
            logger.warning(f'[订阅发现库] 拉取豆瓣TOP250第{page}页失败: {e}')
            break
        if not page_raw:
            break
        top250_raw.extend(page_raw)
        if len(page_raw) < 20:
            break
    extra_lists: List[List[Dict[str, Any]]] = []
    if top250_raw:
        with _CATALOG_TMDB_LOCK:
            tmdb_map = _catalog_tmdb_map_read()
        real_ids, real_title_years = _get_catalog_real_library_info()
        extra_lists.append(_catalog_normalize_items(top250_raw, tmdb_map, real_ids, real_title_years))

    catalog_items: List[Dict[str, Any]] = []
    seen_keys = set()
    item_lists = [(cat.get('items') or []) for cat in (overview.get('categories') or [])]
    item_lists.extend(extra_lists)
    for items in item_lists:
        for it in items:
            mt = _cat_mt(it)
            tid = it.get('tmdb_id')
            if tid and int(tid) > 0:
                key = ('tmdb', mt, int(tid))
            elif it.get('douban_id'):
                key = ('douban', mt, str(it.get('douban_id')))
            else:
                key = ('title', mt, str(it.get('title') or ''), str(it.get('year') or ''))
            if key in seen_keys:
                continue
            seen_keys.add(key)
            catalog_items.append(it)
    if not catalog_items:
        return None
    unresolved = [it for it in catalog_items if not (it.get('tmdb_id') and int(it.get('tmdb_id')) > 0)]
    if unresolved:
        def _resolve_one(it: Dict[str, Any]):
            mt = _cat_mt(it)
            return it, resolve_catalog_item_tmdb(
                str(it.get('douban_id') or ''), str(it.get('title') or ''),
                str(it.get('year') or ''), mt,
                str(it.get('original_title') or ''), True,
            )
        with concurrent.futures.ThreadPoolExecutor(max_workers=5) as pool:
            for it, tid in pool.map(_resolve_one, unresolved):
                try:
                    tid = int(tid) if tid else 0
                except (TypeError, ValueError):
                    tid = 0
                if tid > 0:
                    it['tmdb_id'] = tid
                    it['resolved'] = True
                    it['synthetic'] = False
    raw_items: List[Dict[str, Any]] = []
    seen_ids = set()
    for it in catalog_items:
        mt = _cat_mt(it)
        try:
            tid = int(it.get('tmdb_id') or 0)
        except (TypeError, ValueError):
            tid = 0
        if not tid:
            tid = _catalog_synthetic_tmdb_id(
                str(it.get('douban_id') or ''), str(it.get('title') or ''),
                str(it.get('year') or ''), mt,
            )
        if tid in seen_ids:
            continue
        seen_ids.add(tid)
        resolved = tid > 0
        raw_items.append({
            'tmdb_id': tid,
            'media_type': mt,
            'synthetic': not resolved,
            'douban_id': str(it.get('douban_id') or ''),
            'title': str(it.get('title') or '').strip(),
            'original_title': str(it.get('original_title') or '').strip(),
            'release_date': '',
            'year': str(it.get('year') or '').strip(),
            'overview': '',
            'poster_path': '' if resolved else str(it.get('poster_original') or ''),
            'backdrop_path': '',
            'vote_average': it.get('vote_average') or 0,
            'genres': [],
            'runtime': 0,
            'imdb_id': '',
            'tagline': '',
        })
        if len(raw_items) >= max(max_items, 500):
            break
    return raw_items or None


def _item_media_type(item: Dict[str, Any]) -> str:
    return 'tv' if str(item.get('media_type') or '').lower() == 'tv' else 'movie'


def _detail_cache_key(tmdb_id: int, media_type: str = 'movie') -> str:
    return f'tv:{tmdb_id}' if media_type == 'tv' else str(tmdb_id)


def _fetch_candidates(cfg: Dict[str, Any]) -> List[Dict[str, Any]]:
    """拉取候选列表并补全详情（优先 MoviePilot 探索分类，失败回退 TMDB 列表）"""
    lists = cfg.get('lists') or list(_LIST_SPECS.keys())
    lists = [x for x in lists if x in _LIST_SPECS]
    if not lists:
        lists = list(_LIST_SPECS.keys())
    try:
        max_items = int(cfg.get('max_items') or 120)
    except (TypeError, ValueError):
        max_items = 120
    max_items = max(10, min(500, max_items))

    raw_items: List[Dict[str, Any]] = []
    used_mp = False
    try:
        raw_items = _collect_mp_catalog_raw_items(cfg, max_items) or []
        used_mp = bool(raw_items)
    except Exception as e:
        logger.warning(f'[订阅发现库] 从 MoviePilot 探索分类获取候选失败，回退 TMDB 列表: {e}')
        raw_items = []
    if not raw_items:
        seen = set()
        for list_key in lists:
            path, pages = _LIST_SPECS[list_key]
            for page in range(1, pages + 1):
                try:
                    data = _tmdb_get(path, {'page': page})
                except Exception as e:
                    logger.warning(f'[订阅发现库] 拉取 TMDB 列表 {list_key} 第{page}页失败: {e}')
                    break
                for r in (data.get('results') or []):
                    tid = r.get('id')
                    if not tid or tid in seen:
                        continue
                    if not r.get('poster_path'):
                        continue
                    seen.add(tid)
                    raw_items.append({
                        'tmdb_id': int(tid),
                        'media_type': 'movie',
                        'synthetic': False,
                        'douban_id': '',
                        'title': (r.get('title') or r.get('name') or '').strip(),
                        'original_title': (r.get('original_title') or r.get('original_name') or '').strip(),
                        'release_date': r.get('release_date') or '',
                        'year': str(r.get('release_date') or '')[:4],
                        'overview': r.get('overview') or '',
                        'poster_path': r.get('poster_path') or '',
                        'backdrop_path': r.get('backdrop_path') or '',
                        'vote_average': r.get('vote_average') or 0,
                        'genres': [],
                        'runtime': 0,
                        'imdb_id': '',
                        'tagline': '',
                    })
                    if len(raw_items) >= max_items * 2:
                        break
                if len(raw_items) >= max_items * 2:
                    break
            if len(raw_items) >= max_items * 2:
                break
    if not raw_items:
        raise RuntimeError('TMDB 未返回任何候选影片')

    if not used_mp:
        raw_items = raw_items[:max_items]
    with _DETAIL_CACHE_LOCK:
        cache = _load_detail_cache()

    def _has_detail(tid: int, mt: str) -> bool:
        entry = cache.get(_detail_cache_key(tid, mt))
        return isinstance(entry, dict) and bool(entry.get('data')) and (
            time.time() - float(entry.get('ts') or 0) < 7 * 86400
        )

    missing: List[Tuple[int, str]] = []
    for it in raw_items:
        tid = int(it.get('tmdb_id') or 0)
        if tid <= 0:
            continue
        mt = _item_media_type(it)
        if not _has_detail(tid, mt):
            missing.append((tid, mt))
    if missing:
        try:
            with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
                list(pool.map(lambda pair: _fetch_detail(pair[0], cache, pair[1]), missing))
        except Exception as e:
            logger.warning(f'[订阅发现库] 并发获取 TMDB 详情异常: {e}')
        with _DETAIL_CACHE_LOCK:
            _save_detail_cache(cache)

    out: List[Dict[str, Any]] = []
    for it in raw_items:
        tid = int(it.get('tmdb_id') or 0)
        mt = _item_media_type(it)
        detail = {}
        if tid > 0:
            detail = (cache.get(_detail_cache_key(tid, mt)) or {}).get('data') or {}
        if detail:
            it['title'] = detail.get('title') or it['title']
            it['original_title'] = detail.get('original_title') or it['original_title']
            it['overview'] = detail.get('overview') or it['overview']
            it['release_date'] = detail.get('release_date') or it['release_date']
            it['year'] = str(it['release_date'] or it.get('year') or '')[:4]
            it['poster_path'] = detail.get('poster_path') or it['poster_path']
            it['backdrop_path'] = detail.get('backdrop_path') or it['backdrop_path']
            it['vote_average'] = detail.get('vote_average') or it['vote_average']
            it['genres'] = detail.get('genres') or []
            it['runtime'] = detail.get('runtime') or 0
            it['imdb_id'] = detail.get('imdb_id') or ''
            it['tagline'] = detail.get('tagline') or ''
        it.setdefault('media_type', mt)
        out.append(it)
    return out


# ==================== 占位文件生成 ====================

def _safe_filename(name: str) -> str:
    s = re.sub(r'[<>:"/\\|?*\x00-\x1f]', ' ', str(name or ''))
    s = re.sub(r'\s+', ' ', s).strip(' .')
    return s[:90].strip(' .')


def _placeholder_id_suffix(item: Dict[str, Any]) -> str:
    tid = int(item.get('tmdb_id') or 0)
    if tid > 0:
        return f'tmdbid-{tid}'
    did = str(item.get('douban_id') or '').strip()
    if did:
        return f'doubanid-{did}'
    return f'wallid-{abs(tid)}'


def _folder_base_name(item: Dict[str, Any]) -> str:
    title = _safe_filename(item.get('title') or item.get('original_title') or '')
    if not title:
        mt = _item_media_type(item)
        title = f"{mt}-{abs(int(item.get('tmdb_id') or 0))}"
    year = str(item.get('year') or '')[:4]
    suffix = _placeholder_id_suffix(item)
    if year:
        return f"{title} ({year}) [{suffix}]"
    return f"{title} [{suffix}]"


def _build_nfo(item: Dict[str, Any]) -> str:
    title = escape(str(item.get('title') or ''))
    original = escape(str(item.get('original_title') or ''))
    year = escape(str(item.get('year') or '')[:4])
    release_date = escape(str(item.get('release_date') or ''))
    overview = escape(str(item.get('overview') or ''))
    runtime = int(item.get('runtime') or 0)
    rating = float(item.get('vote_average') or 0)
    tmdb_id = int(item.get('tmdb_id') or 0)
    imdb_id = str(item.get('imdb_id') or '').strip()
    genres = item.get('genres') or []
    lines = [
        '<?xml version="1.0" encoding="utf-8" standalone="yes"?>',
        '<movie>',
        f'  <title>{title}</title>',
        f'  <originaltitle>{original}</originaltitle>',
        f'  <sorttitle>{title}</sorttitle>',
        f'  <year>{year}</year>',
    ]
    if release_date:
        lines.append(f'  <releasedate>{release_date}</releasedate>')
        lines.append(f'  <premiered>{release_date}</premiered>')
    if overview:
        lines.append(f'  <plot>{overview}</plot>')
        lines.append(f'  <outline>{overview}</outline>')
    if runtime:
        lines.append(f'  <runtime>{runtime}</runtime>')
    if rating:
        lines.append(f'  <rating>{rating:.1f}</rating>')
    if genres:
        lines.append('  <genres>')
        for g in genres:
            lines.append(f'    <genre>{escape(str(g))}</genre>')
        lines.append('  </genres>')
    if tmdb_id > 0:
        lines.append(f'  <tmdbid>{tmdb_id}</tmdbid>')
        if imdb_id:
            lines.append(f'  <imdbid>{escape(imdb_id)}</imdbid>')
        lines.append(f'  <uniqueid type="tmdb" default="true">{tmdb_id}</uniqueid>')
        if imdb_id:
            lines.append(f'  <uniqueid type="imdb">{escape(imdb_id)}</uniqueid>')
    else:
        did = str(item.get('douban_id') or '').strip()
        if did:
            lines.append(f'  <uniqueid type="douban" default="true">{escape(did)}</uniqueid>')
    lines.append('  <tag>待订阅</tag>')
    lines.append('</movie>')
    return '\n'.join(lines) + '\n'


def _build_tvshow_nfo(item: Dict[str, Any]) -> str:
    title = escape(str(item.get('title') or ''))
    original = escape(str(item.get('original_title') or ''))
    year = escape(str(item.get('year') or '')[:4])
    release_date = escape(str(item.get('release_date') or ''))
    overview = escape(str(item.get('overview') or ''))
    runtime = int(item.get('runtime') or 0)
    rating = float(item.get('vote_average') or 0)
    tmdb_id = int(item.get('tmdb_id') or 0)
    genres = item.get('genres') or []
    lines = [
        '<?xml version="1.0" encoding="utf-8" standalone="yes"?>',
        '<tvshow>',
        f'  <title>{title}</title>',
        f'  <originaltitle>{original}</originaltitle>',
        f'  <sorttitle>{title}</sorttitle>',
        f'  <year>{year}</year>',
    ]
    if release_date:
        lines.append(f'  <premiered>{release_date}</premiered>')
        lines.append(f'  <releasedate>{release_date}</releasedate>')
    if overview:
        lines.append(f'  <plot>{overview}</plot>')
        lines.append(f'  <outline>{overview}</outline>')
    if runtime:
        lines.append(f'  <runtime>{runtime}</runtime>')
    if rating:
        lines.append(f'  <rating>{rating:.1f}</rating>')
    if genres:
        lines.append('  <genres>')
        for g in genres:
            lines.append(f'    <genre>{escape(str(g))}</genre>')
        lines.append('  </genres>')
    if tmdb_id > 0:
        lines.append(f'  <tmdbid>{tmdb_id}</tmdbid>')
        lines.append(f'  <uniqueid type="tmdb" default="true">{tmdb_id}</uniqueid>')
    else:
        did = str(item.get('douban_id') or '').strip()
        if did:
            lines.append(f'  <uniqueid type="douban" default="true">{escape(did)}</uniqueid>')
    lines.append('  <tag>待订阅</tag>')
    lines.append('</tvshow>')
    return '\n'.join(lines) + '\n'


def _write_if_changed(path: str, content: str) -> bool:
    old = None
    if os.path.exists(path):
        try:
            with open(path, 'r', encoding='utf-8') as f:
                old = f.read()
        except Exception:
            old = None
    if old == content:
        return False
    with open(path, 'w', encoding='utf-8', newline='\n') as f:
        f.write(content)
    return True


def _download_image(url: str, dest: str) -> bool:
    if not url:
        return False
    if os.path.exists(dest) and os.path.getsize(dest) > 1000:
        return False
    headers = {
        'User-Agent': ('Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 '
                       '(KHTML, like Gecko) Chrome/126.0 Safari/537.36'),
    }
    if '.douban' in url:
        headers['Referer'] = 'https://movie.douban.com/'
    last_err = None
    for trust_env in (True, False):
        try:
            s = requests.Session()
            s.trust_env = trust_env
            resp = s.get(url, headers=headers, timeout=20)
            s.close()
            if resp.status_code != 200 or len(resp.content) < 500:
                last_err = f'status={resp.status_code}'
                continue
            tmp = dest + '.tmp'
            with open(tmp, 'wb') as f:
                f.write(resp.content)
            os.replace(tmp, dest)
            return True
        except Exception as e:
            last_err = e
    logger.warning(f'[订阅发现库] 下载图片失败 {url}: {last_err}')
    return False


def _placeholder_target(cfg: Dict[str, Any]) -> str:
    target = str(cfg.get('placeholder_video_url') or '').strip()
    if target:
        return target
    return 'http://127.0.0.1:3698/static/placeholder/coming_soon.mp4'


def _existing_nfo_should_keep(nfo_path: str, item: Dict[str, Any]) -> bool:
    existing_nfo = ''
    if os.path.exists(nfo_path):
        try:
            with open(nfo_path, 'r', encoding='utf-8') as f:
                existing_nfo = f.read()
        except Exception:
            existing_nfo = ''
    if not existing_nfo:
        return False
    tid = int(item.get('tmdb_id') or 0)
    if tid > 0:
        return f'tmdbid>{tid}<' in existing_nfo
    # 未映射 TMDB 的条目使用稳定目录，已有 NFO 即保留，避免与 Emby 回写互相覆盖
    return True


def _write_placeholder(base_dir: str, item: Dict[str, Any], cfg: Dict[str, Any]) -> Tuple[str, bool]:
    """写入单个电影/电视剧占位目录，返回 (folder_name, changed)"""
    folder_name = _folder_base_name(item)
    folder = os.path.join(base_dir, folder_name)
    os.makedirs(folder, exist_ok=True)
    changed = False
    is_tv = _item_media_type(item) == 'tv'
    if is_tv:
        nfo_path = os.path.join(folder, 'tvshow.nfo')
        if not _existing_nfo_should_keep(nfo_path, item):
            if _write_if_changed(nfo_path, _build_tvshow_nfo(item)):
                changed = True
        season_dir = os.path.join(folder, 'Season 1')
        os.makedirs(season_dir, exist_ok=True)
        ep_title = _safe_filename(item.get('title') or item.get('original_title') or '') or folder_name
        strm_path = os.path.join(season_dir, f'{ep_title} S01E01.strm')
        if _write_if_changed(strm_path, _placeholder_target(cfg) + '\n'):
            changed = True
    else:
        nfo_path = os.path.join(folder, f'{folder_name}.nfo')
        # Emby 扫描后会把整理过的元数据回写到本地 NFO，因此只要已有同一 tmdbid 的 NFO
        # 就不重复覆盖，避免每次同步都与 Emby 相互改写并反复触发媒体库刷新
        if not _existing_nfo_should_keep(nfo_path, item):
            if _write_if_changed(nfo_path, _build_nfo(item)):
                changed = True
        strm_path = os.path.join(folder, f'{folder_name}.strm')
        if _write_if_changed(strm_path, _placeholder_target(cfg) + '\n'):
            changed = True
    poster_path = item.get('poster_path') or ''
    if poster_path:
        url = poster_path if str(poster_path).startswith('http') else f'{TMDB_IMAGE_BASE}/w500{poster_path}'
        if _download_image(url, os.path.join(folder, 'poster.jpg')):
            changed = True
    backdrop = item.get('backdrop_path') or ''
    if backdrop:
        url = backdrop if str(backdrop).startswith('http') else f'{TMDB_IMAGE_BASE}/w780{backdrop}'
        if _download_image(url, os.path.join(folder, 'fanart.jpg')):
            changed = True
    return folder_name, changed


def _remove_placeholder(base_dir: str, folder_name: str) -> bool:
    if not folder_name:
        return False
    base_abs = os.path.abspath(base_dir)
    folder = os.path.abspath(os.path.join(base_abs, folder_name))
    if not folder.startswith(base_abs + os.sep):
        return False
    if not os.path.exists(folder):
        return False
    shutil.rmtree(folder, ignore_errors=True)
    return True


# ==================== 1. 占位发现库同步 ====================

def _resolve_real_library_ids(cfg: Dict[str, Any], base_url: str, api_key: str,
                              discover_lib_id: str,
                              tv_discover_lib_id: str = '') -> Tuple[List[str], Optional[str]]:
    excluded = {x for x in (str(discover_lib_id or '').strip(), str(tv_discover_lib_id or '').strip()) if x}
    configured = [str(x) for x in (cfg.get('real_library_ids') or []) if str(x).strip()]
    if configured:
        return [x for x in configured if x not in excluded], None
    libs, err = emby.get_libraries(base_url, api_key)
    if err:
        return [], err
    return [l['id'] for l in libs if l.get('id') and l.get('id') not in excluded], None


def _discover_dirs(cfg: Dict[str, Any], tv_create: bool = False) -> Tuple[str, str, str, Optional[str]]:
    """返回 (电影占位目录, 电视剧占位目录, 电视剧占位库ID, err)"""
    movie_dir = str(cfg.get('library_dir') or os.path.join(DATA_DIR, 'discover_library')).strip()
    tv_dir = str(cfg.get('discover_tv_library_dir') or os.path.join(DATA_DIR, 'discover_tv_library')).strip()
    tv_lib_id, err = emby.resolve_discover_tv_library_id(cfg, create=tv_create)
    return movie_dir, tv_dir, tv_lib_id or '', err


def _sync_discovery_impl() -> Dict[str, Any]:
    cfg = emby.get_config()
    base_url = (cfg.get('base_url') or '').strip()
    api_key = emby.get_api_key(cfg)
    if not base_url or not api_key:
        raise RuntimeError('未配置 Emby 地址或 API Key')
    library_dir = str(cfg.get('library_dir') or '').strip()
    if not library_dir:
        raise RuntimeError('未配置占位发现库目录 library_dir')
    os.makedirs(library_dir, exist_ok=True)

    discover_lib_id, err = emby.resolve_discover_library_id(cfg)
    if err or not discover_lib_id:
        raise RuntimeError(err or '未找到「待订阅」媒体库')

    movie_dir, tv_dir, tv_lib_id, tv_err = _discover_dirs(cfg, tv_create=True)
    os.makedirs(movie_dir, exist_ok=True)
    os.makedirs(tv_dir, exist_ok=True)

    real_lib_ids, err = _resolve_real_library_ids(cfg, base_url, api_key, discover_lib_id, tv_lib_id)
    if err:
        raise RuntimeError(f'获取 Emby 媒体库失败: {err}')

    real_items: List[Dict[str, Any]] = []
    if real_lib_ids:
        real_items, err = emby.get_library_items(base_url, api_key, real_lib_ids)
        if err:
            raise RuntimeError(f'读取 Emby 真实媒体库失败: {err}')
    real_tmdb = set()
    real_title_years: Dict[Tuple[str, str], set] = {}
    for it in real_items:
        tid = str(it.get('tmdb_id') or '').strip()
        if tid.isdigit():
            real_tmdb.add(int(tid))
        nt = _norm_text(str(it.get('title') or ''))
        if nt:
            mt = 'tv' if it.get('media_type') == 'tv' else 'movie'
            try:
                y = int(it.get('year') or 0)
            except (TypeError, ValueError):
                y = 0
            real_title_years.setdefault((mt, nt), set()).add(y)

    def _is_real_owned(tid: Any, title: Any, year: Any, media_type: str = 'movie') -> bool:
        try:
            if tid and int(tid) > 0 and int(tid) in real_tmdb:
                return True
        except (TypeError, ValueError):
            pass
        nt = _norm_text(str(title or ''))
        years = real_title_years.get((media_type, nt))
        if not years:
            return False
        yr = str(year or '').strip()
        if yr.isdigit():
            return any(yy == 0 or abs(yy - int(yr)) <= 1 for yy in years)
        return True

    candidates = _fetch_candidates(cfg)
    tv_candidates = [it for it in candidates if _item_media_type(it) == 'tv']
    if tv_candidates and (tv_err or not tv_lib_id):
        raise RuntimeError(tv_err or '未找到或创建「待订阅剧集」电视剧占位库失败')
    if tv_err:
        logger.warning(f'[订阅发现库] 电视剧占位库未就绪（当前无电视剧候选）: {tv_err}')

    filtered = [it for it in candidates
                if not _is_real_owned(it.get('tmdb_id'), it.get('title'), it.get('year'),
                                      _item_media_type(it))]

    now = _now_str()
    changed = False
    added = updated = removed = 0

    with _db() as conn:
        existing = {int(r['tmdb_id']): dict(r) for r in conn.execute('SELECT * FROM discovery_items')}
        subs_rows = conn.execute(
            "SELECT tmdb_id, status FROM subscriptions WHERE status != 'cancelled'"
        ).fetchall()
        active_subs = {int(r['tmdb_id']): r['status'] for r in subs_rows}

        for it in filtered:
            tid = int(it['tmdb_id'])
            mt = _item_media_type(it)
            it['media_type'] = mt
            target_dir = tv_dir if mt == 'tv' else movie_dir
            old = existing.get(tid)
            new_folder, one_changed = _write_placeholder(target_dir, it, cfg)
            old_folder = (old or {}).get('folder_name') or ''
            old_mt = (old or {}).get('media_type') or 'movie'
            if old_folder and (old_folder != new_folder or old_mt != mt):
                old_dir = tv_dir if old_mt == 'tv' else movie_dir
                if _remove_placeholder(old_dir, old_folder):
                    one_changed = True
            sub_status = active_subs.get(tid)
            if sub_status == 'completed':
                item_status = 'completed'
            elif sub_status:
                item_status = 'subscribed'
            else:
                item_status = 'active'
            if old is None:
                conn.execute(
                    'INSERT INTO discovery_items(tmdb_id, title, original_title, year, release_date, '
                    'folder_name, status, created_at, updated_at, media_type) '
                    'VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
                    (tid, it.get('title') or '', it.get('original_title') or '', it.get('year') or '',
                     it.get('release_date') or '', new_folder, item_status, now, now, mt),
                )
                added += 1
                if one_changed:
                    changed = True
            else:
                if (old.get('title') != (it.get('title') or '') or
                        old.get('original_title') != (it.get('original_title') or '') or
                        old.get('year') != (it.get('year') or '') or
                        old.get('release_date') != (it.get('release_date') or '') or
                        old.get('folder_name') != new_folder or
                        old.get('status') != item_status or
                        old_mt != mt):
                    updated += 1
                conn.execute(
                    'UPDATE discovery_items SET title=?, original_title=?, year=?, release_date=?, '
                    'folder_name=?, status=?, media_type=?, updated_at=? WHERE tmdb_id=?',
                    (it.get('title') or '', it.get('original_title') or '', it.get('year') or '',
                     it.get('release_date') or '', new_folder, item_status, mt, now, tid),
                )
                if one_changed:
                    changed = True

        # 清理：已进入真实库、已完成、或已不在候选列表且无进行中订阅的占位条目
        keep_ids = {int(it['tmdb_id']) for it in filtered}
        for tid, old in existing.items():
            if tid in keep_ids:
                continue
            old_mt = old.get('media_type') or 'movie'
            in_real = _is_real_owned(tid, old.get('title'), old.get('year'), old_mt)
            sub_status = active_subs.get(tid)
            keep_for_sub = (not in_real) and sub_status in ('pending', 'waiting_release', 'transferred')
            if keep_for_sub:
                desired = 'subscribed'
                if old.get('status') != desired:
                    conn.execute('UPDATE discovery_items SET status=?, updated_at=? WHERE tmdb_id=?',
                                 (desired, now, tid))
                    updated += 1
                continue
            old_dir = tv_dir if old_mt == 'tv' else movie_dir
            if _remove_placeholder(old_dir, old.get('folder_name') or ''):
                changed = True
            conn.execute('DELETE FROM discovery_items WHERE tmdb_id=?', (tid,))
            removed += 1

    refresh_msg = ''
    if changed:
        ok, refresh_msg = emby.refresh_library(base_url, api_key)
        if not ok:
            logger.warning(f'[订阅发现库] 触发 Emby 刷新失败: {refresh_msg}')
    else:
        refresh_msg = '占位文件无变化，未触发 Emby 刷新'

    movie_count = sum(1 for it in filtered if _item_media_type(it) == 'movie')
    tv_count = len(filtered) - movie_count
    summary = (
        f'占位库同步完成：新增{added}，更新{updated}，移除{removed}，'
        f'当前候选{len(filtered)}（电影{movie_count}，电视剧{tv_count}，'
        f'真实库已排除{len(candidates) - len(filtered)}）'
    )
    logger.info(f'[订阅发现库] {summary}；{refresh_msg}')
    return {
        'success': True,
        'message': summary,
        'added': added,
        'updated': updated,
        'removed': removed,
        'candidates': len(filtered),
        'movie_candidates': movie_count,
        'tv_candidates': tv_count,
        'excluded_real': len(candidates) - len(filtered),
        'refresh': refresh_msg,
    }


def sync_discovery() -> Dict[str, Any]:
    return _run_sync_job('discovery', _sync_discovery_impl)


# ==================== 2. 收藏同步 ====================

def _initial_schedule(release_date: str, grace_days: int) -> Tuple[str, str]:
    """根据上映日期决定初始状态与下次搜索时间"""
    rel = _parse_dt((release_date or '').strip())
    now = _now()
    if rel and rel.date() > now.date():
        grace = rel + timedelta(days=max(0, grace_days))
        target = datetime.combine(grace.date(), dtime(0, 0, 0), tzinfo=BJ_TZ)
        return 'waiting_release', _fmt(target)
    return 'pending', _fmt(now)


def _find_disc_row_by_title_year(disc_rows: Dict[int, Dict[str, Any]], media_type: str,
                                 title: str, year: str) -> Optional[Dict[str, Any]]:
    nt = _norm_text(str(title or ''))
    if not nt:
        return None
    matches = []
    for d in disc_rows.values():
        if (_item_media_type(d) != media_type):
            continue
        if _norm_text(str(d.get('title') or '')) == nt or (
                d.get('original_title') and _norm_text(str(d.get('original_title'))) == nt):
            matches.append(d)
    if not matches:
        return None
    yr = str(year or '').strip()[:4]
    if yr.isdigit():
        y = int(yr)
        exact = [d for d in matches if str(d.get('year') or '').strip()[:4] == yr]
        if exact:
            return exact[0]
        near = [d for d in matches
                if str(d.get('year') or '').strip()[:4].isdigit()
                and abs(int(str(d.get('year')).strip()[:4]) - y) <= 1]
        if near:
            return near[0]
        no_year = [d for d in matches if not str(d.get('year') or '').strip()]
        return no_year[0] if no_year else None
    return matches[0] if len(matches) == 1 else None


def _sync_favorites_impl() -> Dict[str, Any]:
    cfg = emby.get_config()
    base_url = (cfg.get('base_url') or '').strip()
    api_key = emby.get_api_key(cfg)
    if not base_url or not api_key:
        raise RuntimeError('未配置 Emby 地址或 API Key')
    discover_lib_id, err = emby.resolve_discover_library_id(cfg)
    if err or not discover_lib_id:
        raise RuntimeError(err or '未找到「待订阅」媒体库')
    _, _, tv_lib_id, tv_err = _discover_dirs(cfg, tv_create=False)
    if tv_err:
        logger.info(f'[订阅收藏] 未找到电视剧占位库，仅同步电影占位库: {tv_err}')

    users, err = emby.get_users(base_url, api_key)
    if err:
        raise RuntimeError(f'获取 Emby 用户失败: {err}')
    wanted_users = {str(x) for x in (cfg.get('user_ids') or []) if str(x).strip()}
    if wanted_users:
        users = [u for u in users if u.get('id') in wanted_users]
    if not users:
        raise RuntimeError('没有可同步的 Emby 用户')

    libs: List[Tuple[str, str]] = [(discover_lib_id, 'movie')]
    if tv_lib_id:
        libs.append((tv_lib_id, 'tv'))

    raw_favs: List[Tuple[str, str, Dict[str, Any]]] = []
    ok_users_set = set()
    last_err = None
    for u in users:
        uid = u.get('id') or ''
        if not uid:
            continue
        for lib_id, lib_mt in libs:
            favs, ferr = emby.get_favorites_in_library(uid, lib_id, base_url, api_key)
            if ferr:
                last_err = ferr
                logger.warning(f'[订阅收藏] 读取用户 {u.get("name")}({uid}) 媒体库 {lib_id} 收藏失败: {ferr}')
                continue
            ok_users_set.add(uid)
            for it in favs:
                raw_favs.append((uid, lib_mt, it))
    ok_users = len(ok_users_set)
    if ok_users == 0:
        raise RuntimeError(f'读取 Emby 收藏失败: {last_err or "未知错误"}')

    now = _now()
    grace_days = int(cfg.get('release_grace_days') or 7)
    created = cancelled = 0
    with _db() as conn:
        disc_rows = {int(r['tmdb_id']): dict(r) for r in conn.execute('SELECT * FROM discovery_items')}
        active_rows = {int(r['tmdb_id']): dict(r)
                       for r in conn.execute("SELECT * FROM subscriptions WHERE status != 'cancelled'")}

        fav_owner: Dict[int, str] = {}
        fav_items: Dict[int, Dict[str, Any]] = {}
        for uid, lib_mt, it in raw_favs:
            tid_str = str(it.get('tmdb_id') or '').strip()
            tid_int = None
            if tid_str.lstrip('-').isdigit():
                cand = int(tid_str)
                if cand in disc_rows:
                    tid_int = cand
            if tid_int is None:
                mt = 'tv' if it.get('media_type') == 'tv' else lib_mt
                disc = _find_disc_row_by_title_year(disc_rows, mt, str(it.get('title') or ''),
                                                    str(it.get('year') or ''))
                if disc is not None:
                    tid_int = int(disc['tmdb_id'])
            if tid_int is None:
                logger.debug(f'[订阅收藏] 收藏条目「{it.get("title")}」({it.get("year")}) 不在发现库记录中，跳过')
                continue
            fav_owner.setdefault(tid_int, uid)
            fav_items.setdefault(tid_int, it)

        for tid, uid in fav_owner.items():
            disc = disc_rows.get(tid)
            if disc is None:
                continue
            existing = active_rows.get(tid)
            if existing:
                desired = 'completed' if existing.get('status') == 'completed' else 'subscribed'
                if disc.get('status') != desired:
                    conn.execute('UPDATE discovery_items SET status=?, updated_at=? WHERE tmdb_id=?',
                                 (desired, _fmt(now), tid))
                continue
            item = fav_items.get(tid) or {}
            title = disc.get('title') or item.get('title') or ''
            original_title = disc.get('original_title') or ''
            year = disc.get('year') or item.get('year') or ''
            release_date = disc.get('release_date') or ''
            media_type = _item_media_type(disc)
            status, next_run = _initial_schedule(release_date, grace_days)
            cur = conn.execute(
                'INSERT INTO subscriptions(tmdb_id, title, original_title, year, release_date, status, '
                'source, emby_user_id, attempts, next_run_at, created_at, updated_at, media_type) '
                'VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?, ?, ?)',
                (tid, title, original_title, year, release_date, status, 'emby_favorite', uid,
                 next_run, _fmt(now), _fmt(now), media_type),
            )
            sub_id = int(cur.lastrowid)
            tip = '待上映，上映宽限期后自动搜索' if status == 'waiting_release' else '等待搜索'
            _add_event(conn, sub_id, tid, 'created', f'用户收藏「{title}」({year})，创建订阅（{tip}）')
            conn.execute('UPDATE discovery_items SET status=?, updated_at=? WHERE tmdb_id=?',
                         ('subscribed', _fmt(now), tid))
            active_rows[tid] = {'id': sub_id, 'tmdb_id': tid, 'status': status, 'source': 'emby_favorite'}
            created += 1

        # 取消收藏：仅取消尚未转存的订阅，已转存/已完成不受影响
        now_str = _fmt(now)
        for tid, row in active_rows.items():
            if row.get('source') != 'emby_favorite':
                continue
            if row.get('status') not in ('pending', 'waiting_release'):
                continue
            if tid in fav_owner:
                continue
            conn.execute('UPDATE subscriptions SET status=?, updated_at=? WHERE id=?',
                         ('cancelled', now_str, row['id']))
            _add_event(conn, row['id'], tid, 'cancelled',
                       f'用户取消收藏「{row.get("title") or ""}」，已取消尚未转存的订阅')
            if tid in disc_rows:
                conn.execute('UPDATE discovery_items SET status=?, updated_at=? WHERE tmdb_id=?',
                             ('active', now_str, tid))
            cancelled += 1

    summary = f'收藏同步完成：同步用户{ok_users}个，新增订阅{created}，取消订阅{cancelled}'
    logger.info(f'[订阅收藏] {summary}')
    return {
        'success': True,
        'message': summary,
        'users': ok_users,
        'created': created,
        'cancelled': cancelled,
        'favorites': len(fav_owner),
    }


def sync_favorites() -> Dict[str, Any]:
    return _run_sync_job('favorites', _sync_favorites_impl)


# ==================== 3. 搜索、评分、转存 ====================

def _extract_infohash(magnet: str) -> str:
    m = re.search(r'btih:([a-zA-Z0-9]+)', magnet or '')
    return m.group(1).lower() if m else (magnet or '')[:64]


def _parse_size_gb(text: str) -> float:
    if not text:
        return 0.0
    m = re.search(r'(\d+(?:\.\d+)?)\s*(TB|GB|G|MB)\b', str(text), re.IGNORECASE)
    if not m:
        return 0.0
    try:
        num = float(m.group(1))
    except ValueError:
        return 0.0
    unit = m.group(2).upper()
    if unit == 'TB':
        return num * 1024
    if unit in ('GB', 'G'):
        return num
    if unit == 'MB':
        return num / 1024
    return 0.0


def _norm_text(s: str) -> str:
    s = (s or '').lower()
    return re.sub(r'[\s\W_]+', '', s, flags=re.UNICODE)


def _title_target_matches(target: str, raw_text: str, norm_text: str) -> bool:
    """校验候选标题是否命中订阅片名。

    纯英文片名按完整单词序列匹配，避免 Zookeeper 误命中 The.Zookeepers.Wife；
    含中文等非 ASCII 的片名使用规范化后的连续子串匹配。
    """
    target = str(target or '').strip()
    if not target:
        return False
    if not re.search(r'[^\x00-\x7f]', target):
        t_tokens = re.findall(r'[a-z0-9]+', target.lower())
        c_tokens = re.findall(r'[a-z0-9]+', (raw_text or '').lower())
        n = len(t_tokens)
        if n == 0 or len(c_tokens) < n:
            return False
        return any(c_tokens[i:i + n] == t_tokens for i in range(len(c_tokens) - n + 1))
    nt = _norm_text(target)
    return bool(nt and nt in norm_text)


def _candidate_year_matches(sub_year: str, raw_title: str) -> bool:
    """候选标题带年份时校验年份（允许 ±1 年上映差异），避免同名/近名不同年份误匹配"""
    m = re.search(r'(19|20)\d{2}', str(sub_year or ''))
    if not m:
        return True
    target_year = int(m.group(0))
    years = [int(y) for y in re.findall(r'(?<!\d)((?:19|20)\d{2})(?!\d)', raw_title or '')]
    if not years:
        return True
    return any(abs(y - target_year) <= 1 for y in years)


def _keyword_hit(keyword: str, text: str) -> bool:
    """匹配自定义关键词；短英文词按词边界匹配，避免 ALT 命中 salt 之类误判"""
    kw = (keyword or '').strip().lower()
    if not kw:
        return False
    t = (text or '').lower()
    if len(kw) <= 4 and re.fullmatch(r'[a-z0-9]+', kw):
        return re.search(r'(?<![a-z0-9])' + re.escape(kw) + r'(?![a-z0-9])', t) is not None
    return kw in t


def _detect_resolution(title: str) -> str:
    low = (title or '').lower()
    if re.search(r'2160p|\b4k\b|\buhd\b', low):
        return '2160p'
    if '1080p' in low:
        return '1080p'
    if '720p' in low:
        return '720p'
    if '480p' in low:
        return '480p'
    return ''


def _search_one_source(source: str, keyword: str) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    try:
        if source == 'local':
            import forum_monitor
            res = forum_monitor.search_local_magnets(keyword, page=1, page_size=60)
            for r in (res.get('results') or []):
                if r.get('magnet'):
                    out.append({
                        'title': str(r.get('title') or ''),
                        'magnet': str(r.get('magnet') or ''),
                        'source': 'local',
                        'size': '',
                        'year': '',
                    })
        elif source == 'bt0':
            import bt0_library
            if not bt0_library.is_configured():
                return []
            res = bt0_library.search(keyword, page=1)
            for r in (res.get('results') or []):
                if r.get('magnet'):
                    out.append({
                        'title': str(r.get('title') or ''),
                        'magnet': str(r.get('magnet') or ''),
                        'source': 'bt0',
                        'size': str(r.get('size') or ''),
                        'year': '',
                    })
        elif source == 'mp':
            import moviepilot
            import qbittorrent
            if not moviepilot.is_configured():
                return []
            if not qbittorrent.is_configured():
                logger.warning('[订阅搜索] MoviePilot PT 来源需要先配置 qBittorrent，本次跳过')
                return []
            for ti in moviepilot.search_title(keyword, mtype='movie', page=1):
                title = str(ti.get('title') or '').strip()
                if not title:
                    continue
                size_gb = 0.0
                try:
                    size_gb = float(ti.get('size') or 0) / (1024 ** 3)
                except (TypeError, ValueError):
                    size_gb = 0.0
                out.append({
                    'title': title,
                    'description': str(ti.get('description') or ''),
                    'magnet': '',
                    'source': 'mp',
                    'size': f'{size_gb:.2f} GB' if size_gb > 0 else '',
                    'year': '',
                    'needs_magnet': True,
                    'enclosure': str(ti.get('enclosure') or ''),
                    'page_url': str(ti.get('page_url') or ''),
                    'site_name': str(ti.get('site_name') or ''),
                    'seeders': int(ti.get('seeders') or 0),
                    'site_cookie': str(ti.get('site_cookie') or ''),
                    'site_ua': str(ti.get('site_ua') or ''),
                    'site_proxy': bool(ti.get('site_proxy')),
                })
        elif source == 'remote':
            import baidu_forum
            res = baidu_forum.search(keyword, page=1)
            threads = (res.get('results') or [])[:8]
            if threads:
                tids = [str(t.get('tid')) for t in threads if t.get('tid')]
                title_by_tid = {str(t.get('tid')): str(t.get('title') or '') for t in threads}
                got = baidu_forum.batch_get_magnets(tids, max_workers=4) if tids else {}
                for m in (got.get('success') or []):
                    if m.get('magnet'):
                        tid = str(m.get('tid') or '')
                        out.append({
                            'title': title_by_tid.get(tid) or str(m.get('name') or ''),
                            'magnet': str(m.get('magnet') or ''),
                            'source': 'remote',
                            'size': '',
                            'year': '',
                        })
    except Exception as e:
        logger.warning(f'[订阅搜索] 来源 {source} 关键词「{keyword}」搜索失败: {e}')
    return out


def _search_best_candidate(sub: Dict[str, Any], cfg: Dict[str, Any]) -> Tuple[Optional[Dict[str, Any]], int, str]:
    keywords: List[str] = []
    for k in (sub.get('title') or '', sub.get('original_title') or ''):
        k = str(k).strip()
        if k and k not in keywords:
            keywords.append(k)
    if not keywords:
        return None, 0, '缺少片名'
    # 订阅统一只匹配本地库；PT 站点搜索独立到搜索页
    sources = ['local']

    tasks = [(src, kw) for src in sources for kw in keywords]
    raw: List[Dict[str, Any]] = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=min(4, len(tasks))) as pool:
        futures = [pool.submit(_search_one_source, src, kw) for src, kw in tasks]
        for fut in concurrent.futures.as_completed(futures):
            try:
                raw.extend(fut.result() or [])
            except Exception:
                continue

    seen = set()
    uniq: List[Dict[str, Any]] = []
    for c in raw:
        magnet = (c.get('magnet') or '').strip()
        if not magnet and not c.get('needs_magnet'):
            continue
        if magnet:
            h = _extract_infohash(magnet)
        else:
            h = 'mp:' + str(c.get('page_url') or c.get('title') or '')
        if h in seen:
            continue
        seen.add(h)
        uniq.append(c)

    targets: List[str] = []
    for t in (sub.get('title') or '', sub.get('original_title') or ''):
        t = str(t).strip()
        if t and t not in targets:
            targets.append(t)
    # 自定义匹配规则：附加匹配关键词（别名）扩展片名匹配
    for kw in (cfg.get('match_keywords') or []):
        kw = str(kw).strip()
        if kw and kw not in targets:
            targets.append(kw)
    include_kws = [str(x).strip().lower() for x in (cfg.get('match_include_keywords') or []) if str(x).strip()]
    exclude_kws = [str(x).strip().lower() for x in (cfg.get('match_exclude_keywords') or []) if str(x).strip()]
    try:
        min_size_gb = max(0.0, float(cfg.get('match_min_size_gb') or 0))
    except (TypeError, ValueError):
        min_size_gb = 0.0
    try:
        max_size_gb = max(0.0, float(cfg.get('match_max_size_gb') or 0))
    except (TypeError, ValueError):
        max_size_gb = 0.0
    try:
        min_seeders = max(0, int(cfg.get('match_min_seeders') or 0))
    except (TypeError, ValueError):
        min_seeders = 0
    prefer = [str(x).lower() for x in (cfg.get('prefer_resolutions') or ['2160p', '1080p', '720p'])]
    scored: List[Tuple[Tuple[Any, ...], Dict[str, Any]]] = []
    rule_skipped = 0
    for c in uniq:
        title = str(c.get('title') or '')
        desc = str(c.get('description') or '')
        low = (title + ' ' + desc).lower()
        if any(b in low for b in _BAD_TITLE_KEYWORDS):
            continue
        if include_kws and not any(_keyword_hit(k, low) for k in include_kws):
            rule_skipped += 1
            continue
        if exclude_kws and any(_keyword_hit(k, low) for k in exclude_kws):
            rule_skipped += 1
            continue
        if not _candidate_year_matches(str(sub.get('year') or ''), title):
            continue
        norm = _norm_text(title + ' ' + desc)
        if not any(_title_target_matches(t, low, norm) for t in targets):
            continue
        if min_seeders > 0 and 'seeders' in c:
            try:
                cand_seeders = int(c.get('seeders') or 0)
            except (TypeError, ValueError):
                cand_seeders = 0
            if cand_seeders < min_seeders:
                rule_skipped += 1
                continue
        size_gb = _parse_size_gb(str(c.get('size') or '') + ' ' + title)
        if min_size_gb > 0 and size_gb > 0 and size_gb < min_size_gb:
            rule_skipped += 1
            continue
        if max_size_gb > 0 and size_gb > max_size_gb:
            rule_skipped += 1
            continue
        res = _detect_resolution(title)
        if res in prefer:
            res_score = len(prefer) - prefer.index(res)
        else:
            res_score = 0
        try:
            src_idx = _SOURCE_ORDER.index(c.get('source') or '')
            src_score = len(_SOURCE_ORDER) - src_idx
        except ValueError:
            src_score = 0
        score = (res_score, src_score, size_gb, len(title))
        scored.append((score, dict(c)))
    if not scored:
        if rule_skipped:
            return None, len(uniq), f'匹配到资源但被自定义匹配规则过滤（{rule_skipped} 条）'
        return None, len(uniq), '未找到标题匹配的可用磁力资源'
    scored.sort(key=lambda x: x[0], reverse=True)
    import moviepilot
    for score, cand in scored:
        if cand.get('source') == 'mp':
            try:
                prepared = moviepilot.prepare_torrent(cand)
            except Exception as e:
                logger.warning(f'[订阅搜索] PT 种子获取失败: {e}')
                prepared = {}
            if prepared:
                cand['torrent_bytes'] = prepared['bytes']
                cand['infohash'] = prepared['infohash']
                cand['magnet'] = prepared['magnet']
                cand['_score'] = score
                return cand, len(uniq), ''
            continue
        if cand.get('magnet'):
            cand['_score'] = score
            return cand, len(uniq), ''
    return None, len(uniq), '匹配到资源但种子/磁力获取失败'


def _get_save_dir(cfg: Dict[str, Any]) -> Optional[str]:
    # 优先使用订阅单独设置的 115 目录 cid
    custom_cid = str(cfg.get('save_dir_cid') or '').strip()
    if custom_cid and custom_cid != '0':
        return custom_cid
    dir_name = str(cfg.get('save_dir_name') or '订阅待整理').strip() or '订阅待整理'
    try:
        root_cid, _root_name = cloud115.get_default_save_path()
        if not root_cid or str(root_cid) == '0':
            return None
        ok, _msg, items = cloud115.list_files(str(root_cid), show_dir=1)
        if ok:
            for it in items:
                if it.get('type') == 'dir' and it.get('name') == dir_name:
                    return it.get('cid')
        ok, _msg = cloud115.create_dir(str(root_cid), dir_name)
        if ok:
            ok2, _msg2, items2 = cloud115.list_files(str(root_cid), show_dir=1)
            if ok2:
                for it in items2:
                    if it.get('type') == 'dir' and it.get('name') == dir_name:
                        return it.get('cid')
        return str(root_cid)
    except Exception as e:
        logger.warning(f'[订阅转存] 获取订阅目录失败，使用默认保存目录: {e}')
        return None


def _next_retry(attempts: int) -> str:
    delays = [15 * 60, 3600, 6 * 3600, 24 * 3600]
    idx = min(max(attempts - 1, 0), len(delays) - 1)
    return _fmt(_now() + timedelta(seconds=delays[idx]))


def _parse_rel_dt(s: str) -> Optional[datetime]:
    try:
        return datetime.strptime(str(s).strip()[:10], '%Y-%m-%d').replace(tzinfo=BJ_TZ)
    except Exception:
        return None


def _wechat_notify_configured() -> bool:
    try:
        import wechat_work
        wc = wechat_work.load_config()
        return bool(
            str(wc.get('corpid') or '').strip()
            and str(wc.get('corpsecret') or '').strip()
            and str(wc.get('agentid') or '').strip()
        )
    except Exception:
        return False


def _process_pending_impl(force: bool = False) -> Dict[str, Any]:
    cfg = emby.get_config()
    base_url = (cfg.get('base_url') or '').strip()
    api_key = emby.get_api_key(cfg)
    if not base_url or not api_key:
        raise RuntimeError('未配置 Emby 地址或 API Key')

    discover_lib_id, err = emby.resolve_discover_library_id(cfg)
    if err or not discover_lib_id:
        raise RuntimeError(err or '未找到「待订阅」媒体库')
    movie_dir, tv_dir, tv_lib_id, _tv_err = _discover_dirs(cfg, tv_create=False)
    real_lib_ids, err = _resolve_real_library_ids(cfg, base_url, api_key, discover_lib_id, tv_lib_id)
    if err:
        raise RuntimeError(f'获取 Emby 媒体库失败: {err}')

    real_tmdb = set()
    real_title_years: Dict[Tuple[str, str], set] = {}
    real_check_err = None
    if real_lib_ids:
        real_items, real_check_err = emby.get_library_items(base_url, api_key, real_lib_ids)
        if real_check_err:
            logger.warning(f'[订阅处理] 读取真实媒体库失败，跳过入库检测: {real_check_err}')
        else:
            for it in real_items:
                tid = str(it.get('tmdb_id') or '').strip()
                if tid.isdigit():
                    real_tmdb.add(int(tid))
                nt = _norm_text(str(it.get('title') or ''))
                if nt:
                    mt = 'tv' if it.get('media_type') == 'tv' else 'movie'
                    try:
                        y = int(it.get('year') or 0)
                    except (TypeError, ValueError):
                        y = 0
                    real_title_years.setdefault((mt, nt), set()).add(y)

    def _real_owned_by_title(media_type: str, title: str, year: str) -> bool:
        nt = _norm_text(str(title or ''))
        if not nt:
            return False
        years = real_title_years.get((media_type, nt))
        if not years:
            return False
        yr = str(year or '').strip()[:4]
        if yr.isdigit():
            y = int(yr)
            return any(yy == 0 or abs(yy - y) <= 1 for yy in years)
        return True

    now = _now()
    now_str = _fmt(now)
    completed = transferred = failed = 0
    removed_placeholders = False
    grace_days = int(cfg.get('release_grace_days') or 7)
    auto_transfer = bool(cfg.get('auto_transfer', True))
    notify_no_resource = bool(cfg.get('notify_no_resource', True)) and _wechat_notify_configured()
    no_resource_notices: List[Dict[str, Any]] = []
    auto_clean_targets: List[Optional[str]] = []

    with _db() as conn:
        # 1) 入库检测：真实媒体库出现即完成，并移除占位
        if not real_check_err and (real_tmdb or real_title_years):
            rows = conn.execute(
                "SELECT * FROM subscriptions WHERE status IN ('pending', 'waiting_release', 'transferred')"
            ).fetchall()
            for row in rows:
                tid = int(row['tmdb_id'])
                media_type = _item_media_type({'media_type': row['media_type']})
                matched = (tid > 0 and tid in real_tmdb)
                if not matched:
                    matched = _real_owned_by_title(media_type, str(row['title'] or ''),
                                                   str(row['year'] or ''))
                if not matched:
                    continue
                conn.execute(
                    "UPDATE subscriptions SET status='completed', completed_at=?, updated_at=?, last_error='' "
                    "WHERE id=?",
                    (now_str, now_str, row['id']),
                )
                _add_event(conn, row['id'], tid, 'completed',
                           f'「{row["title"]}」已出现在 Emby 真实媒体库，订阅完成')
                disc = conn.execute(
                    'SELECT folder_name, media_type FROM discovery_items WHERE tmdb_id=?', (tid,)
                ).fetchone()
                if disc:
                    disc_mt = disc['media_type'] or media_type
                    target_dir = tv_dir if disc_mt == 'tv' else movie_dir
                    _save_completed_poster(target_dir, disc['folder_name'] or '', tid, disc_mt)
                    if _remove_placeholder(target_dir, disc['folder_name'] or ''):
                        removed_placeholders = True
                    conn.execute('DELETE FROM discovery_items WHERE tmdb_id=?', (tid,))
                completed += 1

        # 2) 处理到期订阅（含 waiting_release 到期后转 pending）
        if force:
            due_rows = conn.execute(
                "SELECT * FROM subscriptions WHERE status IN ('pending', 'waiting_release') ORDER BY id LIMIT 50"
            ).fetchall()
        else:
            due_rows = conn.execute(
                "SELECT * FROM subscriptions WHERE status IN ('pending', 'waiting_release') "
                "AND (next_run_at='' OR next_run_at<=?) ORDER BY id LIMIT 10",
                (now_str,),
            ).fetchall()

        for row in due_rows:
            sub = dict(row)
            sub_id = int(sub['id'])
            tid = int(sub['tmdb_id'])
            rel = _parse_rel_dt(sub.get('release_date') or '')
            if rel and rel.date() > now.date():
                grace_dt = datetime.combine((rel + timedelta(days=max(0, grace_days))).date(),
                                            dtime(0, 0, 0), tzinfo=BJ_TZ)
                if now < grace_dt:
                    grace_str = _fmt(grace_dt)
                    if sub.get('status') != 'waiting_release' or sub.get('next_run_at') != grace_str:
                        conn.execute(
                            "UPDATE subscriptions SET status='waiting_release', next_run_at=?, updated_at=? "
                            "WHERE id=?",
                            (grace_str, now_str, sub_id),
                        )
                        _add_event(conn, sub_id, tid, 'waiting_release',
                                   f'「{sub["title"]}」尚未上映，将于 {grace_str} 后自动搜索')
                    continue
                if sub.get('status') == 'waiting_release':
                    conn.execute("UPDATE subscriptions SET status='pending', updated_at=? WHERE id=?",
                                 (now_str, sub_id))
                    sub['status'] = 'pending'

            if not auto_transfer:
                conn.execute("UPDATE subscriptions SET last_error=?, updated_at=? WHERE id=?",
                             ('自动下载/转存已关闭', now_str, sub_id))
                continue

            best, count, err_msg = _search_best_candidate(sub, cfg)
            if best is None:
                new_attempts = int(sub.get('attempts') or 0) + 1
                next_run = _next_retry(new_attempts)
                conn.execute(
                    "UPDATE subscriptions SET attempts=?, last_error=?, next_run_at=?, updated_at=? WHERE id=?",
                    (new_attempts, err_msg or '未找到匹配资源', next_run, now_str, sub_id),
                )
                _add_event(conn, sub_id, tid, 'search_miss',
                           f'「{sub["title"]}」搜索未命中（候选{count}条，{err_msg or "无匹配"}），'
                           f'第{new_attempts}次尝试，下次重试 {next_run}')
                if notify_no_resource:
                    cutoff = _fmt(now - timedelta(hours=12))
                    recent_notify = conn.execute(
                        "SELECT 1 FROM subscription_events WHERE subscription_id=? "
                        "AND event='no_resource_notify' AND created_at>=? LIMIT 1",
                        (sub_id, cutoff),
                    ).fetchone()
                    if recent_notify is None:
                        no_resource_notices.append({
                            'subscription_id': sub_id,
                            'tmdb_id': tid,
                            'title': sub.get('title') or '',
                            'year': sub.get('year') or '',
                            'error': err_msg or '未找到匹配资源',
                        })
                failed += 1
                continue

            is_mp = (best.get('source') == 'mp')
            save_path_id = None
            if is_mp:
                import qbittorrent
                qb_cfg = qbittorrent.get_config()
                ok, msg = qbittorrent.add_torrent_bytes(
                    best.get('torrent_bytes') or b'',
                    infohash=str(best.get('infohash') or ''),
                    filename=(str(best.get('infohash') or 'subscription') + '.torrent'),
                )
                via_desc = f'qBittorrent 下载（目录 {qb_cfg.get("save_path") or ""}）'
            else:
                save_path_id = _get_save_dir(cfg)
                ok, msg = cloud115.add_offline_task(best['magnet'], save_path_id=save_path_id)
                via_desc = '115 离线下载'
            if ok:
                magnet_hash = best.get('infohash') or _extract_infohash(best['magnet'])
                conn.execute(
                    "UPDATE subscriptions SET status='transferred', magnet=?, magnet_hash=?, "
                    "candidate_title=?, candidate_source=?, save_path_id=?, last_error='', updated_at=? WHERE id=?",
                    (best.get('magnet') or '', magnet_hash, best.get('title') or '', best.get('source') or '',
                     str(save_path_id or ''), now_str, sub_id),
                )
                _add_event(conn, sub_id, tid, 'transferred',
                           f'「{sub["title"]}」命中资源「{best.get("title")}」'
                           f'（来源:{best.get("source")}），已添加到 {via_desc}')
                try:
                    import transfer_history
                    transfer_history.add_record(
                        movie_id='', page='', movie_name=sub.get('title') or '',
                        magnet=best.get('magnet') or '', success=True, message=msg, source='subscription',
                    )
                except Exception:
                    pass
                if not is_mp and save_path_id not in auto_clean_targets:
                    auto_clean_targets.append(save_path_id)
                transferred += 1
                logger.info(f'[订阅转存] 「{sub["title"]}」提交成功: {best.get("title")} -> {via_desc}')
            else:
                new_attempts = int(sub.get('attempts') or 0) + 1
                next_run = _next_retry(new_attempts)
                conn.execute(
                    "UPDATE subscriptions SET attempts=?, last_error=?, next_run_at=?, updated_at=? WHERE id=?",
                    (new_attempts, msg, next_run, now_str, sub_id),
                )
                _add_event(conn, sub_id, tid, 'transfer_failed',
                           f'「{sub["title"]}」转存/下载提交失败: {msg}，第{new_attempts}次尝试，下次重试 {next_run}')
                failed += 1

    # 115 订阅转存成功后，复用转存后自动维护：四轮延迟清理无效小文件 + 去除文件夹站点前缀
    for clean_cid in auto_clean_targets:
        try:
            from blueprints.cloud115_bp import _schedule_auto_clean
            _schedule_auto_clean(clean_cid)
        except Exception as e:
            logger.warning(f'[订阅转存] 登记自动清理/去前缀失败 cid={clean_cid}: {e}')

    if no_resource_notices:
        try:
            import wechat_work
            sent_count = 0
            for start in range(0, len(no_resource_notices), 8):
                batch = no_resource_notices[start:start + 8]
                lines = [f'- 《{n["title"]}》({n["year"]})：{n["error"]}' for n in batch]
                content = ('【115Transfer】订阅本地库无资源提醒\n'
                           f'以下 {len(batch)} 部影片在本地库未匹配到可用资源：\n'
                           + '\n'.join(lines) +
                           '\n可到网页「搜索 → PT 站点搜索」手动查找。')
                sent, send_msg = wechat_work.send_wechat_message(content)
                if not sent:
                    logger.warning(f'[订阅提醒] 无资源提醒发送失败: {send_msg}')
                    continue
                sent_count += len(batch)
                with _db() as conn:
                    for n in batch:
                        _add_event(conn, n['subscription_id'], n['tmdb_id'], 'no_resource_notify',
                                   f'「{n["title"]}」本地库无资源，已发送企业微信提醒')
            if sent_count:
                logger.info(f'[订阅提醒] 已发送无资源提醒 {sent_count} 条')
        except Exception as e:
            logger.warning(f'[订阅提醒] 无资源提醒发送异常: {e}')

    if removed_placeholders:
        ok, rmsg = emby.refresh_library(base_url, api_key)
        if not ok:
            logger.warning(f'[订阅处理] 移除占位后刷新 Emby 失败: {rmsg}')

    summary = (f'订阅处理完成：完成入库{completed}，新增转存/下载{transferred}，'
               f'未命中/失败{failed}')
    logger.info(f'[订阅处理] {summary}')
    return {
        'success': True,
        'message': summary,
        'completed': completed,
        'transferred': transferred,
        'failed': failed,
        'processed': len(due_rows),
    }


def process_pending(force: bool = False) -> Dict[str, Any]:
    return _run_sync_job('process', _process_pending_impl, force=force)


# ==================== 手动搜索添加（老电影/冷门片） ====================

def _get_real_tmdb_ids(cfg: Dict[str, Any], base_url: str, api_key: str,
                       discover_lib_id: str) -> Tuple[Optional[set], Optional[str]]:
    tv_lib_id, _ = emby.resolve_discover_tv_library_id(
        cfg, base_url=base_url, api_key=api_key, create=False,
    )
    real_lib_ids, err = _resolve_real_library_ids(cfg, base_url, api_key, discover_lib_id, tv_lib_id)
    if err:
        return None, err
    if not real_lib_ids:
        return set(), None
    items, err = emby.get_library_items(base_url, api_key, real_lib_ids)
    if err:
        return None, err
    ids = set()
    for it in items:
        tid = str(it.get('tmdb_id') or '').strip()
        if tid.isdigit():
            ids.add(int(tid))
    return ids, None


def search_tmdb_movies(query: str, year: str = '', page: int = 1) -> List[Dict[str, Any]]:
    """搜索 TMDB 电影（海报墙全局搜索 / 手动添加老电影入口）"""
    q = str(query or '').strip()
    if not q:
        raise RuntimeError('请输入片名关键词')
    try:
        page_num = max(1, min(500, int(page or 1)))
    except (TypeError, ValueError):
        page_num = 1
    params: Dict[str, Any] = {'query': q, 'page': page_num, 'include_adult': 'false'}
    if str(year or '').strip().isdigit():
        params['primary_release_year'] = int(str(year).strip())
    data = _tmdb_get('/search/movie', params)
    results = data.get('results') or []
    real_ids: set = set()
    cfg = emby.get_config()
    if emby.is_configured(cfg):
        base_url = (cfg.get('base_url') or '').strip()
        api_key = emby.get_api_key(cfg)
        discover_lib_id, err = emby.resolve_discover_library_id(cfg)
        if not err and discover_lib_id:
            ids, _e = _get_real_tmdb_ids(cfg, base_url, api_key, discover_lib_id)
            if ids is not None:
                real_ids = ids
    with _db() as conn:
        disc_map = {int(r['tmdb_id']): r['status']
                    for r in conn.execute('SELECT tmdb_id, status FROM discovery_items')}
        sub_map = {int(r['tmdb_id']): r['status']
                   for r in conn.execute("SELECT tmdb_id, status FROM subscriptions WHERE status != 'cancelled'")}
    out: List[Dict[str, Any]] = []
    for r in results[:20]:
        tid = r.get('id')
        if not tid:
            continue
        tid_int = int(tid)
        release_date = str(r.get('release_date') or '')
        out.append({
            'tmdb_id': tid_int,
            'title': str(r.get('title') or r.get('original_title') or ''),
            'original_title': str(r.get('original_title') or ''),
            'year': release_date[:4],
            'release_date': release_date,
            'overview': str(r.get('overview') or ''),
            'poster_path': str(r.get('poster_path') or ''),
            'vote_average': r.get('vote_average') or 0,
            'in_library': tid_int in real_ids,
            'in_discovery': tid_int in disc_map,
            'subscription_status': sub_map.get(tid_int, ''),
        })
    return out


def add_manual_movie(tmdb_id: int, subscribe: bool = False) -> Dict[str, Any]:
    """把手动搜索到的影片加入占位发现库；subscribe=True 时同时直接创建订阅"""
    cfg = emby.get_config()
    base_url = (cfg.get('base_url') or '').strip()
    api_key = emby.get_api_key(cfg)
    if not base_url or not api_key:
        return {'success': False, 'message': '未配置 Emby 地址或 API Key'}
    library_dir = str(cfg.get('library_dir') or '').strip()
    if not library_dir:
        return {'success': False, 'message': '未配置占位发现库目录'}
    os.makedirs(library_dir, exist_ok=True)
    discover_lib_id, err = emby.resolve_discover_library_id(cfg)
    if err or not discover_lib_id:
        return {'success': False, 'message': err or '未找到「待订阅」媒体库'}

    try:
        tid = int(tmdb_id)
    except (TypeError, ValueError):
        return {'success': False, 'message': '无效的 TMDB ID'}
    if tid <= 0:
        return {'success': False, 'message': '无效的 TMDB ID'}

    real_ids, real_err = _get_real_tmdb_ids(cfg, base_url, api_key, discover_lib_id)
    if real_err:
        return {'success': False, 'message': f'读取 Emby 媒体库失败: {real_err}'}
    if real_ids and tid in real_ids:
        return {'success': False, 'message': '该影片已在 Emby 真实媒体库中，无需订阅'}

    try:
        detail = _tmdb_get(f'/movie/{tid}', {'append_to_response': 'external_ids'})
    except Exception as e:
        return {'success': False, 'message': f'获取 TMDB 详情失败: {e}'}
    release_date = str(detail.get('release_date') or '')
    item = {
        'tmdb_id': tid,
        'title': str(detail.get('title') or detail.get('original_title') or '').strip(),
        'original_title': str(detail.get('original_title') or '').strip(),
        'year': release_date[:4],
        'release_date': release_date,
        'overview': str(detail.get('overview') or ''),
        'poster_path': str(detail.get('poster_path') or ''),
        'backdrop_path': str(detail.get('backdrop_path') or ''),
        'vote_average': detail.get('vote_average') or 0,
        'runtime': int(detail.get('runtime') or 0),
        'genres': [g.get('name') for g in (detail.get('genres') or []) if g.get('name')],
        'imdb_id': str(((detail.get('external_ids') or {}).get('imdb_id')) or ''),
        'tagline': str(detail.get('tagline') or ''),
    }
    if not item['title']:
        return {'success': False, 'message': 'TMDB 未返回影片标题'}

    folder_name, changed = _write_placeholder(library_dir, item, cfg)
    now = _now()
    now_str = _fmt(now)
    grace_days = int(cfg.get('release_grace_days') or 7)
    created_sub = False
    sub_id = 0
    with _db() as conn:
        existing = conn.execute('SELECT * FROM discovery_items WHERE tmdb_id=?', (tid,)).fetchone()
        if existing and existing['folder_name'] and existing['folder_name'] != folder_name:
            if _remove_placeholder(library_dir, existing['folder_name'] or ''):
                changed = True
        active_sub = conn.execute(
            "SELECT * FROM subscriptions WHERE tmdb_id=? AND status != 'cancelled' ORDER BY id DESC LIMIT 1",
            (tid,),
        ).fetchone()
        if subscribe and active_sub is None:
            status, next_run = _initial_schedule(release_date, grace_days)
            cur = conn.execute(
                'INSERT INTO subscriptions(tmdb_id, title, original_title, year, release_date, status, '
                'source, emby_user_id, attempts, next_run_at, created_at, updated_at, media_type) '
                'VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?, ?, ?)',
                (tid, item['title'], item['original_title'], item['year'], release_date, status,
                 'manual', '', next_run, now_str, now_str, 'movie'),
            )
            sub_id = int(cur.lastrowid)
            _add_event(conn, sub_id, tid, 'created',
                       f'手动添加订阅「{item["title"]}」({item["year"]})')
            active_sub = {'status': status}
            created_sub = True
        disc_status = 'subscribed' if active_sub is not None else 'active'
        if existing is None:
            conn.execute(
                'INSERT INTO discovery_items(tmdb_id, title, original_title, year, release_date, '
                'folder_name, status, created_at, updated_at, media_type) '
                'VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
                (tid, item['title'], item['original_title'], item['year'], release_date,
                 folder_name, disc_status, now_str, now_str, 'movie'),
            )
        else:
            conn.execute(
                'UPDATE discovery_items SET title=?, original_title=?, year=?, release_date=?, '
                'folder_name=?, status=?, media_type=?, updated_at=? WHERE tmdb_id=?',
                (item['title'], item['original_title'], item['year'], release_date,
                 folder_name, disc_status, 'movie', now_str, tid),
            )

    ok, refresh_msg = emby.refresh_library(base_url, api_key)
    if not ok:
        logger.warning(f'[订阅手动添加] 触发 Emby 刷新失败: {refresh_msg}')
    if created_sub:
        _trigger_async('process', force=False)

    if subscribe:
        if created_sub:
            tip = '已创建订阅并加入「待订阅」海报墙，正在后台搜索资源'
        else:
            tip = '该影片已存在订阅，占位条目已确保生成'
    else:
        tip = '已加入 Emby「待订阅」海报墙，在 Emby 中点击 ♥ 收藏即可创建订阅'
    logger.info(f'[订阅手动添加] tmdb_id={tid}「{item["title"]}」mode={"subscribe" if subscribe else "discover"}')
    return {
        'success': True,
        'message': tip,
        'tmdb_id': tid,
        'title': item['title'],
        'year': item['year'],
        'folder_name': folder_name,
        'subscription_id': sub_id,
        'created_subscription': created_sub,
        'emby_refresh': refresh_msg,
    }


# ==================== MoviePilot 探索分类海报墙 ====================

def _catalog_cache_read() -> Dict[str, Any]:
    try:
        with open(CATALOG_CACHE_FILE, 'r', encoding='utf-8') as f:
            data = json.load(f)
            return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _catalog_cache_write(data: Dict[str, Any]) -> None:
    try:
        os.makedirs(os.path.dirname(CATALOG_CACHE_FILE), exist_ok=True)
        tmp = CATALOG_CACHE_FILE + '.tmp'
        with open(tmp, 'w', encoding='utf-8') as f:
            json.dump(data, f, ensure_ascii=False)
        os.replace(tmp, CATALOG_CACHE_FILE)
    except Exception as e:
        logger.warning(f'[海报墙分类] 写入缓存失败: {e}')


def _catalog_fetch_raw(source: str, page: int = 1) -> List[Dict[str, Any]]:
    """带磁盘缓存地从 MoviePilot 获取某一分类某页原始推荐数据"""
    key = f'{source}:{int(page)}'
    now_ts = time.time()
    with _CATALOG_CACHE_LOCK:
        cache = _catalog_cache_read()
        entry = cache.get(key) if isinstance(cache.get(key), dict) else None
    if entry and now_ts - float(entry.get('ts') or 0) < _CATALOG_CACHE_TTL:
        return list(entry.get('items') or [])
    import moviepilot
    raw_items = moviepilot.fetch_recommendations(source, page=int(page), media_type='all')
    if raw_items:
        with _CATALOG_CACHE_LOCK:
            cache = _catalog_cache_read()
            cache[key] = {'ts': now_ts, 'items': raw_items}
            _catalog_cache_write(cache)
        return raw_items
    # 请求失败或空结果时优先回退到旧缓存，避免海报墙瞬间变空
    if entry and entry.get('items'):
        return list(entry.get('items') or [])
    return []


def _catalog_tmdb_map_read() -> Dict[str, Any]:
    try:
        with open(CATALOG_TMDB_MAP_FILE, 'r', encoding='utf-8') as f:
            data = json.load(f)
            return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _catalog_tmdb_map_write(data: Dict[str, Any]) -> None:
    try:
        os.makedirs(os.path.dirname(CATALOG_TMDB_MAP_FILE), exist_ok=True)
        tmp = CATALOG_TMDB_MAP_FILE + '.tmp'
        with open(tmp, 'w', encoding='utf-8') as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
        os.replace(tmp, CATALOG_TMDB_MAP_FILE)
    except Exception as e:
        logger.warning(f'[海报墙分类] 写入 TMDB 映射缓存失败: {e}')


def _catalog_tmdb_map_key(douban_id: str, title: str, year: str, media_type: str) -> str:
    if douban_id:
        return f'douban:{douban_id}'
    return f'fallback:{media_type}:{_norm_text(title)}:{year}'


def _catalog_tmdb_cache_lookup(raw: Dict[str, Any], tmdb_map: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    douban_id = str(raw.get('douban_id') or '').strip()
    if douban_id:
        entry = tmdb_map.get(f'douban:{douban_id}')
        if isinstance(entry, dict) and entry.get('tmdb_id'):
            return entry
        return None
    media_type = 'tv' if str(raw.get('type') or '').lower() in ('tv', 'series') else 'movie'
    title = str(raw.get('title') or '').strip()
    year = str(raw.get('year') or '').strip()
    entry = tmdb_map.get(f'fallback:{media_type}:{_norm_text(title)}:{year}')
    if isinstance(entry, dict) and entry.get('tmdb_id'):
        return entry
    return None


def _catalog_poster_proxy_url(url: str) -> str:
    u = str(url or '').strip()
    if not u:
        return ''
    if u.startswith('http://') or u.startswith('https://'):
        return '/subscriptions/catalog/poster?url=' + quote(u, safe='')
    return '/poster?f=' + quote(u.lstrip('/'), safe='/')


def _get_catalog_real_library_info(force: bool = False) -> Tuple[set, Dict[str, set]]:
    """获取 Emby 真实媒体库的 TMDB ID 集合与「规范化片名 -> 年份集合」映射（短时缓存）

    除 TMDB ID 精确匹配外，用于豆瓣等未映射 TMDB 的条目按片名+年份判断是否已入库。
    """
    now_ts = time.time()
    if not force:
        with _CATALOG_REAL_LIB_LOCK:
            if now_ts - float(_CATALOG_REAL_LIB_CACHE['ts'] or 0) < _CATALOG_REAL_LIB_TTL:
                return set(_CATALOG_REAL_LIB_CACHE['ids']), {
                    k: set(v) for k, v in (_CATALOG_REAL_LIB_CACHE.get('title_years') or {}).items()
                }
    try:
        cfg = emby.get_config()
        if not emby.is_configured(cfg):
            return set(), {}
        base_url = str(cfg.get('base_url') or '').strip()
        api_key = emby.get_api_key(cfg)
        discover_lib_id, err = emby.resolve_discover_library_id(cfg)
        if err or not discover_lib_id:
            return set(), {}
        tv_lib_id, _ = emby.resolve_discover_tv_library_id(
            cfg, base_url=base_url, api_key=api_key, create=False,
        )
        real_lib_ids, err = _resolve_real_library_ids(cfg, base_url, api_key, discover_lib_id, tv_lib_id)
        if err:
            logger.warning(f'[海报墙分类] 获取 Emby 真实媒体库列表失败: {err}')
            return set(), {}
        items: List[Dict[str, Any]] = []
        if real_lib_ids:
            items, err = emby.get_library_items(base_url, api_key, real_lib_ids)
            if err:
                logger.warning(f'[海报墙分类] 获取 Emby 真实媒体库条目失败: {err}')
                return set(), {}
        ids = set()
        title_years: Dict[Any, set] = {}
        for it in items:
            tid = str(it.get('tmdb_id') or '').strip()
            if tid.isdigit():
                ids.add(int(tid))
            nt = _norm_text(str(it.get('title') or ''))
            if nt:
                mt = 'tv' if it.get('media_type') == 'tv' else 'movie'
                try:
                    y = int(it.get('year') or 0)
                except (TypeError, ValueError):
                    y = 0
                title_years.setdefault((mt, nt), set()).add(y)
        with _CATALOG_REAL_LIB_LOCK:
            _CATALOG_REAL_LIB_CACHE['ts'] = now_ts
            _CATALOG_REAL_LIB_CACHE['ids'] = set(ids)
            _CATALOG_REAL_LIB_CACHE['title_years'] = {k: set(v) for k, v in title_years.items()}
        return ids, title_years
    except Exception as e:
        logger.warning(f'[海报墙分类] 读取 Emby 真实媒体库异常: {e}')
        return set(), {}


def _catalog_synthetic_tmdb_id(douban_id: str, title: str, year: str, media_type: str) -> int:
    """豆瓣条目暂无 TMDB 映射时生成稳定的负数占位 ID，用于占位库/订阅流转"""
    did = str(douban_id or '').strip()
    if did.isdigit():
        return -int(did)
    digest = hashlib.md5(f'{media_type}:{title}:{year}'.encode('utf-8')).hexdigest()
    return -(int(digest[:10], 16) % 900000000 + 100000000)


def _catalog_item_from_raw(raw: Dict[str, Any], tmdb_map: Dict[str, Any]) -> Dict[str, Any]:
    media_type = 'tv' if str(raw.get('type') or raw.get('media_type') or '').lower() in ('tv', 'series') else 'movie'
    tmdb_id = raw.get('tmdb_id')
    try:
        tmdb_id = int(tmdb_id) if tmdb_id else 0
    except (TypeError, ValueError):
        tmdb_id = 0
    if not tmdb_id:
        entry = _catalog_tmdb_cache_lookup(raw, tmdb_map)
        if entry:
            try:
                tmdb_id = int(entry.get('tmdb_id') or 0)
            except (TypeError, ValueError):
                tmdb_id = 0
    douban_id = str(raw.get('douban_id') or '').strip()
    title = str(raw.get('title') or '').strip()
    en_title = str(raw.get('en_title') or '').strip()
    year = str(raw.get('year') or '').strip()
    try:
        vote = round(float(raw.get('vote_average') or 0), 1)
    except (TypeError, ValueError):
        vote = 0.0
    resolved = tmdb_id > 0
    if not resolved:
        tmdb_id = _catalog_synthetic_tmdb_id(douban_id, title, year, media_type)
    poster_original = str(raw.get('poster_path') or '').strip()
    key = f'tmdb:{tmdb_id}' if resolved else (f'douban:{douban_id}' if douban_id else f'title:{media_type}:{title}:{year}')
    return {
        'key': key,
        'tmdb_id': tmdb_id,
        'douban_id': douban_id,
        'media_type': media_type,
        'title': title,
        'original_title': en_title,
        'year': year,
        'vote_average': vote,
        'poster_url': _catalog_poster_proxy_url(poster_original),
        'poster_original': poster_original,
        'detail_link': str(raw.get('detail_link') or ''),
        'resolved': resolved,
        'synthetic': not resolved,
        'in_library': False,
    }


def _catalog_normalize_items(raw_items: List[Dict[str, Any]], tmdb_map: Optional[Dict[str, Any]] = None,
                             real_ids: Optional[set] = None,
                             real_title_years: Optional[Dict[str, set]] = None) -> List[Dict[str, Any]]:
    if tmdb_map is None:
        with _CATALOG_TMDB_LOCK:
            tmdb_map = _catalog_tmdb_map_read()
    if real_ids is None or real_title_years is None:
        fetched_ids, fetched_titles = _get_catalog_real_library_info()
        if real_ids is None:
            real_ids = fetched_ids
        if real_title_years is None:
            real_title_years = fetched_titles
    out: List[Dict[str, Any]] = []
    seen = set()
    for raw in raw_items or []:
        try:
            item = _catalog_item_from_raw(raw, tmdb_map)
        except Exception:
            continue
        if not item.get('title'):
            continue
        in_library = bool(item.get('tmdb_id') and int(item['tmdb_id']) > 0 and int(item['tmdb_id']) in real_ids)
        if not in_library:
            nt = _norm_text(str(item.get('title') or ''))
            years = (real_title_years or {}).get((item.get('media_type'), nt))
            if years:
                yr = str(item.get('year') or '').strip()
                if yr.isdigit():
                    y = int(yr)
                    in_library = any(yy == 0 or abs(yy - y) <= 1 for yy in years)
                else:
                    in_library = True
        item['in_library'] = in_library
        dedupe_key = (item.get('media_type'), item.get('tmdb_id') or item.get('douban_id') or item.get('title'))
        if dedupe_key in seen:
            continue
        seen.add(dedupe_key)
        out.append(item)
    return out


def get_catalog_overview() -> Dict[str, Any]:
    """获取海报墙各分类第一页（9 个 MoviePilot 探索分类）"""
    raw_map: Dict[str, List[Dict[str, Any]]] = {}
    with concurrent.futures.ThreadPoolExecutor(max_workers=5) as pool:
        future_map = {
            pool.submit(_catalog_fetch_raw, c['source'], 1): c['key']
            for c in CATALOG_CATEGORIES
        }
        for fut in concurrent.futures.as_completed(future_map):
            key = future_map[fut]
            try:
                raw_map[key] = fut.result()
            except Exception as e:
                logger.warning(f'[海报墙分类] 获取分类 {key} 失败: {e}')
                raw_map[key] = []
    with _CATALOG_TMDB_LOCK:
        tmdb_map = _catalog_tmdb_map_read()
    real_ids, real_title_years = _get_catalog_real_library_info()
    categories: List[Dict[str, Any]] = []
    for c in CATALOG_CATEGORIES:
        raw_items = raw_map.get(c['key']) or []
        items = _catalog_normalize_items(raw_items, tmdb_map, real_ids, real_title_years)
        categories.append({
            'key': c['key'],
            'title': c['title'],
            'source': c['source'],
            'items': items,
            'has_more': len(raw_items) >= 10,
        })
    return {'success': True, 'categories': categories}


def get_catalog_category_page(category_key: str, page: int = 1) -> Dict[str, Any]:
    cat = _CATALOG_BY_KEY.get(str(category_key or ''))
    if not cat:
        return {'success': False, 'message': '未知的海报墙分类',
                'items': [], 'has_more': False, 'page': page}
    page = max(1, int(page or 1))
    raw_items = _catalog_fetch_raw(cat['source'], page=page)
    real_ids, real_title_years = _get_catalog_real_library_info()
    items = _catalog_normalize_items(raw_items, real_ids=real_ids, real_title_years=real_title_years)
    return {
        'success': True,
        'category': {'key': cat['key'], 'title': cat['title'], 'source': cat['source']},
        'page': page,
        'items': items,
        'has_more': len(raw_items) >= 10,
    }


def _catalog_search_tmdb(title: str, year: str, media_type: str, en_title: str = '') -> Optional[Dict[str, Any]]:
    """用 TMDB 搜索将豆瓣条目匹配到 TMDB ID（保守：要求片名匹配且年份相近）"""
    target_year = int(year) if str(year).isdigit() else 0
    t_norm = _norm_text(title)
    en_norm = _norm_text(en_title) if en_title else ''
    queries: List[str] = []
    for q in (title, en_title):
        q = str(q or '').strip()
        if q and q not in queries:
            queries.append(q)
    path = '/search/tv' if media_type == 'tv' else '/search/movie'
    date_field = 'first_air_date' if media_type == 'tv' else 'release_date'
    name_field = 'name' if media_type == 'tv' else 'title'
    orig_field = 'original_name' if media_type == 'tv' else 'original_title'
    year_param = 'first_air_date_year' if media_type == 'tv' else 'primary_release_year'
    best: Optional[Dict[str, Any]] = None
    best_score: Optional[Tuple[int, int, int]] = None
    tried = set()
    for q in queries:
        years_to_try = []
        if target_year:
            years_to_try.append(str(target_year))
        years_to_try.append('')
        for y in years_to_try:
            params: Dict[str, Any] = {'query': q, 'page': 1, 'include_adult': 'false'}
            if y:
                params[year_param] = int(y)
            sig = (q, y)
            if sig in tried:
                continue
            tried.add(sig)
            try:
                data = _tmdb_get(path, params)
            except Exception:
                continue
            for r in (data.get('results') or [])[:10]:
                cid = r.get('id')
                if not cid:
                    continue
                c_title = str(r.get(name_field) or '')
                c_orig = str(r.get(orig_field) or '')
                c_norm = _norm_text(c_title)
                o_norm = _norm_text(c_orig)
                title_score = 0
                if t_norm and (c_norm == t_norm or o_norm == t_norm):
                    title_score = 3
                elif t_norm and ((c_norm and (t_norm in c_norm or c_norm in t_norm)) or
                                 (o_norm and (t_norm in o_norm or o_norm in t_norm))):
                    title_score = 2
                if en_norm and (c_norm == en_norm or o_norm == en_norm):
                    title_score = max(title_score, 3)
                if title_score == 0:
                    continue
                release_date = str(r.get(date_field) or '')
                c_year = int(release_date[:4]) if release_date[:4].isdigit() else 0
                diff = abs(c_year - target_year) if (target_year and c_year) else 99
                if target_year and c_year and diff > 1:
                    continue
                score = (0 if diff == 0 else (1 if diff == 1 else 2), -title_score, diff)
                if best_score is None or score < best_score:
                    best_score = score
                    best = {
                        'tmdb_id': int(cid),
                        'media_type': media_type,
                        'title': c_title,
                        'original_title': c_orig,
                        'release_date': release_date,
                        'poster_path': str(r.get('poster_path') or ''),
                    }
            if best is not None and best_score and best_score[0] == 0 and best_score[1] == -3:
                return best
    return best


def resolve_catalog_item_tmdb(douban_id: str, title: str, year: str,
                              media_type: str = 'movie', en_title: str = '',
                              enable_network: bool = False) -> Optional[int]:
    """获取或解析分类条目的 TMDB ID（豆瓣条目按需映射）"""
    key = _catalog_tmdb_map_key(douban_id, title, year, media_type)
    now_ts = time.time()
    with _CATALOG_TMDB_LOCK:
        tmdb_map = _catalog_tmdb_map_read()
    entry = tmdb_map.get(key) if isinstance(tmdb_map.get(key), dict) else None
    if entry:
        ts = float(entry.get('ts') or 0)
        if entry.get('tmdb_id') and now_ts - ts < _CATALOG_TMDB_TTL:
            try:
                return int(entry['tmdb_id'])
            except (TypeError, ValueError):
                pass
        if entry.get('tmdb_id') is None and now_ts - ts < _CATALOG_TMDB_NEG_TTL:
            return None
    if not enable_network:
        return None
    if not title:
        return None
    found = _catalog_search_tmdb(title, year, media_type, en_title=en_title)
    new_entry: Dict[str, Any] = {'ts': now_ts, 'media_type': media_type}
    if found:
        new_entry.update(found)
    else:
        new_entry['tmdb_id'] = None
    with _CATALOG_TMDB_LOCK:
        tmdb_map = _catalog_tmdb_map_read()
        tmdb_map[key] = new_entry
        _catalog_tmdb_map_write(tmdb_map)
    if found:
        logger.info(f'[海报墙分类] 豆瓣映射 TMDB 成功: {title}({year}) -> tmdb_id={found["tmdb_id"]}')
        return int(found['tmdb_id'])
    logger.warning(f'[海报墙分类] 豆瓣映射 TMDB 失败: {title}({year}, {media_type})')
    return None


def _ensure_catalog_placeholder(item: Dict[str, Any], subscribe: bool = True,
                                source: str = 'wall', event_label: str = '海报墙') -> Dict[str, Any]:
    """将可订阅条目（含未映射 TMDB 的 synthetic 条目）写入占位库并按需创建订阅"""
    cfg = emby.get_config()
    base_url = (cfg.get('base_url') or '').strip()
    api_key = emby.get_api_key(cfg)
    if not base_url or not api_key:
        return {'success': False, 'message': '未配置 Emby 地址或 API Key'}
    try:
        tid = int(item.get('tmdb_id'))
    except (TypeError, ValueError):
        return {'success': False, 'message': '无效的条目 ID'}
    media_type = _item_media_type(item)
    item['media_type'] = media_type
    title = str(item.get('title') or item.get('original_title') or '').strip()
    if not title:
        return {'success': False, 'message': '缺少片名'}
    item['title'] = title

    discover_lib_id, err = emby.resolve_discover_library_id(cfg)
    if err or not discover_lib_id:
        return {'success': False, 'message': err or '未找到「待订阅」媒体库'}
    movie_dir, tv_dir, tv_lib_id, tv_err = _discover_dirs(cfg, tv_create=(media_type == 'tv'))
    if media_type == 'tv':
        if tv_err or not tv_lib_id:
            return {'success': False, 'message': tv_err or '未找到或创建「待订阅剧集」媒体库'}
        target_dir = tv_dir
        other_dir = movie_dir
    else:
        target_dir = movie_dir
        other_dir = tv_dir
    if not target_dir:
        return {'success': False, 'message': '未配置占位库目录'}
    os.makedirs(target_dir, exist_ok=True)
    os.makedirs(other_dir, exist_ok=True)

    folder_name, file_changed = _write_placeholder(target_dir, item, cfg)
    now = _now()
    now_str = _fmt(now)
    grace_days = int(cfg.get('release_grace_days') or 7)
    release_date = str(item.get('release_date') or '')
    created_sub = False
    sub_id = 0
    with _db() as conn:
        existing = conn.execute('SELECT * FROM discovery_items WHERE tmdb_id=?', (tid,)).fetchone()
        if existing and existing['folder_name'] and (
                existing['folder_name'] != folder_name or _item_media_type(dict(existing)) != media_type):
            old_mt = existing['media_type'] or 'movie'
            old_dir = other_dir if old_mt != media_type else target_dir
            if _remove_placeholder(old_dir, existing['folder_name'] or ''):
                file_changed = True
        active_sub = conn.execute(
            "SELECT * FROM subscriptions WHERE tmdb_id=? AND status != 'cancelled' ORDER BY id DESC LIMIT 1",
            (tid,),
        ).fetchone()
        if subscribe and active_sub is None:
            status, next_run = _initial_schedule(release_date, grace_days)
            cur = conn.execute(
                'INSERT INTO subscriptions(tmdb_id, title, original_title, year, release_date, status, '
                'source, emby_user_id, attempts, next_run_at, created_at, updated_at, media_type) '
                'VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?, ?, ?)',
                (tid, title, item.get('original_title') or '', item.get('year') or '', release_date,
                 status, source, '', next_run, now_str, now_str, media_type),
            )
            sub_id = int(cur.lastrowid)
            _add_event(conn, sub_id, tid, 'created',
                       f'{event_label}订阅「{title}」({item.get("year") or ""})')
            active_sub = {'status': status}
            created_sub = True
        disc_status = 'subscribed' if active_sub is not None else 'active'
        if existing is None:
            conn.execute(
                'INSERT INTO discovery_items(tmdb_id, title, original_title, year, release_date, '
                'folder_name, status, created_at, updated_at, media_type) '
                'VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
                (tid, title, item.get('original_title') or '', item.get('year') or '', release_date,
                 folder_name, disc_status, now_str, now_str, media_type),
            )
        else:
            conn.execute(
                'UPDATE discovery_items SET title=?, original_title=?, year=?, release_date=?, '
                'folder_name=?, status=?, media_type=?, updated_at=? WHERE tmdb_id=?',
                (title, item.get('original_title') or '', item.get('year') or '', release_date,
                 folder_name, disc_status, media_type, now_str, tid),
            )

    refresh_msg = ''
    if file_changed:
        ok, refresh_msg = emby.refresh_library(base_url, api_key)
        if not ok:
            logger.warning(f'[海报墙分类] 触发 Emby 刷新失败: {refresh_msg}')
    if created_sub:
        _trigger_async('process', force=False)
    if created_sub:
        tip = f'已创建{"电视剧" if media_type == "tv" else "电影"}订阅并加入占位库，正在后台搜索资源'
    elif subscribe:
        tip = f'该{"电视剧" if media_type == "tv" else "电影"}已在订阅中，占位条目已确保生成'
    else:
        tip = f'已加入 Emby 占位库（{"待订阅剧集" if media_type == "tv" else "待订阅"}）'
    logger.info(f'[海报墙分类] 订阅/加入占位 tmdb_id={tid} type={media_type}「{title}」created={created_sub}')
    return {
        'success': True,
        'message': tip,
        'tmdb_id': tid,
        'title': title,
        'year': item.get('year') or '',
        'media_type': media_type,
        'folder_name': folder_name,
        'subscription_id': sub_id,
        'created_subscription': created_sub,
        'emby_refresh': refresh_msg,
    }


def _subscribe_catalog_tv(tmdb_id: int) -> Dict[str, Any]:
    """从海报墙订阅电视剧：生成电视剧占位条目并创建订阅"""
    try:
        tid = int(tmdb_id)
    except (TypeError, ValueError):
        return {'success': False, 'message': '无效的 TMDB ID'}
    if tid <= 0:
        return {'success': False, 'message': '无效的 TMDB ID'}
    try:
        detail = _tmdb_get(f'/tv/{tid}', {'append_to_response': 'external_ids'})
    except Exception as e:
        return {'success': False, 'message': f'获取 TMDB 电视剧详情失败: {e}'}
    title = str(detail.get('name') or detail.get('original_name') or '').strip()
    if not title:
        return {'success': False, 'message': 'TMDB 未返回电视剧标题'}
    release_date = str(detail.get('first_air_date') or '')
    runtimes = detail.get('episode_run_time') or []
    item = {
        'tmdb_id': tid,
        'media_type': 'tv',
        'synthetic': False,
        'douban_id': '',
        'title': title,
        'original_title': str(detail.get('original_name') or '').strip(),
        'year': release_date[:4],
        'release_date': release_date,
        'overview': str(detail.get('overview') or ''),
        'poster_path': str(detail.get('poster_path') or ''),
        'backdrop_path': str(detail.get('backdrop_path') or ''),
        'vote_average': detail.get('vote_average') or 0,
        'runtime': runtimes[0] if runtimes else 0,
        'genres': [g.get('name') for g in (detail.get('genres') or []) if g.get('name')],
        'imdb_id': str(((detail.get('external_ids') or {}).get('imdb_id')) or ''),
        'tagline': str(detail.get('tagline') or ''),
    }
    return _ensure_catalog_placeholder(item, subscribe=True, source='manual', event_label='海报墙')


def subscribe_catalog_item(tmdb_id=None, douban_id: str = '', title: str = '',
                           year: str = '', media_type: str = 'movie',
                           en_title: str = '', poster_url: str = '',
                           poster_original: str = '') -> Dict[str, Any]:
    """从海报墙分类条目订阅：TMDB 条目直接订阅，未映射豆瓣条目以合成占位条目订阅"""
    media_type = 'tv' if str(media_type or '').lower() == 'tv' else 'movie'
    try:
        raw_tid = int(tmdb_id) if tmdb_id else 0
    except (TypeError, ValueError):
        raw_tid = 0
    tid = raw_tid if raw_tid > 0 else 0
    if not tid:
        tid = resolve_catalog_item_tmdb(
            str(douban_id or '').strip(), str(title or '').strip(), str(year or '').strip(),
            media_type=media_type, en_title=str(en_title or '').strip(), enable_network=True,
        ) or 0
    if tid > 0:
        if media_type == 'tv':
            res = _subscribe_catalog_tv(tid)
        else:
            res = add_manual_movie(tid, subscribe=True)
        if isinstance(res, dict):
            res.setdefault('tmdb_id', tid)
            res.setdefault('media_type', media_type)
        return res
    # 未映射 TMDB：使用稳定的负数占位 ID 进入占位库并支持订阅
    clean_title = str(title or en_title or '').strip()
    if not clean_title:
        return {'success': False, 'message': '缺少片名，无法创建占位条目'}
    synth_tid = raw_tid if raw_tid < 0 else _catalog_synthetic_tmdb_id(
        str(douban_id or '').strip(), clean_title, str(year or '').strip(), media_type,
    )
    poster = str(poster_original or '').strip()
    if not poster:
        pu = str(poster_url or '').strip()
        if pu.startswith('http://') or pu.startswith('https://'):
            poster = pu
    item = {
        'tmdb_id': synth_tid,
        'media_type': media_type,
        'synthetic': True,
        'douban_id': str(douban_id or '').strip(),
        'title': clean_title,
        'original_title': str(en_title or '').strip(),
        'year': str(year or '').strip()[:4],
        'release_date': '',
        'overview': '',
        'poster_path': poster,
        'backdrop_path': '',
        'vote_average': 0,
        'runtime': 0,
        'genres': [],
        'imdb_id': '',
        'tagline': '',
    }
    return _ensure_catalog_placeholder(item, subscribe=True, source='wall', event_label='海报墙')


# ==================== 手动操作与查询 ====================

def cancel_subscription(sub_id: int) -> Dict[str, Any]:
    now_str = _now_str()
    tid = 0
    title = ''
    year = ''
    media_type = 'movie'
    with _db() as conn:
        row = conn.execute('SELECT * FROM subscriptions WHERE id=?', (sub_id,)).fetchone()
        if not row:
            return {'success': False, 'message': '订阅不存在'}
        tid = int(row['tmdb_id'])
        title = str(row['title'] or '')
        year = str(row['year'] or '')
        media_type = _item_media_type({'media_type': row['media_type']})
        if row['status'] == 'cancelled':
            return {'success': True, 'message': '已删除订阅，恢复为未订阅状态'}
        if row['status'] not in ('pending', 'waiting_release', 'transferred'):
            return {'success': False, 'message': '已完成入库的订阅不可删除'}
        conn.execute("UPDATE subscriptions SET status='cancelled', updated_at=? WHERE id=?",
                     (now_str, sub_id))
        _add_event(conn, sub_id, tid, 'cancelled',
                   f'手动删除订阅「{title}」，恢复为未订阅状态')
        conn.execute("UPDATE discovery_items SET status='active', updated_at=? WHERE tmdb_id=?",
                     (now_str, tid))
    # 同时取消 Emby 占位库收藏，避免收藏轮询把已删除的订阅重新创建
    try:
        cfg = emby.get_config()
        base_url = (cfg.get('base_url') or '').strip()
        api_key = emby.get_api_key(cfg)
        if base_url and api_key:
            lib_ids = []
            lib_id, err = emby.resolve_discover_library_id(cfg)
            if not err and lib_id:
                lib_ids.append(lib_id)
            tv_lib_id, _ = emby.resolve_discover_tv_library_id(
                cfg, base_url=base_url, api_key=api_key, create=False,
            )
            if tv_lib_id and tv_lib_id not in lib_ids:
                lib_ids.append(tv_lib_id)
            removed_total = 0
            for lid in lib_ids:
                removed_total += emby.remove_favorite_by_tmdb(
                    tid, lid, base_url, api_key, title=title, year=year,
                )
            if removed_total:
                logger.info(f'[订阅删除] 已取消 Emby 占位库收藏: {title} (tmdb={tid}, type={media_type})')
    except Exception as e:
        logger.warning(f'[订阅删除] 取消 Emby 收藏失败（可能被收藏轮询重新订阅）: {e}')
    return {'success': True, 'message': '已删除订阅，恢复为未订阅状态'}


def subscribe_discovery_item(tmdb_id: int) -> Dict[str, Any]:
    """海报墙点击 ♥ 直接订阅占位发现库中的影片（支持 synthetic 负数占位 ID）"""
    try:
        tid = int(tmdb_id)
    except (TypeError, ValueError):
        return {'success': False, 'message': '无效的条目 ID'}
    cfg = emby.get_config()
    grace_days = int(cfg.get('release_grace_days') or 7)
    now_str = _now_str()
    status = 'pending'
    created = False
    with _db() as conn:
        disc = conn.execute('SELECT * FROM discovery_items WHERE tmdb_id=?', (tid,)).fetchone()
        if not disc:
            return {'success': False, 'message': '该条目不在待订阅海报墙中'}
        active = conn.execute(
            "SELECT * FROM subscriptions WHERE tmdb_id=? AND status != 'cancelled' ORDER BY id DESC LIMIT 1",
            (tid,),
        ).fetchone()
        if active is not None:
            conn.execute("UPDATE discovery_items SET status='subscribed', updated_at=? WHERE tmdb_id=?",
                         (now_str, tid))
            return {
                'success': True,
                'message': '该条目已在订阅中',
                'subscription_id': int(active['id']),
                'status': active['status'],
            }
        release_date = str(disc['release_date'] or '')
        media_type = _item_media_type(dict(disc))
        status, next_run = _initial_schedule(release_date, grace_days)
        cur = conn.execute(
            'INSERT INTO subscriptions(tmdb_id, title, original_title, year, release_date, status, '
            'source, emby_user_id, attempts, next_run_at, created_at, updated_at, media_type) '
            'VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?, ?, ?)',
            (tid, disc['title'] or '', disc['original_title'] or '', disc['year'] or '', release_date,
             status, 'wall', '', next_run, now_str, now_str, media_type),
        )
        sub_id = int(cur.lastrowid)
        conn.execute("UPDATE discovery_items SET status='subscribed', updated_at=? WHERE tmdb_id=?",
                     (now_str, tid))
        _add_event(conn, sub_id, tid, 'created',
                   f'海报墙订阅「{disc["title"]}」({disc["year"] or ""})')
        created = True
    if created:
        _trigger_async('process', force=False)
    if status == 'pending':
        msg = '已订阅，正在后台自动搜索资源'
    else:
        msg = '已订阅，待上映后会自动搜索资源'
    return {'success': True, 'message': msg, 'subscription_id': sub_id, 'status': status}


def _completed_poster_path(tid: int, media_type: Optional[str] = None) -> str:
    mts = ['tv', 'movie'] if not media_type else [media_type]
    for mt in mts:
        path = os.path.join(COMPLETED_POSTER_DIR, f'{mt}_{int(tid)}.jpg')
        if os.path.isfile(path) and os.path.getsize(path) > 500:
            return path
    return ''


def _save_completed_poster(base_dir: str, folder_name: str, tid: int, media_type: str) -> str:
    """完成入库移除占位目录前，把海报复制到持久化缓存，供已完成订阅卡片继续展示"""
    folder = os.path.basename(str(folder_name or '').strip())
    if not base_dir or not folder:
        return ''
    for name in ('poster.jpg', 'poster.jpeg', 'poster.png', 'folder.jpg', 'folder.png'):
        src = os.path.join(base_dir, folder, name)
        if os.path.isfile(src) and os.path.getsize(src) > 500:
            try:
                os.makedirs(COMPLETED_POSTER_DIR, exist_ok=True)
                dest = os.path.join(COMPLETED_POSTER_DIR, f'{media_type}_{int(tid)}.jpg')
                if not os.path.exists(dest):
                    shutil.copy2(src, dest)
                return dest
            except Exception as e:
                logger.warning(f'[订阅处理] 保存完成条目海报失败 tid={tid}: {e}')
                return ''
    return ''


def ensure_subscription_poster(tmdb_id: int) -> str:
    """已完成订阅占位条目已移除时，按 TMDB 详情补建持久化海报缓存"""
    try:
        tid = int(tmdb_id)
    except (TypeError, ValueError):
        return ''
    exist = _completed_poster_path(tid)
    if exist:
        return exist
    if tid <= 0:
        return ''
    media_type = 'movie'
    try:
        with _db() as conn:
            row = conn.execute(
                "SELECT media_type FROM subscriptions WHERE tmdb_id=? ORDER BY id DESC LIMIT 1",
                (tid,),
            ).fetchone()
            if row and row['media_type']:
                media_type = 'tv' if row['media_type'] == 'tv' else 'movie'
            else:
                drow = conn.execute(
                    'SELECT media_type FROM discovery_items WHERE tmdb_id=?', (tid,)
                ).fetchone()
                if drow and drow['media_type']:
                    media_type = 'tv' if drow['media_type'] == 'tv' else 'movie'
    except Exception:
        pass
    with _DETAIL_CACHE_LOCK:
        cache = _load_detail_cache()
    detail = _fetch_detail(tid, cache, media_type)
    poster_path = str((detail or {}).get('poster_path') or '').strip()
    if not poster_path:
        return ''
    with _DETAIL_CACHE_LOCK:
        _save_detail_cache(cache)
    url = poster_path if poster_path.startswith('http') else f'{TMDB_IMAGE_BASE}/w500{poster_path}'
    os.makedirs(COMPLETED_POSTER_DIR, exist_ok=True)
    dest = os.path.join(COMPLETED_POSTER_DIR, f'{media_type}_{tid}.jpg')
    if _download_image(url, dest):
        return dest
    return ''


def get_discovery_poster_path(tmdb_id: int) -> str:
    """获取占位发现条目本地海报文件路径，不存在返回空字符串（含已完成条目缓存回退）"""
    try:
        tid = int(tmdb_id)
    except (TypeError, ValueError):
        return ''
    with _db() as conn:
        row = conn.execute('SELECT folder_name, media_type FROM discovery_items WHERE tmdb_id=?',
                           (tid,)).fetchone()
    if row:
        cfg = emby.get_config()
        if (row['media_type'] or 'movie') == 'tv':
            library_dir = str(cfg.get('discover_tv_library_dir')
                              or os.path.join(DATA_DIR, 'discover_tv_library')).strip()
        else:
            library_dir = str(cfg.get('library_dir') or '').strip()
        folder = os.path.basename(str(row['folder_name'] or '').strip())
        if library_dir and folder:
            for name in ('poster.jpg', 'poster.jpeg', 'poster.png', 'folder.jpg', 'folder.png'):
                path = os.path.join(library_dir, folder, name)
                if os.path.isfile(path):
                    return path
    return _completed_poster_path(tid)


def retry_subscription(sub_id: int) -> Dict[str, Any]:
    now_str = _now_str()
    with _db() as conn:
        row = conn.execute('SELECT * FROM subscriptions WHERE id=?', (sub_id,)).fetchone()
        if not row:
            return {'success': False, 'message': '订阅不存在'}
        if row['status'] not in ('pending', 'waiting_release'):
            return {'success': False, 'message': '仅未转存的订阅可以重试'}
        conn.execute("UPDATE subscriptions SET status='pending', next_run_at=?, updated_at=? WHERE id=?",
                     (now_str, now_str, sub_id))
        _add_event(conn, sub_id, int(row['tmdb_id']), 'retry',
                   f'手动重试订阅「{row["title"]}」')
    trigger_async('process', force=True)
    return {'success': True, 'message': '已触发立即重试'}


def get_overview(limit: int = 200) -> Dict[str, Any]:
    with _db() as conn:
        subs = [dict(r) for r in conn.execute(
            'SELECT * FROM subscriptions ORDER BY id DESC LIMIT ?', (limit,))]
        disc = [dict(r) for r in conn.execute(
            'SELECT * FROM discovery_items ORDER BY updated_at DESC LIMIT ?', (limit,))]
        events = [dict(r) for r in conn.execute(
            'SELECT * FROM subscription_events ORDER BY id DESC LIMIT 80')]
        counts = {r['status']: r['c'] for r in conn.execute(
            'SELECT status, COUNT(*) AS c FROM subscriptions GROUP BY status')}
        disc_counts = {r['status']: r['c'] for r in conn.execute(
            'SELECT status, COUNT(*) AS c FROM discovery_items GROUP BY status')}
    for s in subs:
        s['poster_url'] = f"/subscriptions/discovery/poster/{s.get('tmdb_id')}"
    return {
        'subscriptions': subs,
        'discovery_items': disc,
        'events': events,
        'stats': {
            'subscriptions': counts,
            'discovery': disc_counts,
            'total_subs': sum(counts.values()),
            'total_discovery': sum(disc_counts.values()),
        },
        'runtime': get_runtime_status(),
    }


def trigger_async(job: str, force: bool = False) -> bool:
    return _trigger_async(job, force=force)
