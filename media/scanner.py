"""扫描115目录，解析文件名提取标题和年份"""
import re
import sys
import os
import time
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import cloud115

# 递归扫描时的请求间隔（秒）：115 对高频请求会返回 405 风控页，放慢可降低触发概率
API_GAP = 0.3


# 开头的方括号块（【...】 [ ... ] （...） 等）
_SITE_BRACKET_RE = re.compile(r'^\s*[\[【(（]([^\]】)）]{0,80})[\]】)）]\s*')
# 块内出现域名或站点关键词才认定为站点前缀，避免误伤 [国语配音+中文字幕] 这类标签
_SITE_HINT_RE = re.compile(
    r'https?://|www\.|[a-z0-9-]{2,}\.(?:com|net|org|cn|cc|tv|me|xyz|top|vip|info|club)\b'
    r'|高清影视之家|不太灵|公益影视|影视之家', re.IGNORECASE)


def strip_site_prefix(name, max_rounds=3):
    """去掉文件名/文件夹名开头的站点前缀

    只剥离开头、且方括号内必须含域名或站点关键词，最多剥 max_rounds 层。
    例：【首发于高清影视之家 www.BBQDDQ.com】中国机长[...] → 中国机长[...]
    """
    if not name:
        return name
    original = name
    for _ in range(max_rounds):
        m = _SITE_BRACKET_RE.match(name)
        if not m or not _SITE_HINT_RE.search(m.group(1)):
            break
        name = name[m.end():]
    stripped = name.strip()
    # 剥完只剩扩展名（如【广告 www.x.com】.mkv → .mkv）时放弃，避免产生无意义的文件名
    if not stripped or re.fullmatch(r'\.\w{1,6}', stripped):
        return original
    return stripped


def parse_media_name(filename):
    """从文件名解析出媒体名称和年份"""
    name = filename
    # 去掉扩展名
    if '.' in name:
        parts = name.rsplit('.', 1)
        if len(parts[-1]) <= 5:
            name = parts[0]

    # 提取年份（支持末尾无分隔符的情况）
    year = None
    # 先尝试带分隔符的年份
    year_match = re.search(r'[\.\(\[\s_\-](\d{4})[\.\)\]\s_\-]', name)
    if year_match:
        y = int(year_match.group(1))
        if 1900 < y < 2050:
            year = y
    # 再尝试末尾年份 (如 Good.Will.Hunting.1997)
    if not year:
        year_match = re.search(r'[\.\(\[\s_\-](\d{4})$', name)
        if year_match:
            y = int(year_match.group(1))
            if 1900 < y < 2050:
                year = y

    # 清理常见标签
    clean_patterns = [
        r'\[.*?\]',
        r'\(.*?\)',
        r'S\d{1,2}E\d{1,3}',
        r'S\d{1,2}\b',
        r'EP?\d{1,4}\b',
        r'\b4K\b|\b2160p\b|\b1080p\b|\b720p\b|\b480p\b',
        r'BluRay|WEB-DL|WEBRip|HDRip|DVDRip|BDRip|REMUX',
        r'x264|x265|H\.?264|H\.?265|HEVC|AVC|10bit|8bit',
        r'AAC|DTS[-\s]?(?:HD|X)?|FLAC|AC3|Atmos|TrueHD|DD[P+]?\s*\d\.\d',
        r'\d+[Aa]udio',
        r'AMZN|NF|Netflix|iQIYI|Bilibili',
        r'国粤|国语|中字|中英|简繁|双语|多音轨|多国语|特效字幕',
        r'未删减|加长版|导演剪辑|剧场版',
        r'\bCC\b|\bSUBBED\b|\bEXTENDED\b|\bREPACK\b',
        r'\bIMAX\b|\bIMDb\b',
    ]

    cleaned = name
    for pattern in clean_patterns:
        cleaned = re.sub(pattern, '', cleaned, flags=re.IGNORECASE)

    # 去掉末尾发行组名（最后一个 - 后面的纯字母大写串）
    cleaned = re.sub(r'[-\.][A-Z]{2,}$', '', cleaned)

    # 清理多余符号和年份
    cleaned = re.sub(r'[._\-]+', ' ', cleaned).strip()
    cleaned = re.sub(r'\b(19|20)\d{2}\b', '', cleaned)
    cleaned = re.sub(r'\s+', ' ', cleaned).strip()

    # 如果年份没提取到，再从原名尝试
    if not year:
        year_match = re.search(r'(\d{4})', filename)
        if year_match:
            y = int(year_match.group(1))
            if 1900 < y < 2050:
                year = y

    return {
        'original_name': filename,
        'cleaned_name': cleaned,
        'year': year,
    }


# 疑似无效小文件的扩展名（广告/占位文件）与体积上限
JUNK_EXTENSIONS = {'.mp4', '.mkv', '.doc', '.docx', '.png', '.pdf'}
JUNK_MAX_BYTES = 5 * 1024 * 1024


def _list_all_entries(cid):
    """分页列出目录下的全部条目，避免单页 100 条截断"""
    entries = []
    offset = 0
    for _ in range(50):  # 单目录最多 5000 条，防止接口忽略 offset 时死循环
        ok, msg, page = cloud115.list_files(cid, offset=offset, limit=100, show_dir=1)
        if not ok:
            break
        entries.extend(page)
        if len(page) < 100:
            break
        offset += 100
    return entries


def scan_junk_files(cid, max_bytes=JUNK_MAX_BYTES, max_depth=6, _depth=0, _visited=None, _path=''):
    """递归查找疑似无效的小文件

    判定条件：扩展名在 JUNK_EXTENSIONS 中，且体积小于 max_bytes。
    返回 [{fid, name, size, parent_id, path}]
    """
    if _depth >= max_depth:
        return []
    if _visited is None:
        _visited = set()
    if cid in _visited:
        return []
    _visited.add(cid)
    if _depth > 0:
        time.sleep(API_GAP)  # 降低递归时对 115 的请求频率

    junk = []
    for item in _list_all_entries(cid):
        if item['type'] == 'dir':
            sub_path = f'{_path}/{item["name"]}' if _path else item['name']
            junk.extend(scan_junk_files(item['cid'], max_bytes, max_depth,
                                        _depth + 1, _visited, sub_path))
        elif item['type'] == 'file':
            # 用 endswith 而非 splitext：splitext('.mkv') 会当成无扩展名
            name_low = (item['name'] or '').lower()
            if any(name_low.endswith(ext) for ext in JUNK_EXTENSIONS) \
                    and item.get('size', 0) < max_bytes:
                junk.append({
                    'fid': item['fid'],
                    'name': item['name'],
                    'size': item.get('size', 0),
                    'parent_id': item.get('parent_id', cid),
                    'path': _path,
                })
    return junk


def strip_prefixes_recursive(cid, max_depth=4, _depth=0, _visited=None):
    """递归重命名带站点前缀的文件夹（转存后自动执行，无预览）

    只改文件夹名，文件夹里面的文件保持原名（无效小文件交给清理逻辑删除）。
    只用 strip_site_prefix 的保守规则：仅剥离开头含域名/站点关键词的方括号块。
    返回已成功重命名的明细 [('dir', fid, old_name, new_name), ...]
    """
    if _depth >= max_depth:
        return []
    if _visited is None:
        _visited = set()
    if cid in _visited:
        return []
    _visited.add(cid)
    if _depth > 0:
        time.sleep(API_GAP)  # 降低递归时对 115 的请求频率

    changed = []
    for item in _list_all_entries(cid):
        if item['type'] != 'dir':
            continue  # 只改文件夹名，里面的文件不动
        old_name = item.get('name') or ''
        new_name = strip_site_prefix(old_name)
        fid = item.get('cid')
        if fid and new_name and new_name != old_name:
            ok, msg = cloud115.rename_files([(fid, new_name)])
            if ok:
                changed.append(('dir', str(fid), old_name, new_name))
        changed.extend(strip_prefixes_recursive(item['cid'], max_depth,
                                                _depth + 1, _visited))
    return changed


def scan_115_directory(cid, recursive=True):
    """扫描115目录，返回视频文件列表（带解析信息）"""
    if recursive:
        video_files = cloud115.get_video_files_recursive(cid)
    else:
        success, msg, items = cloud115.list_files(cid, show_dir=0)
        video_files = [item for item in items if item['type'] == 'file' and cloud115.is_video_file(item['name'])]

    result = []
    for f in video_files:
        parsed = parse_media_name(f['name'])
        folder = f.get('folder_name', '')
        # 如果有文件夹名，也解析一下
        folder_parsed = parse_media_name(folder) if folder else None
        # 优先用文件夹名的中文作为搜索名（文件夹名通常是电影中文名）
        search_name = parsed['cleaned_name']
        if folder_parsed and folder_parsed['cleaned_name']:
            # 如果文件夹名包含中文，优先用文件夹名
            if re.search(r'[\u4e00-\u9fff]', folder_parsed['cleaned_name']):
                search_name = folder_parsed['cleaned_name']
        result.append({
            'fid': f['fid'],
            'name': f['name'],
            'size': f.get('size', 0),
            'pickcode': f.get('pickcode', ''),
            'parent_id': f.get('parent_id', cid),
            'folder_name': folder,
            'cleaned_name': search_name,
            'year': parsed['year'] or (folder_parsed['year'] if folder_parsed else None),
        })

    return result


def get_directory_tree(cid='0', max_depth=3, current_depth=0):
    """获取目录树结构"""
    if current_depth >= max_depth:
        return []

    tree = []
    success, msg, items = cloud115.list_files(cid, show_dir=1)
    if not success:
        return tree

    dirs = [item for item in items if item['type'] == 'dir']
    for d in dirs:
        node = {
            'cid': d['cid'],
            'name': d['name'],
            'children': get_directory_tree(d['cid'], max_depth, current_depth + 1),
        }
        tree.append(node)

    return tree
