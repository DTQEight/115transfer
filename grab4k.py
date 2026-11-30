"""Grab4K 资源库（Excel）搜索：独立的搜索来源

数据文件：DATA_DIR/grab4k_data.xlsx（从 NAS 手动替换，改完自动重新加载）
表格结构：多个 sheet（电影区/剧集区/动漫区/纪录片/演唱会/...），共同点是：
  - 片名列：电影名称 / 剧集名称 / 动漫名称 / 纪录片名称 / 演唱会名称 / 文本
  - 资源描述列：含清晰度与大小，如 "4K WEB[8.30G]"
  - 115 链接列：单元格文字是占位符，真实地址在超链接里
  - 磁力链接列：单元格文字也是占位符，超链接形如
        https://magnet/?xt=urn:btih:HASH&dn=NAME
    去掉 https://magnet/ 前缀（补 magnet:?）即为合法磁力链接。
"""
import os
import re
import threading
from typing import Any, Dict, List, Optional, Tuple

import openpyxl

DATA_DIR: str = os.environ.get('DATA_DIR', os.path.dirname(os.path.abspath(__file__)))
DATA_FILE: str = os.path.join(DATA_DIR, 'grab4k_data.xlsx')

# 无片名列的汇总页（只有资源描述/链接/类型/年份），无法按名称搜索
_SKIP_SHEETS = {'蚂蚁4K全站'}
_NAME_KEYS = ('名称', '文本')
_LINK_KEYS = ('网盘链接', '资源链接')
_MAGNET_KEYS = ('磁力',)
_DESC_KEYS = ('资源描述', '资源版本')
_SIZE_RE = re.compile(r'(\d+(?:\.\d+)?)\s*(TB|GB|G|MB)\s*\]?', re.I)

_cache_lock = threading.Lock()
_cache: Dict[str, Any] = {'mtime': None, 'rows': []}

_CN_NUM = {'一': 1, '二': 2, '两': 2, '三': 3, '四': 4, '五': 5, '六': 6, '七': 7, '八': 8, '九': 9, '十': 10}


def _norm(s: Any) -> str:
    """片名归一化：全半角、空白、标点、季号写法统一"""
    s = str(s or '')
    if not s:
        return ''
    s = s.replace('：', ':').replace('，', ',').replace('·', '.').replace('（', '(').replace('）', ')')
    s = re.sub(r'\s+', '', s).lower()
    s = re.sub(r'第([一二两三四五六七八九十]+)季', lambda m: '第' + str(_CN_NUM.get(m.group(1), m.group(1))) + '季', s)
    s = re.sub(r'season(\d+)', lambda m: '第' + m.group(1) + '季', s)
    return s.strip()


def _to_magnet(cell_value: Any, target: Optional[str]) -> str:
    """从单元格文字/超链接中还原合法磁力链接；无磁力返回空串"""
    t = (target or '').strip()
    if t.startswith('magnet:'):
        return t
    if '?' in t and ('magnet' in t or 'xt=urn:btih' in t):
        return 'magnet:?' + t.split('?', 1)[1]
    v = str(cell_value or '').strip()
    if v.startswith('magnet:?') and 'xt=urn:btih' in v:
        return v
    return ''


def _clean_url(target: Optional[str]) -> str:
    t = (target or '').strip()
    if not t or t.endswith('平台无/') or '平台无' in t:
        return ''
    return t


def _size_of(desc: str) -> str:
    m = _SIZE_RE.search(desc or '')
    if not m:
        return ''
    num, unit = m.group(1), m.group(2).upper()
    if unit == 'G':
        unit = 'GB'
    return f'{num}{unit}'


def _col_index(header: List[Any], keys: tuple) -> Optional[int]:
    for idx, h in enumerate(header):
        if any(k in str(h) for k in keys):
            return idx
    return None


def _load_rows() -> List[Dict[str, Any]]:
    """解析整本工作簿；失败返回空列表"""
    if not os.path.exists(DATA_FILE):
        return []
    try:
        wb = openpyxl.load_workbook(DATA_FILE, data_only=True)
    except Exception:
        return []
    rows: List[Dict[str, Any]] = []
    for ws in wb.worksheets:
        if ws.title in _SKIP_SHEETS:
            continue
        header = [c.value for c in ws[1]]
        name_idx = _col_index(header, _NAME_KEYS)
        if name_idx is None:
            continue
        desc_idx = _col_index(header, _DESC_KEYS)
        link_idx = _col_index(header, _LINK_KEYS)
        mag_idx = _col_index(header, _MAGNET_KEYS)
        year_idx = _col_index(header, ('年份',))
        for rno, row in enumerate(ws.iter_rows(min_row=2), start=2):
            name = str(row[name_idx].value or '').strip()
            if not name or name in ('网盘资源2', '网盘资源3', '磁力链接'):
                continue
            desc = str(row[desc_idx].value or '').strip() if desc_idx is not None else ''
            link115 = _clean_url(row[link_idx].hyperlink.target if link_idx is not None and row[link_idx].hyperlink else '')
            magnet = _to_magnet(row[mag_idx].value if mag_idx is not None else '',
                                row[mag_idx].hyperlink.target if mag_idx is not None and row[mag_idx].hyperlink else None)
            year = ''
            if year_idx is not None and row[year_idx].value is not None:
                year = str(row[year_idx].value).strip()
                if year.endswith('.0'):
                    year = year[:-2]
            rows.append({
                'tid': f'{ws.title}-{rno}',
                'name': name,
                'desc': desc,
                'size': _size_of(desc),
                'year': year,
                'link115': link115,
                'magnet': magnet,
                'sheet': ws.title,
                'norm': _norm(name),
            })
    return rows


def _get_rows() -> List[Dict[str, Any]]:
    """按文件 mtime 缓存；文件被替换后自动重新解析"""
    try:
        mtime = os.path.getmtime(DATA_FILE)
    except OSError:
        return []
    with _cache_lock:
        if _cache['mtime'] != mtime:
            _cache['rows'] = _load_rows()
            _cache['mtime'] = mtime
        return _cache['rows']


def is_available() -> bool:
    return os.path.exists(DATA_FILE)


def get_status() -> Dict[str, Any]:
    rows = _get_rows()
    return {'available': is_available(), 'file': DATA_FILE, 'rows': len(rows)}


def search(keyword: str, limit: int = 80) -> Dict[str, Any]:
    """按片名搜索资源库，返回与 /baidu/search 一致的结构"""
    q = _norm(keyword)
    if not q:
        return {'results': [], 'total_count': 0, 'source': 'grab4k'}
    scored: List[Tuple[int, Dict[str, Any]]] = []
    for r in _get_rows():
        n = r['norm']
        if not n:
            continue
        if n == q:
            score = 3
        elif n.startswith(q):
            score = 2
        elif q in n:
            score = 1
        else:
            continue
        scored.append((score, r))
    scored.sort(key=lambda x: (-x[0], -len(x[1]['name'])))
    results = []
    for _score, r in scored[:limit]:
        title = r['name'] + (' ' + r['desc'] if r['desc'] else '')
        results.append({
            'tid': r['tid'],
            'title': title,
            'name': r['name'],
            'year': r['year'],
            'size': r['size'],
            'magnet': r['magnet'],
            'link115': r['link115'],
            'forum': r['sheet'] + ((' · ' + r['year']) if r['year'] else ''),
            'source': 'grab4k',
        })
    return {'results': results, 'total_count': len(scored), 'source': 'grab4k'}
