"""Emby 订阅域：占位发现库配置、同步、收藏订阅处理、订阅管理页。"""
import hashlib
import os
import re
import threading
import time
from typing import List, Optional, Tuple, Union
from urllib.parse import urlparse

from apscheduler.triggers.interval import IntervalTrigger
from flask import Blueprint, Response, abort, jsonify, redirect, render_template, request, send_file, session

import emby
import guest_access
import litepan
import moviepilot
import qbittorrent
import subscription
from core import *

bp = Blueprint('subscription', __name__)

_SUB_LISTS_ALLOWED = ('trending', 'popular', 'upcoming', 'now_playing', 'top_rated')
_SUB_SOURCES_ALLOWED = ('local', 'bt0', 'remote', 'mp')
_SUB_RES_ALLOWED = ('2160p', '1080p', '720p', '480p')


def _sub_form_bool(name: str, default: bool = False) -> bool:
    v = request.form.get(name)
    if v is None:
        return default
    return str(v).strip().lower() in ('1', 'true', 'on', 'yes')


def _sub_csv_list(name: str, allowed: Optional[Tuple[str, ...]] = None) -> List[str]:
    raw = request.form.get(name, '')
    vals = [x.strip() for x in str(raw).split(',') if x.strip()]
    if allowed is not None:
        vals = [x for x in vals if x in allowed]
    return vals


def _sub_clamp_int(name: str, default: int, lo: int, hi: int) -> int:
    try:
        v = int(str(request.form.get(name, '')).strip() or default)
    except (TypeError, ValueError):
        v = default
    return max(lo, min(hi, v))


def _sub_clamp_float(name: str, default: float, lo: float, hi: float) -> float:
    try:
        v = float(str(request.form.get(name, '')).strip() or default)
    except (TypeError, ValueError):
        v = default
    if v != v or v in (float('inf'), float('-inf')):
        v = default
    return max(lo, min(hi, v))


def _sub_rule_keywords(name: str, max_items: int = 30, max_len: int = 50) -> List[str]:
    raw = request.form.get(name, '') or ''
    parts = [x.strip() for x in re.split(r'[,，\n]+', str(raw)) if x.strip()]
    out: List[str] = []
    for p in parts:
        p = p[:max_len]
        if p not in out:
            out.append(p)
        if len(out) >= max_items:
            break
    return out


def _is_guest() -> bool:
    return (not session.get('logged_in')) and session.get('guest_access') == 'share_subscriptions'


_guest_rate_lock = threading.Lock()
_guest_rate_events: dict = {}


def _guest_rate_allowed(action: str, limit: int, window: int = 60) -> bool:
    """访客操作简单限流（每 IP 每窗口最多 limit 次）"""
    xff = request.headers.get('X-Forwarded-For', '')
    ip = xff.split(',')[0].strip() if xff else (request.remote_addr or 'unknown')
    key = f'{action}:{ip}'
    now = time.time()
    with _guest_rate_lock:
        arr = [t for t in _guest_rate_events.get(key, []) if now - t < window]
        if len(arr) >= limit:
            _guest_rate_events[key] = arr
            return False
        arr.append(now)
        _guest_rate_events[key] = arr
        return True


@bp.route('/subscriptions')
def subscriptions_page():
    return render_template('subscriptions.html', version=VERSION,
                           layout_template='base.html', guest_mode=False)


@bp.route('/share/subscriptions')
def share_subscriptions_page():
    """好友分享订阅页：仅访客会话可访问"""
    if session.get('logged_in'):
        return redirect('/subscriptions')
    if not _is_guest():
        return redirect('/share/login?next=/share/subscriptions')
    return render_template('subscriptions.html', version=VERSION,
                           layout_template='share_base.html', guest_mode=True)


@bp.route('/subscriptions/settings')
def subscriptions_settings_page():
    return render_template('subscription_settings.html', version=VERSION)


@bp.route('/subscriptions/discovery/poster/<tmdb_id>')
def subscription_discovery_poster(tmdb_id):
    """返回占位发现条目的本地海报图片（兼容 synthetic 负数 ID）"""
    try:
        tid = int(tmdb_id)
    except (TypeError, ValueError):
        abort(404)
    path = subscription.get_discovery_poster_path(tid)
    if not path:
        path = subscription.ensure_subscription_poster(tid)
    if not path:
        abort(404)
    ext = os.path.splitext(path)[1].lower()
    mimetype = 'image/png' if ext == '.png' else 'image/jpeg'
    return send_file(path, mimetype=mimetype, max_age=86400)


@bp.route('/subscriptions/catalog', methods=['GET'])
def subscription_catalog_overview():
    """海报墙 MP 风格分类横向行数据（9 个 MoviePilot 探索分类）"""
    try:
        data = subscription.get_catalog_overview()
        return jsonify(data)
    except Exception as e:
        logger.error(f'[海报墙分类] 获取概览失败: {e}')
        return jsonify({'success': False, 'message': f'获取分类失败: {e}', 'categories': []}), 500


@bp.route('/subscriptions/catalog/list', methods=['GET'])
def subscription_catalog_list():
    """分类详情分页接口：?category=mp_douban_top250&page=1"""
    category = (request.args.get('category') or '').strip()
    try:
        page = max(1, min(50, int(request.args.get('page') or 1)))
    except (TypeError, ValueError):
        page = 1
    try:
        data = subscription.get_catalog_category_page(category, page)
        if not data.get('success'):
            return jsonify(data), 400
        return jsonify(data)
    except Exception as e:
        logger.error(f'[海报墙分类] 获取分类 {category} 第{page}页失败: {e}')
        return jsonify({'success': False, 'message': f'获取分类失败: {e}', 'items': [], 'has_more': False}), 500


@bp.route('/subscriptions/catalog/subscribe', methods=['POST'])
def subscription_catalog_subscribe():
    """从海报墙分类卡片直接订阅；豆瓣条目先映射 TMDB，电视剧直接创建订阅"""
    if _is_guest() and not _guest_rate_allowed('guest_subscribe', 15, 60):
        return jsonify({'success': False, 'message': '操作过于频繁，请稍后再试'}), 429
    if not emby.is_configured():
        return jsonify({'success': False, 'message': '请先完成 Emby 配置'}), 400
    tmdb_id = (request.form.get('tmdb_id') or '').strip()
    douban_id = (request.form.get('douban_id') or '').strip()
    title = (request.form.get('title') or '').strip()
    year = (request.form.get('year') or '').strip()
    media_type = (request.form.get('media_type') or 'movie').strip().lower()
    en_title = (request.form.get('en_title') or '').strip()
    poster_url = (request.form.get('poster_url') or '').strip()
    poster_original = (request.form.get('poster_original') or '').strip()
    res = subscription.subscribe_catalog_item(
        tmdb_id=tmdb_id or None, douban_id=douban_id, title=title, year=year,
        media_type=media_type, en_title=en_title,
        poster_url=poster_url, poster_original=poster_original,
    )
    if not res.get('success'):
        status = 400 if 'TMDB' in str(res.get('message') or '') else 200
        return jsonify(res), status
    return jsonify(res)


_ALLOWED_POSTER_HOSTS = ('image.tmdb.org',)
_ALLOWED_POSTER_SUFFIXES = ('.doubanio.com', '.douban.com')


def _catalog_poster_allowed(url: str) -> bool:
    try:
        u = urlparse(url)
        if u.scheme not in ('http', 'https'):
            return False
        host = (u.hostname or '').lower()
        return host in _ALLOWED_POSTER_HOSTS or host.endswith(_ALLOWED_POSTER_SUFFIXES)
    except Exception:
        return False


@bp.route('/subscriptions/catalog/poster', methods=['GET'])
def subscription_catalog_poster():
    """海报墙分类海报代理缓存（TMDB / 豆瓣图片）"""
    url = (request.args.get('url') or '').strip()
    if not url or not _catalog_poster_allowed(url):
        abort(404)
    cache_dir = os.path.join(subscription.DATA_DIR, 'catalog_posters')
    os.makedirs(cache_dir, exist_ok=True)
    digest = hashlib.md5(url.encode('utf-8')).hexdigest()
    cache_path = os.path.join(cache_dir, digest + '.img')
    if not os.path.exists(cache_path):
        import requests as _requests
        headers = {
            'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0 Safari/537.36',
            'Referer': 'https://movie.douban.com/' if '.douban' in url else 'https://www.themoviedb.org/',
        }
        content = b''
        mimetype = ''
        for trust_env in (True, False):
            try:
                s = _requests.Session()
                s.trust_env = trust_env
                r = s.get(url, headers=headers, timeout=15)
                s.close()
                if r.status_code == 200 and r.content:
                    content = r.content
                    mimetype = (r.headers.get('content-type') or '').split(';')[0].strip().lower()
                    break
            except Exception:
                continue
        if not content:
            abort(404)
        if not mimetype.startswith('image/'):
            if content[:4] == b'RIFF' and content[8:12] == b'WEBP':
                mimetype = 'image/webp'
            elif content[:8] == b'\x89PNG\r\n\x1a\n':
                mimetype = 'image/png'
            else:
                mimetype = 'image/jpeg'
        tmp = cache_path + '.tmp'
        with open(tmp, 'wb') as f:
            f.write(content)
        os.replace(tmp, cache_path)
    else:
        with open(cache_path, 'rb') as f:
            head = f.read(12)
        if head[:4] == b'RIFF' and head[8:12] == b'WEBP':
            mimetype = 'image/webp'
        elif head[:8] == b'\x89PNG\r\n\x1a\n':
            mimetype = 'image/png'
        else:
            mimetype = 'image/jpeg'
    return send_file(cache_path, mimetype=mimetype or 'image/jpeg', max_age=86400 * 30)


@bp.route('/subscriptions/wall/subscribe', methods=['POST'])
def subscription_wall_subscribe():
    """海报墙点击 ♥ 直接创建订阅"""
    if _is_guest() and not _guest_rate_allowed('guest_subscribe', 15, 60):
        return jsonify({'success': False, 'message': '操作过于频繁，请稍后再试'}), 429
    if not emby.is_configured():
        return jsonify({'success': False, 'message': '请先在设置页完成 Emby 配置'}), 400
    try:
        tmdb_id = int((request.form.get('tmdb_id') or '').strip())
    except (TypeError, ValueError):
        return jsonify({'success': False, 'message': '无效的 TMDB ID'}), 400
    result = subscription.subscribe_discovery_item(tmdb_id)
    status = 200 if result.get('success') else 400
    return jsonify(result), status


@bp.route('/subscriptions/config', methods=['GET'])
def subscription_get_config():
    cfg = emby.get_config()
    api_key = emby.get_api_key(cfg)
    tmdb_configured = False
    try:
        from media.tmdb import get_tmdb_api_key
        tmdb_configured = bool(get_tmdb_api_key())
    except Exception:
        pass
    mp_cfg = moviepilot.get_config()
    mp_token = moviepilot.get_api_token(mp_cfg)
    qb_cfg = qbittorrent.get_config()
    qb_key = qbittorrent.get_api_key(qb_cfg)
    return jsonify({
        'success': True,
        'base_url': cfg.get('base_url', ''),
        'api_key_masked': ('****' + api_key[-4:]) if api_key else '',
        'has_api_key': bool(api_key),
        'configured': emby.is_configured(cfg),
        'tmdb_configured': tmdb_configured,
        'mp_base_url': mp_cfg.get('base_url', ''),
        'mp_api_token_masked': ('****' + mp_token[-4:]) if mp_token else '',
        'mp_has_api_token': bool(mp_token),
        'mp_enabled': bool(mp_cfg.get('enabled')),
        'mp_proxy_url': mp_cfg.get('proxy_url', ''),
        'mp_timeout': mp_cfg.get('timeout', 120),
        'qb_url': qb_cfg.get('url', ''),
        'qb_api_key_masked': ('****' + qb_key[-4:]) if qb_key else '',
        'qb_has_api_key': bool(qb_key),
        'qb_save_path': qb_cfg.get('save_path', '/HDD4/Download'),
        'qb_tags': qb_cfg.get('tags', '订阅'),
        'discover_library_name': cfg.get('discover_library_name', '待订阅'),
        'discover_library_id': cfg.get('discover_library_id', ''),
        'real_library_ids': cfg.get('real_library_ids', []),
        'user_ids': cfg.get('user_ids', []),
        'library_dir': cfg.get('library_dir', ''),
        'placeholder_video_url': cfg.get('placeholder_video_url', ''),
        'placeholder_video_hint': request.host_url.rstrip('/') + '/static/placeholder/coming_soon.mp4',
        'max_items': cfg.get('max_items', 120),
        'lists': cfg.get('lists', []),
        'search_sources': ['local'],
        'prefer_resolutions': cfg.get('prefer_resolutions', []),
        'match_keywords': cfg.get('match_keywords', []),
        'match_include_keywords': cfg.get('match_include_keywords', []),
        'match_exclude_keywords': cfg.get('match_exclude_keywords', []),
        'match_min_size_gb': cfg.get('match_min_size_gb', 0),
        'match_max_size_gb': cfg.get('match_max_size_gb', 0),
        'match_min_seeders': cfg.get('match_min_seeders', 0),
        'auto_transfer': bool(cfg.get('auto_transfer', True)),
        'notify_no_resource': bool(cfg.get('notify_no_resource', True)),
        'save_dir_name': cfg.get('save_dir_name', '订阅待整理'),
        'save_dir_cid': cfg.get('save_dir_cid', ''),
        'save_dir_path': cfg.get('save_dir_path', ''),
        'auto_discovery': bool(cfg.get('auto_discovery', True)),
        'auto_favorites': bool(cfg.get('auto_favorites', True)),
        'auto_process': bool(cfg.get('auto_process', True)),
        'discovery_interval_hours': cfg.get('discovery_interval_hours', 6),
        'favorite_poll_minutes': cfg.get('favorite_poll_minutes', 2),
        'process_interval_minutes': cfg.get('process_interval_minutes', 5),
        'release_grace_days': cfg.get('release_grace_days', 7),
    })


@bp.route('/subscriptions/config', methods=['POST'])
def subscription_set_config():
    base_url = (request.form.get('base_url') or '').strip().rstrip('/')
    api_key_input = (request.form.get('api_key') or '').strip()
    if not base_url:
        return jsonify({'success': False, 'message': 'Emby 地址不能为空'})

    key_unchanged = (not api_key_input) or api_key_input == '****' or api_key_input.startswith('****')
    if key_unchanged:
        test_key = emby.get_api_key(emby.load_config())
        if not test_key:
            return jsonify({'success': False, 'message': '请填写 Emby API Key'})
    else:
        test_key = api_key_input

    ok, test_msg = emby.test_connection(base_url, test_key)
    if not ok:
        return jsonify({'success': False, 'message': f'连接测试失败: {test_msg}'})

    discover_library_name = (request.form.get('discover_library_name') or '待订阅').strip() or '待订阅'
    discover_library_id = (request.form.get('discover_library_id') or '').strip()
    library_dir = (request.form.get('library_dir') or '').strip() or emby.DEFAULT_CONFIG['library_dir']
    placeholder_video_url = (request.form.get('placeholder_video_url') or '').strip()
    max_items = _sub_clamp_int('max_items', 120, 10, 500)
    lists = _sub_csv_list('lists', _SUB_LISTS_ALLOWED)
    # 订阅统一只匹配本地库；PT 站点搜索已独立为搜索页的单独功能
    sources = ['local']
    prefer_res = _sub_csv_list('prefer_resolutions', _SUB_RES_ALLOWED)
    if not lists:
        return jsonify({'success': False, 'message': '至少保留一个发现列表'})
    if not prefer_res:
        prefer_res = list(emby.DEFAULT_CONFIG['prefer_resolutions'])
    real_library_ids = _sub_csv_list('real_library_ids')
    user_ids = _sub_csv_list('user_ids')
    match_keywords = _sub_rule_keywords('match_keywords')
    match_include = _sub_rule_keywords('match_include_keywords')
    match_exclude = _sub_rule_keywords('match_exclude_keywords')
    match_min_size = round(_sub_clamp_float('match_min_size_gb', 0.0, 0.0, 1000.0), 2)
    match_max_size = round(_sub_clamp_float('match_max_size_gb', 0.0, 0.0, 1000.0), 2)
    if match_max_size > 0 and match_min_size > match_max_size:
        return jsonify({'success': False, 'message': '自定义匹配规则：最大体积不能小于最小体积'})
    match_min_seeders = _sub_clamp_int('match_min_seeders', 0, 0, 100000)
    auto_transfer = _sub_form_bool('auto_transfer', True)
    notify_no_resource = _sub_form_bool('notify_no_resource', True)
    save_dir_name = (request.form.get('save_dir_name') or '订阅待整理').strip() or '订阅待整理'
    save_dir_cid = (request.form.get('save_dir_cid') or '').strip()
    save_dir_path = (request.form.get('save_dir_path') or '').strip()
    auto_discovery = _sub_form_bool('auto_discovery', True)
    auto_favorites = _sub_form_bool('auto_favorites', True)
    auto_process = _sub_form_bool('auto_process', True)
    discovery_hours = _sub_clamp_int('discovery_interval_hours', 6, 1, 168)
    poll_minutes = _sub_clamp_int('favorite_poll_minutes', 2, 1, 60)
    process_minutes = _sub_clamp_int('process_interval_minutes', 5, 1, 1440)
    grace_days = _sub_clamp_int('release_grace_days', 7, 0, 60)

    # MoviePilot PT 搜索配置
    mp_base_url = (request.form.get('mp_base_url') or '').strip().rstrip('/')
    mp_token_input = (request.form.get('mp_api_token') or '').strip()
    mp_token_unchanged = (not mp_token_input) or mp_token_input.startswith('****')
    mp_enabled = _sub_form_bool('mp_enabled', False)
    mp_proxy_url = (request.form.get('mp_proxy_url') or '').strip()
    mp_timeout = _sub_clamp_int('mp_timeout', 120, 15, 300)
    mp_msg = ''
    if mp_enabled:
        if not mp_base_url:
            return jsonify({'success': False, 'message': '启用 MoviePilot 搜索时请填写 MoviePilot 地址'})
        mp_token_for_test = (moviepilot.get_api_token(moviepilot.get_config())
                             if mp_token_unchanged else mp_token_input)
        if not mp_token_for_test:
            return jsonify({'success': False, 'message': '启用 MoviePilot 搜索时请填写 API Token'})
        mp_ok, mp_test_msg = moviepilot.test_connection(mp_base_url, mp_token_for_test)
        if not mp_ok:
            return jsonify({'success': False, 'message': f'MoviePilot 连接测试失败: {mp_test_msg}'})
        mp_msg = f'；{mp_test_msg}'

    # qBittorrent 配置（MoviePilot PT 搜索结果直接交给 qB 下载）
    qb_url = (request.form.get('qb_url') or '').strip().rstrip('/')
    qb_key_input = (request.form.get('qb_api_key') or '').strip()
    qb_key_unchanged = (not qb_key_input) or qb_key_input.startswith('****')
    qb_save_path = (request.form.get('qb_save_path') or '/HDD4/Download').strip() or '/HDD4/Download'
    qb_tags = (request.form.get('qb_tags') or '订阅').strip() or '订阅'
    qb_key_for_test = (qbittorrent.get_api_key(qbittorrent.get_config())
                       if qb_key_unchanged else qb_key_input)
    qb_msg = ''
    if mp_enabled and (not qb_url or not qb_key_for_test):
        return jsonify({'success': False, 'message': '启用 MoviePilot PT 搜索需要填写 qBittorrent 地址和 API Key'})
    if qb_url and qb_key_for_test:
        qb_ok, qb_test_msg = qbittorrent.test_connection(qb_url, qb_key_for_test)
        if not qb_ok:
            return jsonify({'success': False, 'message': f'qBittorrent 连接测试失败: {qb_test_msg}'})
        qb_msg = f'；{qb_test_msg}'

    def _update_qb(qcfg):
        qcfg['url'] = qb_url
        if not qb_key_unchanged:
            qcfg['api_key'] = qbittorrent.encrypt_api_key(qb_key_input)
        qcfg['save_path'] = qb_save_path
        qcfg['tags'] = qb_tags

    qbittorrent.update_config(_update_qb)

    def _update_mp(mcfg):
        mcfg['base_url'] = mp_base_url
        if not mp_token_unchanged:
            mcfg['api_token'] = moviepilot.encrypt_api_token(mp_token_input)
        mcfg['enabled'] = mp_enabled
        mcfg['proxy_url'] = mp_proxy_url
        mcfg['timeout'] = mp_timeout

    moviepilot.update_config(_update_mp)

    def _update(cfg):
        cfg['base_url'] = base_url
        if not key_unchanged:
            cfg['api_key'] = emby.encrypt_api_key(api_key_input)
        cfg['enabled'] = True
        cfg['discover_library_name'] = discover_library_name
        cfg['discover_library_id'] = discover_library_id
        cfg['real_library_ids'] = real_library_ids
        cfg['user_ids'] = user_ids
        cfg['library_dir'] = library_dir
        cfg['placeholder_video_url'] = placeholder_video_url
        cfg['max_items'] = max_items
        cfg['lists'] = lists
        cfg['search_sources'] = sources
        cfg['prefer_resolutions'] = prefer_res
        cfg['match_keywords'] = match_keywords
        cfg['match_include_keywords'] = match_include
        cfg['match_exclude_keywords'] = match_exclude
        cfg['match_min_size_gb'] = match_min_size
        cfg['match_max_size_gb'] = match_max_size
        cfg['match_min_seeders'] = match_min_seeders
        cfg['auto_transfer'] = auto_transfer
        cfg['notify_no_resource'] = notify_no_resource
        cfg['save_dir_name'] = save_dir_name
        cfg['save_dir_cid'] = save_dir_cid
        cfg['save_dir_path'] = save_dir_path
        cfg['auto_discovery'] = auto_discovery
        cfg['auto_favorites'] = auto_favorites
        cfg['auto_process'] = auto_process
        cfg['discovery_interval_hours'] = discovery_hours
        cfg['favorite_poll_minutes'] = poll_minutes
        cfg['process_interval_minutes'] = process_minutes
        cfg['release_grace_days'] = grace_days

    emby.update_config(_update)
    _reschedule_subscription_jobs()

    note = ''
    if not discover_library_id:
        lib_id, lib_err = emby.resolve_discover_library_id(emby.get_config())
        if lib_id:
            note = f'；已定位媒体库「{discover_library_name}」'
        else:
            note = f'；注意：{lib_err}'
    return jsonify({'success': True, 'message': f'配置保存成功。{test_msg}{note}{mp_msg}{qb_msg}'})


@bp.route('/subscriptions/emby/libraries', methods=['GET'])
def subscription_emby_libraries():
    base_url = (request.args.get('base_url') or '').strip().rstrip('/')
    api_key = (request.args.get('api_key') or '').strip()
    if not base_url or not api_key or api_key == '****' or api_key.startswith('****'):
        cfg = emby.get_config()
        base_url = base_url or (cfg.get('base_url') or '').strip()
        api_key = emby.get_api_key(cfg)
    libs, err = emby.get_libraries(base_url, api_key)
    if err:
        return jsonify({'success': False, 'message': err})
    return jsonify({'success': True, 'libraries': libs})


@bp.route('/subscriptions/discovery/sync', methods=['POST'])
def subscription_discovery_sync():
    if not emby.is_configured():
        return jsonify({'success': False, 'message': '请先完成 Emby 配置'})
    subscription.trigger_async('discovery')
    return jsonify({'success': True, 'message': '占位发现库同步已在后台开始，稍后查看状态'})


@bp.route('/subscriptions/favorites/sync', methods=['POST'])
def subscription_favorites_sync():
    if not emby.is_configured():
        return jsonify({'success': False, 'message': '请先完成 Emby 配置'})
    subscription.trigger_async('favorites')
    return jsonify({'success': True, 'message': '收藏同步已在后台开始，稍后查看状态'})


@bp.route('/subscriptions/process', methods=['POST'])
def subscription_process_run():
    if not emby.is_configured():
        return jsonify({'success': False, 'message': '请先完成 Emby 配置'})
    force = _sub_form_bool('force', False)
    subscription.trigger_async('process', force=force)
    return jsonify({'success': True, 'message': '订阅处理已在后台开始，稍后查看状态'})


def _enrich_qb_status(data):
    """为走 qBittorrent 下载的 MP 来源订阅补充实时下载状态"""
    subs = data.get('subscriptions') or []
    mp_targets = [
        s for s in subs
        if s.get('status') == 'transferred' and s.get('candidate_source') == 'mp' and s.get('magnet_hash')
    ]
    data['qb_configured'] = qbittorrent.is_configured()
    if not mp_targets:
        return
    if not data['qb_configured']:
        for s in mp_targets:
            s['qb_status'] = {'state': 'unconfigured'}
        return
    hashes = list({str(s.get('magnet_hash') or '').lower() for s in mp_targets if s.get('magnet_hash')})
    ok, info = qbittorrent.get_torrents_info(hashes=hashes)
    if not ok:
        for s in mp_targets:
            s['qb_status'] = {'state': 'unknown', 'error': str(info)}
        return
    by_hash = {str(t.get('hash') or '').lower(): t for t in (info or []) if isinstance(t, dict)}
    for s in mp_targets:
        t = by_hash.get(str(s.get('magnet_hash') or '').lower())
        if not t:
            s['qb_status'] = {'state': 'missing', 'progress': 0.0, 'dlspeed': 0, 'eta': 0, 'size': 0}
            continue
        s['qb_status'] = {
            'state': str(t.get('state') or ''),
            'progress': float(t.get('progress') or 0),
            'dlspeed': int(t.get('dlspeed') or 0),
            'upspeed': int(t.get('upspeed') or 0),
            'eta': int(t.get('eta') or 0),
            'size': int(t.get('size') or 0),
            'downloaded': int(t.get('downloaded') or 0),
            'num_seeds': int(t.get('num_seeds') or 0),
            'num_leechs': int(t.get('num_leechs') or 0),
            'name': str(t.get('name') or ''),
            'completion_on': int(t.get('completion_on') or 0),
            'save_path': str(t.get('save_path') or ''),
        }


@bp.route('/subscriptions/overview', methods=['GET'])
def subscription_overview():
    data = subscription.get_overview()
    for d in (data.get('discovery_items') or []):
        d['poster_url'] = f"/subscriptions/discovery/poster/{d.get('tmdb_id')}"
    if _is_guest():
        # 访客脱敏：不返回磁力哈希、115 目录、qB 状态、Emby 信息、错误详情等
        guest_subs = [{
            'id': s.get('id'),
            'tmdb_id': s.get('tmdb_id'),
            'status': s.get('status'),
            'poster_url': s.get('poster_url'),
        } for s in (data.get('subscriptions') or [])]
        guest_disc = []
        for d in (data.get('discovery_items') or []):
            guest_disc.append({
                'tmdb_id': d.get('tmdb_id'),
                'title': d.get('title'),
                'original_title': d.get('original_title'),
                'year': d.get('year'),
                'status': d.get('status'),
                'media_type': d.get('media_type') or 'movie',
                'poster_url': d.get('poster_url'),
            })
        counts = ((data.get('stats') or {}).get('subscriptions') or {})
        return jsonify({
            'success': True,
            'emby_configured': True,
            'subscriptions': guest_subs,
            'discovery_items': guest_disc,
            'stats': {'subscriptions': {'completed': counts.get('completed', 0)}},
        })
    _enrich_qb_status(data)
    return jsonify({
        'success': True,
        'emby_configured': emby.is_configured(),
        **data,
    })


@bp.route('/subscriptions/tmdb/search', methods=['GET'])
def subscription_tmdb_search():
    """手动搜索 TMDB 电影（老电影/冷门片）"""
    if _is_guest() and not _guest_rate_allowed('guest_tmdb_search', 30, 60):
        return jsonify({'success': False, 'message': '搜索过于频繁，请稍后再试'}), 429
    if not emby.is_configured():
        return jsonify({'success': False, 'message': '请先完成 Emby 配置'})
    query = (request.args.get('query') or '').strip()
    year = (request.args.get('year') or '').strip()
    if not query:
        return jsonify({'success': False, 'message': '请输入片名关键词'})
    try:
        page = max(1, min(500, int(request.args.get('page') or 1)))
    except (TypeError, ValueError):
        page = 1
    try:
        results = subscription.search_tmdb_movies(query, year, page=page)
    except Exception as e:
        return jsonify({'success': False, 'message': str(e)})
    for r in results:
        p = str(r.get('poster_path') or '').lstrip('/')
        r['poster_url'] = f'/poster?f={p}&size=w342' if p else ''
    return jsonify({'success': True, 'page': page, 'results': results})


@bp.route('/subscriptions/manual/add', methods=['POST'])
def subscription_manual_add():
    """把手动搜索到的影片加入占位发现库，或直接创建订阅"""
    if _is_guest() and not _guest_rate_allowed('guest_subscribe', 15, 60):
        return jsonify({'success': False, 'message': '操作过于频繁，请稍后再试'}), 429
    if not emby.is_configured():
        return jsonify({'success': False, 'message': '请先完成 Emby 配置'}), 400
    try:
        tmdb_id = int((request.form.get('tmdb_id') or '').strip())
    except (TypeError, ValueError):
        return jsonify({'success': False, 'message': '无效的 TMDB ID'}), 400
    mode = (request.form.get('mode') or 'discover').strip().lower()
    # 访客只能直接订阅，不能仅加入待订阅库
    subscribe = True if _is_guest() else (mode == 'subscribe')
    result = subscription.add_manual_movie(tmdb_id, subscribe=subscribe)
    status = 200 if result.get('success') else 400
    return jsonify(result), status


@bp.route('/subscriptions/guest_config', methods=['GET'])
def subscription_guest_get_config():
    info = guest_access.get_config()
    return jsonify({
        'success': True,
        **info,
        'share_url': request.host_url.rstrip('/') + '/share/login',
    })


@bp.route('/subscriptions/guest_config', methods=['POST'])
def subscription_guest_set_config():
    enabled = _sub_form_bool('guest_enabled', False)
    password = (request.form.get('guest_password') or '').strip()
    ok, msg = guest_access.set_config(enabled, password if password else None)
    if not ok:
        return jsonify({'success': False, 'message': msg}), 400
    info = guest_access.get_config()
    logger.info(f'[分享访问] 好友分享访问已{"启用" if info["enabled"] else "关闭"}'
                + ('，访客密码已更新' if password else ''))
    return jsonify({
        'success': True,
        'message': '分享设置已保存',
        **info,
        'share_url': request.host_url.rstrip('/') + '/share/login',
    })


@bp.route('/subscriptions/litepan_config', methods=['GET'])
def subscription_litepan_get_config():
    return jsonify({'success': True, **litepan.get_public_config()})


@bp.route('/subscriptions/litepan_config', methods=['POST'])
def subscription_litepan_set_config():
    enabled = _sub_form_bool('litepan_enabled', False)
    base_url = (request.form.get('litepan_base_url') or '').strip()
    username = (request.form.get('litepan_username') or '').strip()
    password = (request.form.get('litepan_password') or '').strip()
    ok, msg = litepan.save_config(enabled, base_url, username, password if password else None)
    if not ok:
        return jsonify({'success': False, 'message': msg}), 400
    connected = False
    conn_msg = ''
    if enabled:
        connected, conn_msg = litepan.test_connection()
    info = litepan.get_public_config()
    message = 'LitePan 联动设置已保存'
    if enabled:
        message += '；' + (conn_msg if connected else '但连接失败: ' + conn_msg)
    logger.info(f'[LitePan] 设置已保存 enabled={info["enabled"]} connected={connected} {conn_msg}')
    return jsonify({
        'success': True,
        'message': message,
        'connected': connected,
        **info,
    })


@bp.route('/subscriptions/<int:sub_id>/cancel', methods=['POST'])
def subscription_cancel(sub_id: int):
    result = subscription.cancel_subscription(sub_id)
    status = 200 if result.get('success') else 400
    return jsonify(result), status


@bp.route('/subscriptions/<int:sub_id>/retry', methods=['POST'])
def subscription_retry(sub_id: int):
    if not emby.is_configured():
        return jsonify({'success': False, 'message': '请先完成 Emby 配置'}), 400
    result = subscription.retry_subscription(sub_id)
    status = 200 if result.get('success') else 400
    return jsonify(result), status


def _job_subscription_discovery() -> None:
    subscription.sync_discovery()


def _job_subscription_favorites() -> None:
    subscription.sync_favorites()


def _job_subscription_process() -> None:
    subscription.process_pending(force=False)


def _reschedule_subscription_jobs() -> None:
    """按配置注册/更新订阅相关定时任务"""
    if scheduler is None:
        return
    cfg = emby.get_config()
    specs = [
        ('subscription_discovery', _job_subscription_discovery,
         bool(cfg.get('auto_discovery', True)), int(cfg.get('discovery_interval_hours') or 6) * 3600),
        ('subscription_favorites', _job_subscription_favorites,
         bool(cfg.get('auto_favorites', True)), int(cfg.get('favorite_poll_minutes') or 2) * 60),
        ('subscription_process', _job_subscription_process,
         bool(cfg.get('auto_process', True)), int(cfg.get('process_interval_minutes') or 5) * 60),
    ]
    for job_id, func, enabled, seconds in specs:
        try:
            scheduler.remove_job(job_id)
        except Exception:
            pass
        if not enabled or not emby.is_configured(cfg) or seconds <= 0:
            continue
        scheduler.add_job(
            func,
            trigger=IntervalTrigger(seconds=seconds),
            id=job_id,
            replace_existing=True,
            max_instances=1,
            coalesce=True,
        )
        logger.info(f'[订阅调度] 已启用 {job_id}，间隔 {seconds} 秒')
