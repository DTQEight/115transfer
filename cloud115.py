import requests
import json
import os
import time
import threading
from typing import Optional

# 加密工具统一入口
from crypto_utils import encrypt, decrypt

CONFIG_FILE = os.path.join(os.environ.get('DATA_DIR', os.path.dirname(os.path.abspath(__file__))), 'cloud115_config.json')

USER_AGENT = 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36'

# Cookie 缓存：避免每次API调用都读配置文件解密Cookie
_cookie_cache: Optional[str] = None
_cookie_cache_ts: float = 0
_COOKIE_CACHE_TTL: int = 30  # 30秒缓存

# 配置文件读写锁：cloud115_config.json 同时被 cloud115、media.tmdb、media.organizer 等模块访问，
# 必须用同一把锁保护，避免 load→modify→save 事务期间被其他线程覆盖
_config_lock = threading.Lock()


def _load_unlocked():
    if os.path.exists(CONFIG_FILE):
        with open(CONFIG_FILE, 'r', encoding='utf-8') as f:
            return json.load(f)
    return {}


def _save_unlocked(config):
    os.makedirs(os.path.dirname(CONFIG_FILE), exist_ok=True)
    with open(CONFIG_FILE, 'w', encoding='utf-8') as f:
        json.dump(config, f, ensure_ascii=False, indent=2)


def load_config():
    with _config_lock:
        return _load_unlocked()


def save_config(config):
    with _config_lock:
        _save_unlocked(config)


def update_config(mutator):
    """事务性更新配置：load → mutator(config) → save，整个过程持有锁"""
    with _config_lock:
        config = _load_unlocked()
        mutator(config)
        _save_unlocked(config)


def _request_with_retry(method, url, max_retries=3, **kwargs):
    """带重试的请求，遇到429/5xx/连接错误自动重试

    405 不重试：115 返回 405 时通常是 Tengine 风控页（请求过频），
    短时间内重试只会加重封禁，直接失败让上层提示更合理。
    """
    resp = None
    for attempt in range(max_retries):
        try:
            if method == 'GET':
                resp = requests.get(url, **kwargs)
            else:
                resp = requests.post(url, **kwargs)
            if resp.status_code in (429, 500, 502, 503):
                if attempt < max_retries - 1:
                    time.sleep(1 * (attempt + 1))
                    continue
            return resp
        except (requests.Timeout, requests.ConnectionError):
            if attempt < max_retries - 1:
                time.sleep(1 * (attempt + 1))
                continue
            raise
    return resp


def get_cookie_string():
    """获取Cookie字符串，带缓存避免每次请求都读配置文件"""
    global _cookie_cache, _cookie_cache_ts
    now = time.time()
    if _cookie_cache is not None and (now - _cookie_cache_ts < _COOKIE_CACHE_TTL):
        return _cookie_cache
    config = load_config()
    cookie = decrypt(config.get('cookie', ''))
    _cookie_cache = cookie
    _cookie_cache_ts = now
    return cookie


def invalidate_cookie_cache():
    """配置变更后调用，清除Cookie缓存"""
    global _cookie_cache, _cookie_cache_ts
    _cookie_cache = None
    _cookie_cache_ts = 0


def _get_headers():
    return {
        'User-Agent': USER_AGENT,
        'Cookie': get_cookie_string(),
        'Content-Type': 'application/x-www-form-urlencoded',
        'Referer': 'https://115.com/',
        'Origin': 'https://115.com',
    }


def verify_cookie():
    cookie = get_cookie_string()
    if not cookie:
        return False, '未配置115 Cookie'

    try:
        url = 'https://my.115.com/?ct=ajax&ac=nav'
        headers = {
            'User-Agent': USER_AGENT,
            'Cookie': cookie,
        }
        resp = requests.get(url, headers=headers, timeout=10)
        
        if resp.status_code != 200:
            return False, f'请求失败，状态码: {resp.status_code}'
        
        try:
            data = resp.json()
            if data.get('state') is True and data.get('data'):
                user_name = data['data'].get('user_name', '未知')
                return True, f'验证成功 (用户: {user_name})'
            return False, f'Cookie已失效，请重新获取'
        except json.JSONDecodeError:
            return False, f'响应格式错误'
    except requests.exceptions.Timeout:
        return False, '请求超时，请检查网络连接'
    except requests.exceptions.ConnectionError:
        return False, '连接失败，请检查网络'
    except Exception as e:
        return False, f'验证失败: {str(e)}'


def add_offline_task(magnet_url, save_path_id=None):
    cookie = get_cookie_string()
    if not cookie:
        return False, '未配置115 Cookie'

    if save_path_id is None:
        save_path_id, _ = get_default_save_path()

    try:
        url = 'https://115.com/web/lixian/?ct=lixian&ac=add_task_url'
        data = {
            'url': magnet_url,
            'wp_path_id': save_path_id,
        }
        resp = requests.post(url, headers=_get_headers(), data=data, timeout=30)
        result = resp.json()

        if result.get('state') is True or result.get('state') == 1:
            return True, '离线任务添加成功'
        else:
            error_msg = result.get('error_msg') or result.get('error') or result.get('msg') or '未知错误'
            return False, f'添加失败: {error_msg}'
    except requests.Timeout:
        return False, '请求超时，请稍后重试'
    except Exception as e:
        return False, f'请求失败: {str(e)}'


def get_task_list(page=1, page_row=100):
    cookie = get_cookie_string()
    if not cookie:
        return False, '未配置115 Cookie', []

    # 先校验 Cookie 是否仍有效（失效时 web/lixian 接口会跳登录页 HTML，导致格式错误）
    try:
        nav_resp = requests.get('https://my.115.com/?ct=ajax&ac=nav',
                                headers=_get_headers(), timeout=10)
        nav_data = nav_resp.json()
        if nav_data.get('state') is not True:
            return False, '115 Cookie 已失效，请重新获取后再试', []
    except (json.JSONDecodeError, Exception):
        # 校验本身失败不直接中断，仍尝试请求任务列表
        pass

    try:
        # 115 离线任务列表正确接口：POST /web/lixian/?ct=lixian&ac=task_lists（复数 s）
        # form-data: page, page_row
        url = 'https://115.com/web/lixian/?ct=lixian&ac=task_lists'
        data = {'page': int(page), 'page_row': int(page_row)}
        resp = requests.post(url, headers=_get_headers(), data=data, timeout=15)

        if resp.status_code != 200:
            snippet = resp.text[:150].replace('\n', ' ').replace('\r', '')
            return False, f'请求失败，状态码: {resp.status_code}。响应片段：{snippet}', []

        try:
            result = resp.json()
        except json.JSONDecodeError:
            snippet = resp.text[:150].replace('\n', ' ').replace('\r', '')
            # 老接口最大概率跳转到登录 HTML 页（Cookie 失效/域变化）
            return False, f'115返回非JSON，疑似Cookie失效或接口变更。响应片段：{snippet}', []

        state_ok = (
            result.get('state') is True
            or result.get('state') == 1
            or result.get('errcode') == 0
            or result.get('errno') == 0
            or result.get('code') == 0
            or (isinstance(result.get('data'), dict) and 'tasks' in result.get('data', {}))
        )
        if state_ok:
            tasks = (
                result.get('result')
                or result.get('data')
                or result.get('tasks')
                or result.get('list')
                or []
            )
            if isinstance(tasks, dict):
                tasks = (
                    tasks.get('tasks')
                    or tasks.get('list')
                    or tasks.get('items')
                    or []
                )
            return True, '获取成功', tasks if isinstance(tasks, list) else []
        err = (
            result.get('error_msg')
            or result.get('error')
            or result.get('errmsg')
            or result.get('msg')
            or result.get('message')
            or '获取任务列表失败'
        )
        return False, str(err), []
    except Exception as e:
        return False, f'获取失败: {str(e)}', []


def batch_add_offline_tasks(magnet_urls, save_path_id=None):
    if save_path_id is None:
        save_path_id, _ = get_default_save_path()
    results = []
    for magnet in magnet_urls:
        success, msg = add_offline_task(magnet, save_path_id)
        # magnet 保留完整值供调用方匹配电影，display_magnet 用于展示
        results.append({'magnet': magnet, 'display_magnet': magnet[:50] + '...', 'success': success, 'message': msg})
        if success:
            time.sleep(1)
    return results


def get_dir_list(cid='0'):
    cookie = get_cookie_string()
    if not cookie:
        return False, '未配置115 Cookie', []

    try:
        # 主接口
        url = f'https://webapi.115.com/files?aid=1&cid={cid}&o=user_utime&asc=0&offset=0&show_dir=1&snap=0&natsort=1&format=json'
        resp = _request_with_retry('GET', url, headers=_get_headers(), timeout=15)
        
        # 如果主接口失败，尝试备用接口
        if resp.status_code != 200:
            url2 = f'https://webapi.115.com/files?aid=1&cid={cid}&o=user_ptime&asc=0&offset=0&show_dir=1&snap=0&natsort=1&format=json&cur=1'
            resp = _request_with_retry('GET', url2, headers=_get_headers(), timeout=15)
        
        if resp.status_code != 200:
            return False, f'请求失败，状态码: {resp.status_code}', []
        
        data = resp.json()
        if data.get('errno') == 0 or data.get('state') is True:
            dirs = []
            items = data.get('data', [])
            if isinstance(items, list):
                for item in items:
                    if isinstance(item, dict) and item.get('cid') and item.get('n'):
                        dirs.append({
                            'cid': str(item['cid']),
                            'name': item['n'],
                            'parent_id': str(item.get('pid', '0'))
                        })
            return True, '获取成功', dirs
        return False, f'获取目录列表失败: {data.get("error", "未知错误")}', []
    except Exception as e:
        return False, f'获取失败: {str(e)}', []


def get_default_save_path():
    config = load_config()
    return config.get('save_path_id', '0'), config.get('save_path_name', '根目录')


def set_default_save_path(path_id, path_name=None):
    def _update(cfg):
        cfg['save_path_id'] = path_id
        # 只在传入了非空 path_name 时才更新，避免覆盖用户已有设置
        if path_name:
            cfg['save_path_name'] = path_name
    update_config(_update)


def create_dir(parent_cid, dir_name):
    """创建目录，返回 (success, message_or_new_cid)"""
    cookie = get_cookie_string()
    if not cookie:
        return False, '未配置115 Cookie'

    try:
        url = 'https://webapi.115.com/files/add'
        data = {
            'pid': parent_cid,
            'cname': dir_name,
        }
        resp = requests.post(url, headers=_get_headers(), data=data, timeout=15)
        result = resp.json()
        if result.get('errno') == 0 or result.get('state') is True:
            cid = result.get('cid', result.get('file_id', ''))
            return True, str(cid) if cid else '目录创建成功'
        return False, f'创建失败: {result.get("error", "未知错误")}'
    except Exception as e:
        return False, f'创建失败: {str(e)}'


VIDEO_EXTENSIONS = {'.mp4', '.mkv', '.avi', '.mov', '.wmv', '.flv', '.ts', '.m2ts', '.mpg', '.mpeg', '.webm', '.m4v', '.rmvb', '.iso'}


def is_video_file(filename):
    """判断是否为视频文件"""
    name = filename.lower()
    return any(name.endswith(ext) for ext in VIDEO_EXTENSIONS)


def list_files(cid='0', offset=0, limit=100, show_dir=1):
    """列出目录下的文件和子目录"""
    cookie = get_cookie_string()
    if not cookie:
        return False, '未配置115 Cookie', []

    try:
        # 主接口
        url = f'https://webapi.115.com/files?aid=1&cid={cid}&o=user_utime&asc=0&offset={offset}&show_dir={show_dir}&snap=0&natsort=1&format=json&limit={limit}'
        resp = _request_with_retry('GET', url, headers=_get_headers(), timeout=15)

        # 如果主接口失败，尝试备用接口
        if resp.status_code != 200:
            url2 = f'https://webapi.115.com/files?aid=1&cid={cid}&o=user_ptime&asc=0&offset={offset}&show_dir={show_dir}&snap=0&natsort=1&format=json&limit={limit}&cur=1'
            resp = _request_with_retry('GET', url2, headers=_get_headers(), timeout=15)

        if resp.status_code != 200:
            return False, f'请求失败，状态码: {resp.status_code}', []

        data = resp.json()
        if data.get('errno') == 0 or data.get('state') is True:
            items = []
            raw = data.get('data', [])
            if isinstance(raw, list):
                for item in raw:
                    if not isinstance(item, dict):
                        continue
                    is_dir = item.get('cid') and not item.get('fid')
                    if is_dir:
                        items.append({
                            'type': 'dir',
                            'cid': str(item['cid']),
                            'name': item.get('n', ''),
                            'parent_id': str(item.get('pid', cid)),
                        })
                    elif item.get('fid'):
                        items.append({
                            'type': 'file',
                            'fid': str(item['fid']),
                            'name': item.get('n', ''),
                            'size': int(item.get('s', 0)),
                            'pickcode': item.get('pc', ''),
                            'parent_id': str(item.get('pid', cid)),
                        })
            return True, '获取成功', items
        return False, f'获取列表失败: {data.get("error", "未知错误")}', []
    except Exception as e:
        return False, f'获取失败: {str(e)}', []


def move_files(file_ids, target_cid):
    """批量移动文件到目标目录（带HTTP层重试）"""
    cookie = get_cookie_string()
    if not cookie:
        return False, '未配置115 Cookie'
    if not file_ids:
        return False, '文件ID列表为空'

    try:
        url = 'https://webapi.115.com/files/move'
        data = {'pid': target_cid}
        for i, fid in enumerate(file_ids):
            data[f'fid[{i}]'] = fid
        resp = _request_with_retry('POST', url, max_retries=3, headers=_get_headers(), data=data, timeout=30)
        result = resp.json()
        if result.get('errno') == 0 or result.get('state') is True:
            return True, '移动成功'
        return False, f'移动失败: {result.get("error", "未知错误")}'
    except Exception as e:
        return False, f'移动失败: {str(e)}'


def rename_files(items):
    """批量重命名文件/文件夹

    Args:
        items: [(fid, new_name), ...]
    Returns:
        (success, message)
    """
    cookie = get_cookie_string()
    if not cookie:
        return False, '未配置115 Cookie'
    if not items:
        return False, '没有需要重命名的条目'

    try:
        url = 'https://webapi.115.com/files/batch_rename'
        data = {}
        for fid, new_name in items:
            data[f'files_new_name[{fid}]'] = new_name
        resp = _request_with_retry('POST', url, max_retries=3, headers=_get_headers(), data=data, timeout=30)
        result = resp.json()
        if result.get('state') is True or result.get('errno') == 0:
            return True, '重命名成功'
        return False, f'重命名失败: {result.get("error") or "未知错误"}'
    except Exception as e:
        return False, f'重命名失败: {str(e)}'


def delete_files(items):
    """批量删除文件（移入115回收站）

    Args:
        items: [(fid, parent_cid), ...] 同一父目录的文件会合并为一次请求
    Returns:
        (success, message)
    """
    cookie = get_cookie_string()
    if not cookie:
        return False, '未配置115 Cookie'
    if not items:
        return False, '没有需要删除的文件'

    groups = {}
    for fid, pid in items:
        groups.setdefault(str(pid or '0'), []).append(str(fid))

    deleted = 0
    try:
        for pid, fids in groups.items():
            url = 'https://webapi.115.com/rb/delete'
            data = {'pid': pid}
            for i, fid in enumerate(fids):
                data[f'fid[{i}]'] = fid
            resp = _request_with_retry('POST', url, max_retries=3, headers=_get_headers(), data=data, timeout=30)
            result = resp.json()
            if not (result.get('state') is True or result.get('errno') == 0):
                return False, f'删除失败: {result.get("error") or "未知错误"}'
            deleted += len(fids)
        return True, f'已删除 {deleted} 个文件'
    except Exception as e:
        return False, f'删除失败: {str(e)}'


def get_video_files_recursive(cid, max_depth=5, current_depth=0, folder_name='', _visited=None):
    """递归获取目录下所有视频文件

    使用 _visited 集合检测循环引用，避免因符号链接或目录结构异常导致无限递归
    """
    if current_depth >= max_depth:
        return []
    if _visited is None:
        _visited = set()
    if cid in _visited:
        return []
    _visited.add(cid)

    video_files = []
    success, msg, items = list_files(cid, show_dir=1)
    if not success:
        return video_files

    for item in items:
        if item['type'] == 'dir':
            video_files.extend(get_video_files_recursive(
                item['cid'], max_depth, current_depth + 1,
                folder_name=item['name'], _visited=_visited
            ))
        elif item['type'] == 'file' and is_video_file(item['name']):
            item['folder_name'] = folder_name
            video_files.append(item)

    return video_files
