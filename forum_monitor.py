"""全论坛监控爬取模块

功能：
- 全量拉取：首次手动触发，遍历所有板块所有页面
- 增量监控：定时任务，只爬新帖（板块按最新回帖排序，整页都已爬过则停止）
- 保存帖子标题 + 种子文件（不转磁力链接）
- 限流：page_delay / thread_delay / max_pages_per_run / concurrent_threads
- 存储：SQLite 存帖子元数据 + 断点续传进度 + 监控日志；种子文件存磁盘
"""
import os
import re
import json
import time
import uuid
import sqlite3
import threading
import logging
from contextlib import contextmanager
from datetime import datetime
from zoneinfo import ZoneInfo
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Any, Dict, List, Optional, Tuple

import baidu_forum

logger = logging.getLogger('115transfer')

# ==================== 路径与常量 ====================
_DATA_DIR: str = os.environ.get('DATA_DIR', os.path.dirname(os.path.abspath(__file__)))
_DB_FILE: str = os.path.join(_DATA_DIR, 'forum_monitor.db')
_SEED_DIR: str = os.path.join(_DATA_DIR, 'forum_seeds')
_CONFIG_KEY: str = 'monitor'
_BJ_TZ = ZoneInfo("Asia/Shanghai")

# 主任务锁：全量拉取 / 二次拉取互斥（耗时大任务）
_crawl_lock: threading.Lock = threading.Lock()
# 增量监控锁：独立于主任务，可与全量拉取并发，但自身不可重入
_incremental_lock: threading.Lock = threading.Lock()
# 兼容旧引用（部分代码仍用 _monitor_lock 名称）
_monitor_lock = _crawl_lock

# 主任务运行状态（全量/二次拉取，内存中，UI 查询用）
_monitor_status: Dict[str, Any] = {
    'running': False,
    'mode': '',            # 'full' / 'recheck'
    'started_at': '',
    'current_forum': '',
    'current_page': 0,
    'total_pages': 0,      # 当前板块总页数（用于计算预计用时）
    'forum_started_at': '',  # 当前板块开始爬取时间（ETA 用，多板块任务隔离计时）
    'planned_pages': 0,    # 本次计划爬取页数（增量模式用 max_pages，全量用 total_pages）
    'threads_found': 0,
    'threads_new': 0,
    'seeds_downloaded': 0,
    'message': '',
}

# 增量监控独立状态（与主任务并发运行，一直在线）
_incremental_status: Dict[str, Any] = {
    'running': False,
    'mode': 'incremental',
    'started_at': '',
    'current_forum': '',
    'current_page': 0,
    'total_pages': 0,
    'forum_started_at': '',
    'planned_pages': 0,
    'threads_found': 0,
    'threads_new': 0,
    'seeds_downloaded': 0,
    'message': '',
}

# ==================== 正则：板块发现 + 帖子列表解析 ====================
# Discuz X3.4 板块链接：forum.php?mod=forumdisplay&fid=12
_FORUM_LINK_RE = re.compile(
    r'forum\.php\?mod=forumdisplay&(?:amp;)?fid=(\d+)[^"]*"[^>]*>([^<]+)'
)
# 帖子标题链接：本论坛用自定义模板，标题链接是伪静态格式 {tid}_11.html
# <a href="361832_11.html" title="电影标题..."  style="...">电影标题...</a>
_THREAD_TITLE_RE = re.compile(
    r'<a\s+href="(\d+)_\d+\.html"\s+title="([^"]+)"'
)
# 兼容标准 Discuz 模板：class="s xst"
_THREAD_TITLE_STD_RE = re.compile(
    r'href="forum\.php\?mod=viewthread&(?:amp;)?tid=(\d+)[^"]*"[^>]*class="s xst"[^>]*>([^<]+)</a>'
)
# 现行模板：标题链接为 forum.php?mod=viewthread&tid=N，标题取 <a> 的 title 属性
# <a href="forum.php?mod=viewthread&amp;tid=367490" title="电影标题..."  style="...">
_THREAD_TITLE_TID_RE = re.compile(
    r'<a\s+[^>]*?href="forum\.php\?mod=viewthread&(?:amp;)?tid=(\d+)"[^>]*?\btitle="([^"]+)"'
)
# 帖子作者：<a class="user-name">作者名</a> 或 <cite><a>作者名</a></cite>
_THREAD_AUTHOR_RE = re.compile(r'<a[^>]*class="user-name"[^>]*>([^<]+)</a>')
# 帖子日期：<abbr class="timeago"><span title="2026-7-23 00:17">...</span></abbr> 或 <em>日期</em>
_THREAD_DATE_RE = re.compile(r'<abbr[^>]*class="timeago"[^>]*><span\s+title="([^"]+)"')
# 分页：尾页页码（Discuz 标准分页）
_TOTAL_PAGES_RE = re.compile(r'class="pg"[^>]*>.*?>(\d+)\s*</a>\s*<a[^>]*class="nxt"', re.DOTALL)
# 分页：class="last" 链接中的页码（自定义模板：<a ... class="last">... 9099</a>）
_LAST_PAGE_RE = re.compile(r'class="last"[^>]*>\s*(?:\.\.\.\s*)?(\d+)\s*</a>')
# 分页：伪静态分页链接 forum-44-2.html
_TOTAL_PAGES_RE2 = re.compile(r'href="forum-\d+-(\d+)\.html"')
# 分页：带 filter 的分页链接 ?mod=forumdisplay&fid=44&...&page=N（兼容 &amp; HTML 转义）
_PAGE_NUM_RE = re.compile(r'(?:&|&amp;)page=(\d+)')
# 分类筛选链接：filter=sortid&sortid=N（兼容 &amp; 转义），链接文本即分类名
_SORTID_LINK_RE = re.compile(
    r'filter=sortid&(?:amp;)?sortid=(\d+)[^>]*>\s*(?:<[^>]+>\s*)*([^<]*?)\s*<'
)


def _now_iso() -> str:
    """当前北京时间 ISO 格式字符串"""
    return datetime.now(_BJ_TZ).isoformat()


# ==================== SQLite 初始化 ====================

def _get_db() -> sqlite3.Connection:
    """获取 SQLite 连接（WAL 模式提升并发读写）

    注意：调用方必须负责关闭连接。推荐使用 `with _db_ctx() as conn:` 模式。
    """
    os.makedirs(os.path.dirname(_DB_FILE), exist_ok=True)
    conn = sqlite3.connect(_DB_FILE, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute('PRAGMA journal_mode=WAL')
    conn.execute('PRAGMA synchronous=NORMAL')
    return conn


@contextmanager
def _db_ctx() -> Any:
    """SQLite 连接上下文管理器：退出时自动 commit/rollback 并关闭连接

    解决 sqlite3.Connection 的 with 语法只 commit 不 close 的泄漏问题。
    """
    conn = _get_db()
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def _init_db() -> None:
    """初始化表结构"""
    with _db_ctx() as conn:
        conn.executescript('''
            CREATE TABLE IF NOT EXISTS threads (
                tid TEXT PRIMARY KEY,
                title TEXT NOT NULL,
                fid TEXT,
                forum_name TEXT,
                author TEXT,
                post_date TEXT,
                fetched_at TEXT NOT NULL,
                seed_count INTEGER DEFAULT 0,
                seed_paths TEXT,
                magnet_links TEXT
            );
            CREATE INDEX IF NOT EXISTS idx_threads_fid ON threads(fid);
            CREATE INDEX IF NOT EXISTS idx_threads_fetched ON threads(fetched_at);
            CREATE INDEX IF NOT EXISTS idx_threads_title ON threads(title);

            CREATE TABLE IF NOT EXISTS crawl_progress (
                fid TEXT,
                forum_name TEXT,
                last_page INTEGER DEFAULT 0,
                last_tid TEXT,
                last_crawl_at TEXT,
                total_pages INTEGER,
                mode TEXT,
                sortid TEXT NOT NULL DEFAULT '',
                PRIMARY KEY (fid, sortid, mode)
            );

            CREATE TABLE IF NOT EXISTS monitor_log (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                run_id TEXT,
                started_at TEXT,
                finished_at TEXT,
                mode TEXT,
                fid TEXT,
                forum_name TEXT,
                pages_crawled INTEGER,
                threads_found INTEGER,
                threads_new INTEGER,
                seeds_downloaded INTEGER,
                status TEXT,
                message TEXT
            );
        ''')
        # 迁移旧表 crawl_progress：统一重建为复合主键 (fid, sortid, mode)
        # - 最旧版本主键为单 fid，增量和全量共用一行，断点续传被污染
        # - 旧版主键 (fid, mode)，无 sortid 列：历史上板块列表带 filter=sortid&sortid=1
        #   过滤，页码基于"仅分类1"视图；新版按分类拆分爬取单元，历史进度归入 sortid='1'
        #   （sortid='' 表示无过滤视图，与历史行隔离，避免页码错位导致漏帖）
        try:
            cols = conn.execute("PRAGMA table_info(crawl_progress)").fetchall()
            col_names = [c['name'] for c in cols]
            pk_names = sorted(c['name'] for c in cols if c['pk'] > 0)
            if 'sortid' not in col_names or pk_names != ['fid', 'mode', 'sortid']:
                logger.info('[论坛监控] 迁移 crawl_progress 表：重建为复合主键(fid, sortid, mode)')
                conn.executescript('''
                    ALTER TABLE crawl_progress RENAME TO crawl_progress_old;
                    CREATE TABLE crawl_progress (
                        fid TEXT,
                        forum_name TEXT,
                        last_page INTEGER DEFAULT 0,
                        last_tid TEXT,
                        last_crawl_at TEXT,
                        total_pages INTEGER,
                        mode TEXT,
                        sortid TEXT NOT NULL DEFAULT '',
                        PRIMARY KEY (fid, sortid, mode)
                    );
                    INSERT OR IGNORE INTO crawl_progress
                        (fid, forum_name, last_page, last_tid, last_crawl_at, total_pages, mode, sortid)
                    SELECT fid, forum_name, last_page, last_tid, last_crawl_at, total_pages, mode, '1'
                    FROM crawl_progress_old;
                    DROP TABLE crawl_progress_old;
                ''')
                logger.info('[论坛监控] crawl_progress 迁移完成（历史进度归入 sortid=1）')
        except Exception as e:
            logger.warning(f'[论坛监控] crawl_progress 迁移检查失败（可忽略）: {e}')

        # 迁移 threads 表：新增 magnet_links 字段（JSON 数组，存每个种子的磁力链接）
        # 旧表无此字段，需 ALTER TABLE 添加；新表建表时已包含则跳过
        try:
            cols = conn.execute("PRAGMA table_info(threads)").fetchall()
            col_names = [c['name'] for c in cols]
            if 'magnet_links' not in col_names:
                logger.info('[论坛监控] 迁移 threads 表：新增 magnet_links 字段')
                conn.execute('ALTER TABLE threads ADD COLUMN magnet_links TEXT')
                logger.info('[论坛监控] threads 表迁移完成')
        except Exception as e:
            logger.warning(f'[论坛监控] threads 迁移检查失败（可忽略）: {e}')


# ==================== 配置读写（复用 baidu_forum 配置文件） ====================

def get_monitor_config() -> Dict[str, Any]:
    """读取监控配置（从 baidu_forum_config.json 的 monitor 节点）

    默认值为保守限流参数。
    """
    cfg = baidu_forum.load_config()
    m = cfg.get(_CONFIG_KEY, {}) or {}
    return {
        'enabled': bool(m.get('enabled', False)),
        'cron': m.get('cron', '0 4 * * *'),
        'page_delay': float(m.get('page_delay', 5)),
        'thread_delay': float(m.get('thread_delay', 3)),
        'max_pages_per_run': int(m.get('max_pages_per_run', 200)),
        'concurrent_threads': int(m.get('concurrent_threads', 1)),
        'last_full_crawl_at': m.get('last_full_crawl_at', ''),
        'last_incremental_at': m.get('last_incremental_at', ''),
    }


def save_monitor_config(monitor_cfg: Dict[str, Any]) -> None:
    """事务性保存监控配置"""
    def _mutator(cfg: Dict[str, Any]) -> None:
        cfg[_CONFIG_KEY] = monitor_cfg
    baidu_forum.update_config(_mutator)


# ==================== 登录态检测 ====================

# 登录页特征：title 包含"用户登录页面"，或页面含 member.php?mod=logging
_LOGIN_TITLE_RE = re.compile(r'<title>[^<]*用户登录页面', re.IGNORECASE)
_LOGIN_URL_RE = re.compile(r'member\.php\?mod=logging', re.IGNORECASE)


def _is_login_page(html: str) -> bool:
    """检测 HTML 是否为论坛登录页（session 失效时服务器返回登录页）

    多重特征避免误判：
    - <title>用户登录页面</title> 是最可靠特征
    - member.php?mod=logging 是 Discuz 登录跳转特征
    """
    if not html:
        return False
    if _LOGIN_TITLE_RE.search(html):
        return True
    # mod=logging 特征需配合 discuz_uid='0' 才判定，避免误判正常帖子中的链接
    if _LOGIN_URL_RE.search(html) and "discuz_uid = '0'" in html:
        return True
    return False


def _relogin_with_notice(task_label: str) -> Any:
    """重置 session 并重新登录，推送微信通知

    Args:
        task_label: 任务标签（用于微信通知）

    Returns:
        新的 session 对象

    Raises:
        Exception: 重新登录失败时抛出
    """
    logger.warning(f'[论坛监控] {task_label} 检测到登录态失效，正在重新登录')
    _push_wechat_notice(task_label, '登录失效', '论坛 session 过期，正在重新登录...')
    baidu_forum._reset_session()
    s = baidu_forum._get_session()  # 会自动用 username/password 重新登录
    logger.info(f'[论坛监控] {task_label} 重新登录成功，继续爬取')
    _push_wechat_notice(task_label, '重新登录成功', '已恢复登录态，继续爬取')
    return s


# ==================== 板块发现 ====================

# 子版块链接正则：Discuz 子版块在 forumdisplay 页面里以 forum.php?mod=forumdisplay&fid=XX 出现
# 也可能出现在 <a href="forum-XX-1.html"> 伪静态格式
_SUBFORUM_LINK_RE = re.compile(
    r'href="forum\.php\?mod=forumdisplay&(?:amp;)?fid=(\d+)[^"]*"[^>]*>([^<]+)'
)
_SUBFORUM_STATIC_RE = re.compile(
    r'href="forum-(\d+)-\d+\.html"[^>]*>([^<]+)'
)
# Discuz 子版块区域标记（子版块列表通常在 <div class="bn"> 或 <table class="dt"> 里）
_SUBFORUM_AREA_RE = re.compile(
    r'(?:子版块|subforum|<div[^>]*class="bn")', re.IGNORECASE
)


def discover_forums() -> List[Dict[str, str]]:
    """发现论坛所有板块（递归发现子版块）

    流程：
      1. 抓论坛首页 → 发现顶级版块
      2. 对每个顶级版块，访问其 forumdisplay 页面 → 发现子版块
      3. 递归到子版块的子版块（最多 3 层防止死循环）

    Returns:
        [{'fid': '12', 'name': '电影区', 'parent': '', 'depth': 0}, ...]
    """
    s = baidu_forum._get_session()
    r = s.get(baidu_forum.BASE + 'forum.php', timeout=(10, 30))
    r.encoding = 'gbk'
    logger.info(f'[论坛监控] 首页响应: HTTP {r.status_code}, 长度={len(r.text)}')

    forums: List[Dict[str, str]] = []
    seen: set = set()

    # 1. 首页发现顶级版块
    for m in _FORUM_LINK_RE.finditer(r.text):
        fid = m.group(1)
        name = baidu_forum._strip_html(m.group(2)).strip()
        if fid in seen or not name:
            continue
        seen.add(fid)
        forums.append({'fid': fid, 'name': name, 'parent': '', 'depth': 0})

    # 伪静态格式兜底
    if not forums:
        logger.info('[论坛监控] 标准板块链接未匹配，尝试伪静态格式')
        for m in re.finditer(r'href="forum-(\d+)-\d+\.html"[^>]*>([^<]+)', r.text):
            fid = m.group(1)
            name = baidu_forum._strip_html(m.group(2)).strip()
            if fid in seen or not name:
                continue
            seen.add(fid)
            forums.append({'fid': fid, 'name': name, 'parent': '', 'depth': 0})

    if not forums:
        snippet = r.text[:3000] if len(r.text) > 3000 else r.text
        logger.warning(f'[论坛监控] 首页未匹配到板块链接，HTML片段:\n{snippet}')
        logger.info('[论坛监控] 回退到默认板块 fid=44')
        forums = [{'fid': '44', 'name': '电影区', 'parent': '', 'depth': 0}]
        seen.add('44')

    # 2. 递归发现子版块
    _discover_subforums_recursive(s, forums, seen, max_depth=3)

    # 打印完整板块树
    logger.info(f'[论坛监控] 共发现 {len(forums)} 个板块（含子版块）:')
    for f in forums:
        indent = '  ' * f.get('depth', 0)
        logger.info(f'[论坛监控]   {indent}fid={f["fid"]} {f["name"]}'
                     + (f' (父: {f["parent"]})' if f.get('parent') else ''))

    return forums


def _discover_subforums_recursive(s, forums: list, seen: set,
                                   parent_fid: str = '', current_depth: int = 1,
                                   max_depth: int = 3) -> None:
    """递归发现子版块

    访问每个版块的 forumdisplay 页面，查找子版块链接。
    最多递归 max_depth 层防止死循环。
    """
    if current_depth > max_depth:
        return

    # 找出当前层需要扫描的版块（刚加入的、还没扫描子版块的）
    if parent_fid:
        # 只扫描指定的父版块
        to_scan = [f for f in forums if f['fid'] == parent_fid and f.get('depth', 0) == current_depth - 1]
    else:
        # 首次调用：扫描所有顶级版块
        to_scan = [f for f in forums if f.get('depth', 0) == 0]

    for parent in to_scan:
        try:
            url = baidu_forum.BASE + f'forum.php?mod=forumdisplay&fid={parent["fid"]}'
            r = s.get(url, timeout=(10, 20))
            r.encoding = 'gbk'
            if r.status_code != 200:
                continue

            # 检查页面是否包含子版块区域
            has_subforum = bool(_SUBFORUM_AREA_RE.search(r.text))

            # 用标准正则找子版块
            sub_found = False
            for m in _SUBFORUM_LINK_RE.finditer(r.text):
                fid = m.group(1)
                name = baidu_forum._strip_html(m.group(2)).strip()
                if fid in seen or not name or fid == parent['fid']:
                    continue
                # 避免把帖子链接里的 fid 误判为子版块：检查是否在子版块区域附近
                # 简化处理：只要 fid 不在已发现列表里且名字不像帖子标题就加入
                if len(name) > 30:  # 版块名通常短，帖子标题长
                    continue
                seen.add(fid)
                forums.append({
                    'fid': fid, 'name': name,
                    'parent': parent['fid'], 'depth': current_depth,
                })
                sub_found = True

            # 伪静态格式兜底
            if not sub_found:
                for m in _SUBFORUM_STATIC_RE.finditer(r.text):
                    fid = m.group(1)
                    name = baidu_forum._strip_html(m.group(2)).strip()
                    if fid in seen or not name or fid == parent['fid']:
                        continue
                    if len(name) > 30:
                        continue
                    seen.add(fid)
                    forums.append({
                        'fid': fid, 'name': name,
                        'parent': parent['fid'], 'depth': current_depth,
                    })
                    sub_found = True

            if sub_found:
                logger.info(f'[论坛监控] 版块 fid={parent["fid"]} ({parent["name"]}) 下发现子版块')

            # 递归扫描子版块的子版块
            new_subs = [f for f in forums if f.get('parent') == parent['fid']]
            for sub in new_subs:
                _discover_subforums_recursive(s, forums, seen,
                                               parent_fid=sub['fid'],
                                               current_depth=current_depth + 1,
                                               max_depth=max_depth)

        except Exception as e:
            logger.debug(f'[论坛监控] 扫描版块 fid={parent["fid"]} 子版块失败: {e}')
            continue


# ==================== 板块帖子列表解析 ====================

def parse_forum_page(html: str, fid: str, forum_name: str) -> Tuple[List[Dict[str, str]], int]:
    """解析板块单页 HTML

    支持两种模板：
    1. 本论坛自定义模板：标题链接是伪静态 {tid}_11.html + title 属性
    2. 标准 Discuz 模板：class="s xst"

    Returns:
        (threads, total_pages)
        threads: [{'tid', 'title', 'fid', 'forum_name', 'author', 'post_date'}, ...]
    """
    threads: List[Dict[str, str]] = []
    seen: set = set()

    # 先尝试现行模板（viewthread&tid + title 属性），再回退旧自定义模板（{tid}_11.html），
    # 最后回退标准 Discuz（class="s xst"）
    matches = (list(_THREAD_TITLE_TID_RE.finditer(html))
               or list(_THREAD_TITLE_RE.finditer(html)))
    if not matches:
        # 兼容标准 Discuz：class="s xst" 格式
        for m in _THREAD_TITLE_STD_RE.finditer(html):
            tid = m.group(1)
            if tid in seen:
                continue
            title = baidu_forum._strip_html(m.group(2)).strip()
            if not title:
                continue
            start = max(0, m.start() - 500)
            end = min(len(html), m.end() + 1500)
            ctx = html[start:end]
            author = ''
            author_m = _THREAD_AUTHOR_RE.search(ctx)
            if author_m:
                author = baidu_forum._strip_html(author_m.group(1)).strip()
            post_date = ''
            date_m = _THREAD_DATE_RE.search(ctx)
            if date_m:
                post_date = baidu_forum._strip_html(date_m.group(1)).strip()
            seen.add(tid)
            threads.append({
                'tid': tid, 'title': title, 'fid': fid,
                'forum_name': forum_name, 'author': author, 'post_date': post_date,
            })
    else:
        # 自定义模板：标题链接伪静态格式，作者和日期在后续兄弟节点
        for m in matches:
            tid = m.group(1)
            if tid in seen:
                continue
            title = m.group(2).strip()
            if not title:
                continue
            # 在标题位置之后取一段上下文，提取作者和日期
            start = max(0, m.start() - 200)
            end = min(len(html), m.end() + 1500)
            ctx = html[start:end]
            author = ''
            author_m = _THREAD_AUTHOR_RE.search(ctx)
            if author_m:
                author = baidu_forum._strip_html(author_m.group(1)).strip()
            post_date = ''
            date_m = _THREAD_DATE_RE.search(ctx)
            if date_m:
                post_date = baidu_forum._strip_html(date_m.group(1)).strip()
            seen.add(tid)
            threads.append({
                'tid': tid, 'title': title, 'fid': fid,
                'forum_name': forum_name, 'author': author, 'post_date': post_date,
            })

    # 总页数：优先从 class="last" 链接提取（最准确）
    total_pages = 1
    lp_m = _LAST_PAGE_RE.search(html)
    if lp_m:
        try:
            total_pages = int(lp_m.group(1))
        except ValueError:
            pass
    if total_pages == 1:
        tp_m = _TOTAL_PAGES_RE.search(html)
        if tp_m:
            try:
                total_pages = int(tp_m.group(1))
            except ValueError:
                pass
    if total_pages == 1:
        # 回退：从所有分页链接中取最大页码
        page_nums = []
        for pm in _TOTAL_PAGES_RE2.finditer(html):
            try:
                page_nums.append(int(pm.group(1)))
            except ValueError:
                pass
        for pm in _PAGE_NUM_RE.finditer(html):
            try:
                page_nums.append(int(pm.group(1)))
            except ValueError:
                pass
        if page_nums:
            total_pages = max(page_nums)
    return threads, total_pages


# ==================== 分类发现（板块爬取单元） ====================

def _discover_crawl_units(fid: str, forum_name: str) -> List[Dict[str, str]]:
    """探测板块的爬取单元（无过滤视图 or 逐分类）

    Discuz 板块页支持 filter=sortid&sortid=N 按分类筛选。
    旧版硬编码 sortid=1，导致其他分类（及未分类）的帖子永远爬不到。

    策略：
      1. 先试无过滤视图（覆盖所有分类+未分类帖子），能解析到帖子则直接用
      2. 无过滤视图解析不到帖子时，从页面提取所有分类筛选链接，逐个分类爬
      3. 都失败则回退 sortid=1（历史行为，保证不倒退）

    Returns:
        [{'fid', 'sortid', 'label'}] — sortid 为空串表示无过滤视图
    """
    s = baidu_forum._get_session()
    try:
        r = s.get(baidu_forum.BASE + f'forum.php?mod=forumdisplay&fid={fid}', timeout=(10, 30))
        r.encoding = 'gbk'
    except Exception as e:
        logger.warning(f'[论坛监控] {forum_name}(fid={fid}) 探测无过滤视图失败，回退sortid=1: {e}')
        return [{'fid': fid, 'sortid': '1', 'label': forum_name}]

    threads, _ = parse_forum_page(r.text, fid, forum_name)
    if threads:
        logger.info(f'[论坛监控] {forum_name}(fid={fid}) 无过滤视图可解析{len(threads)}帖，'
                    f'覆盖全部分类（含未分类）')
        return [{'fid': fid, 'sortid': '', 'label': forum_name}]

    # 无过滤视图无帖子：提取页面上所有分类筛选链接
    units: List[Dict[str, str]] = []
    seen: set = set()
    for m in _SORTID_LINK_RE.finditer(r.text):
        sid = m.group(1)
        if sid in seen:
            continue
        seen.add(sid)
        name = baidu_forum._strip_html(m.group(2)).strip()
        label = f'{forum_name}·{name}' if name else f'{forum_name}·分类{sid}'
        units.append({'fid': fid, 'sortid': sid, 'label': label})
    if units:
        logger.info(f'[论坛监控] {forum_name}(fid={fid}) 无过滤视图无帖子，'
                    f'按分类爬取：{[u["label"] for u in units]}')
        return units

    logger.warning(f'[论坛监控] {forum_name}(fid={fid}) 未发现分类链接，回退sortid=1')
    return [{'fid': fid, 'sortid': '1', 'label': forum_name}]


# ==================== 种子文件下载与保存 ====================

# 单个分片子目录的最大种子文件数：大板块（如 fid=44 有 27 万+种子）按
# p01/p02/... 子目录分片存放，避免单目录文件过多导致性能下降
_SEED_MAX_PER_DIR = 10000
# 分片子目录名：p + 编号（p01、p02、...）
_SEED_BUCKET_RE = re.compile(r'^p(\d+)$')
# 分片保存锁：保证多线程爬取时「选目录→写入」原子，防止并发写超出上限
_seed_save_lock = threading.Lock()


def _seed_bucket_dirs(forum_dir: str) -> List[str]:
    """返回板块目录下已存在的分片子目录名（按编号升序），无则返回 []"""
    if not os.path.isdir(forum_dir):
        return []
    items = []
    for name in os.listdir(forum_dir):
        m = _SEED_BUCKET_RE.match(name)
        if m and os.path.isdir(os.path.join(forum_dir, name)):
            items.append((int(m.group(1)), name))
    return [name for _, name in sorted(items)]


def _save_seed_file(content: bytes, fid: str, tid: str, aid: str) -> str:
    """保存种子文件到磁盘

    已分片的板块（存在 pNN 子目录）：新种子写入最后一个未满的子目录，
    满了自动开下一个；未分片的板块维持原样存根目录。
    同名文件已存在时原位覆盖（路径不变），保证重复抓取时数据库引用稳定。
    （存量大批量文件用 split_seeds.py 一次性迁移分片）

    Returns:
        相对路径（相对于 _SEED_DIR），如 '44/p01/12345_67890.torrent'
        （未分片板块为 '44/12345_67890.torrent'）
    """
    # 安全校验：fid/tid/aid 只允许字母数字下划线短横，防止路径遍历
    safe_fid = re.sub(r'[^a-zA-Z0-9_-]', '', fid)
    safe_tid = re.sub(r'[^a-zA-Z0-9_-]', '', tid)
    safe_aid = re.sub(r'[^a-zA-Z0-9_-]', '', aid)
    if not safe_fid or not safe_tid or not safe_aid:
        raise ValueError('无效的文件标识符')
    forum_dir = os.path.join(_SEED_DIR, safe_fid)
    filename = f'{safe_tid}_{safe_aid}.torrent'
    with _seed_save_lock:
        buckets = _seed_bucket_dirs(forum_dir)
        # 同名文件已存在（根目录或任一分片子目录）→ 原位覆盖
        target_dir = None
        for d in [forum_dir] + [os.path.join(forum_dir, b) for b in buckets]:
            if os.path.isfile(os.path.join(d, filename)):
                target_dir = d
                break
        if target_dir is None:
            if buckets:
                # 分片板块：写入最后一个未满子目录，满了开下一个
                target_dir = os.path.join(forum_dir, buckets[-1])
                if len(os.listdir(target_dir)) >= _SEED_MAX_PER_DIR:
                    target_dir = os.path.join(
                        forum_dir, f'p{int(buckets[-1][1:]) + 1:02d}')
            else:
                target_dir = forum_dir
        os.makedirs(target_dir, exist_ok=True)
        filepath = os.path.join(target_dir, filename)
        # 二次校验：确保最终路径未逃出 _SEED_DIR
        if not os.path.abspath(filepath).startswith(os.path.abspath(_SEED_DIR) + os.sep):
            raise ValueError('路径遍历攻击')
        with open(filepath, 'wb') as f:
            f.write(content)
    return os.path.join(safe_fid, os.path.relpath(filepath, forum_dir))


def download_thread_seeds(tid: str, fid: str) -> Tuple[List[str], List[Dict[str, str]]]:
    """下载帖子所有种子文件，并计算磁力链接

    复用 baidu_forum 的附件发现 + 下载逻辑，同步调用 torrent_to_magnet
    计算每个种子的磁力链接。单个附件失败跳过，不影响其他附件。
    同时提取帖子正文里的磁力链接（不通过附件系统的纯文本磁力链接）。

    Returns:
        (seed_paths, magnet_links)
        - seed_paths: 保存的相对路径列表，如 ['12/12345_67890.torrent']
        - magnet_links: 磁力链接信息列表，如 [{'aid', 'magnet', 'name', 'source'}, ...]
    """
    s = baidu_forum._get_session()
    attachments, page_html = baidu_forum._get_thread_attachments_with_session(s, tid)
    saved: List[str] = []
    magnets: List[Dict[str, str]] = []

    # 优先级1：附件种子
    if attachments:
        for att in attachments:
            try:
                content, _ = baidu_forum._download_torrent_with_session(s, att['url'])
                rel_path = _save_seed_file(content, fid, tid, att['aid'])
                saved.append(rel_path)
                try:
                    m = baidu_forum.torrent_to_magnet(content)
                    magnets.append({
                        'aid': att['aid'],
                        'magnet': m['magnet'],
                        'name': m.get('name', ''),
                        'source': 'attachment',
                    })
                except Exception as e:
                    logger.warning(f'[论坛监控] 帖子{tid} 附件{att["aid"]} 磁力链接计算失败: {e}')
            except Exception:
                continue  # 非种子附件或下载失败，跳过

    # 优先级2：帖子正文里的磁力链接（无附件或附件失败时）
    if not magnets:
        text_magnets = baidu_forum._extract_magnets_from_post(page_html)
        for tm in text_magnets:
            magnets.append({
                'aid': '',
                'magnet': tm['magnet'],
                'name': tm.get('name', ''),
                'source': 'post_text',
            })
        if text_magnets:
            logger.info(f'[论坛监控] 帖子{tid} 从正文提取到 {len(text_magnets)} 个磁力链接（无附件）')

    return saved, magnets


def recheck_thread_seeds(tid: str) -> Dict[str, Any]:
    """二次拉取单个帖子的种子

    用于对无种子帖子重新确认是否有种子。重新访问帖子页面发现附件并下载。
    若发现种子则更新数据库记录（seed_count、seed_paths、fetched_at）。

    Returns:
        {'tid': str, 'title': str, 'has_seeds': bool, 'seed_count': int, 'message': str}
    """
    # 查询当前帖子记录
    with _db_ctx() as conn:
        cur = conn.execute('SELECT tid, title, fid, forum_name FROM threads WHERE tid=?', (tid,))
        row = cur.fetchone()
    if not row:
        return {'tid': tid, 'title': '', 'has_seeds': False, 'seed_count': 0, 'message': '帖子不存在'}
    thread = dict(row)

    # 重新下载种子（同时计算磁力链接）
    try:
        seed_paths, magnet_links = download_thread_seeds(tid, thread['fid'] or '')
    except Exception as e:
        logger.error(f'[论坛监控] 二次拉取 {tid} 失败: {e}')
        return {'tid': tid, 'title': thread['title'], 'has_seeds': False, 'seed_count': 0,
                'message': f'下载失败: {e}'}

    # 更新数据库（无论有无种子都更新 fetched_at，记录已二次确认过）
    with _db_ctx() as conn:
        conn.execute('''
            UPDATE threads SET seed_count=?, seed_paths=?, magnet_links=?, fetched_at=?
            WHERE tid=?
        ''', (
            len(seed_paths),
            json.dumps(seed_paths, ensure_ascii=False),
            json.dumps(magnet_links, ensure_ascii=False),
            _now_iso(), tid,
        ))

    has_seeds = len(seed_paths) > 0
    msg = f'发现{len(seed_paths)}个种子' if has_seeds else '仍无种子'
    logger.info(f'[论坛监控] 二次拉取 {tid}({thread["title"][:30]}): {msg}')
    return {
        'tid': tid, 'title': thread['title'],
        'has_seeds': has_seeds, 'seed_count': len(seed_paths), 'message': msg,
    }


# ==================== 存储操作 ====================

def _upsert_thread(thread: Dict[str, str], seed_paths: List[str],
                   magnet_links: Optional[List[Dict[str, str]]] = None) -> bool:
    """插入或更新帖子记录

    Args:
        thread: 帖子元数据
        seed_paths: 种子文件相对路径列表
        magnet_links: 磁力链接信息列表（与 seed_paths 一一对应或为空）

    Returns:
        True 表示新帖（首次插入），False 表示已存在
    """
    magnets_json = json.dumps(magnet_links or [], ensure_ascii=False)
    with _db_ctx() as conn:
        cur = conn.execute('SELECT tid FROM threads WHERE tid=?', (thread['tid'],))
        exists = cur.fetchone() is not None
        conn.execute('''
            INSERT INTO threads (tid, title, fid, forum_name, author, post_date, fetched_at, seed_count, seed_paths, magnet_links)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(tid) DO UPDATE SET
                title=excluded.title,
                fid=excluded.fid,
                forum_name=excluded.forum_name,
                author=excluded.author,
                post_date=excluded.post_date,
                fetched_at=excluded.fetched_at,
                seed_count=excluded.seed_count,
                seed_paths=excluded.seed_paths,
                magnet_links=excluded.magnet_links
        ''', (
            thread['tid'], thread['title'], thread['fid'], thread['forum_name'],
            thread['author'], thread['post_date'], _now_iso(),
            len(seed_paths), json.dumps(seed_paths, ensure_ascii=False),
            magnets_json,
        ))
    return not exists


def _get_known_tids(tids: List[str]) -> set:
    """批量查询已存在的 tid 集合"""
    if not tids:
        return set()
    with _db_ctx() as conn:
        placeholders = ','.join('?' * len(tids))
        cur = conn.execute(f'SELECT tid FROM threads WHERE tid IN ({placeholders})', tids)
        return {row['tid'] for row in cur.fetchall()}


def _update_progress(fid: str, forum_name: str, last_page: int, last_tid: str,
                     total_pages: int, mode: str, sortid: str = '') -> None:
    """更新板块爬取进度（按 fid+sortid+mode 隔离，各分类、全量和增量各自独立）"""
    with _db_ctx() as conn:
        conn.execute('''
            INSERT INTO crawl_progress (fid, forum_name, last_page, last_tid, last_crawl_at, total_pages, mode, sortid)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(fid, sortid, mode) DO UPDATE SET
                forum_name=excluded.forum_name,
                last_page=excluded.last_page,
                last_tid=excluded.last_tid,
                last_crawl_at=excluded.last_crawl_at,
                total_pages=excluded.total_pages
        ''', (fid, forum_name, last_page, last_tid, _now_iso(), total_pages, mode, sortid))


def _get_progress(fid: str, mode: Optional[str] = None,
                  sortid: Optional[str] = None) -> Optional[Dict[str, Any]]:
    """获取板块爬取进度

    Args:
        mode: 指定模式('full'/'incremental')，返回该模式的独立进度；
              None 则返回任意一行（兼容旧调用）。
        sortid: 分类ID。'' 表示无过滤视图；None 表示不限（兼容旧调用）。
    """
    with _db_ctx() as conn:
        where = ['fid=?']
        params: List[Any] = [fid]
        if mode:
            where.append('mode=?')
            params.append(mode)
        if sortid is not None:
            where.append('sortid=?')
            params.append(sortid)
        cur = conn.execute(
            f'SELECT * FROM crawl_progress WHERE {" AND ".join(where)}', params)
        row = cur.fetchone()
        return dict(row) if row else None


def _insert_log(run_id: str, started_at: str, finished_at: str, mode: str,
                fid: str, forum_name: str, pages_crawled: int,
                threads_found: int, threads_new: int,
                seeds_downloaded: int, status: str, message: str) -> None:
    """插入监控日志"""
    with _db_ctx() as conn:
        conn.execute('''
            INSERT INTO monitor_log
                (run_id, started_at, finished_at, mode, fid, forum_name,
                 pages_crawled, threads_found, threads_new, seeds_downloaded, status, message)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ''', (run_id, started_at, finished_at, mode, fid, forum_name,
              pages_crawled, threads_found, threads_new, seeds_downloaded, status, message))


# ==================== 状态管理 ====================

def get_status() -> Dict[str, Any]:
    """获取监控运行状态（主任务 + 增量监控）

    返回主任务状态字段，并附带 'incremental' 子字典表示增量监控状态。
    前端可据此分别渲染两个状态条。
    """
    st = dict(_monitor_status)
    st['incremental'] = dict(_incremental_status)
    return st


def _update_status(**kwargs: Any) -> None:
    _monitor_status.update(kwargs)


def _update_incremental_status(**kwargs: Any) -> None:
    _incremental_status.update(kwargs)


def cancel(target: str = 'main') -> bool:
    """请求取消正在运行的任务（非阻塞，实际停止由爬取循环检测 running 标志）

    Args:
        target: 'main' 取消主任务（全量/二次拉取）；
                'incremental' 取消增量监控；
                'all' 取消所有运行中的任务。
    Returns:
        是否至少取消了一个任务。
    """
    cancelled = False
    if target in ('main', 'all') and _monitor_status.get('running', False):
        _monitor_status['running'] = False
        _monitor_status['message'] = '正在取消...'
        cancelled = True
    if target in ('incremental', 'all') and _incremental_status.get('running', False):
        _incremental_status['running'] = False
        _incremental_status['message'] = '正在取消...'
        cancelled = True
    return cancelled


def build_progress_report() -> str:
    """构建可读的进度报告文本（用于微信推送）

    只在主任务或增量监控运行时生成有意义的报告，否则返回空串。
    """
    _init_db()
    lines: List[str] = []

    # 主任务状态
    mst = _monitor_status
    ist = _incremental_status

    main_running = mst.get('running', False)
    inc_running = ist.get('running', False)

    if not main_running and not inc_running:
        return ''

    # 仪表盘统计数据
    try:
        dash = get_dashboard()
        total = dash.get('total_threads', 0)
        with_seeds = dash.get('threads_with_seeds', 0)
        without_seeds = dash.get('threads_without_seeds', 0)
        total_seeds = dash.get('total_seeds', 0)
        seed_rate = dash.get('seed_rate', 0)
        lines.append(f'【论坛监控进度】')
        lines.append(f'总帖子: {total} | 有种: {with_seeds} | 无种: {without_seeds}')
        lines.append(f'种子文件: {total_seeds} | 覆盖率: {seed_rate}%')
        lines.append('')
    except Exception as e:
        logger.warning(f'[论坛监控] 进度报告-统计失败: {e}')

    # 主任务进度
    if main_running:
        mode = mst.get('mode', '')
        mode_label = {'full': '全量拉取', 'incremental': '增量监控', 'recheck': '二次拉取'}.get(mode, mode)
        cur_page = mst.get('current_page', 0)
        total_pages = mst.get('total_pages', 0) or mst.get('planned_pages', 0) or 0
        started = mst.get('started_at', '')
        msg = mst.get('message', '')

        lines.append(f'【主任务·{mode_label}】')
        if started:
            # 计算已运行时长
            try:
                start_dt = datetime.fromisoformat(started)
                elapsed = (datetime.now(_BJ_TZ) - start_dt).total_seconds()
                h = int(elapsed // 3600)
                m = int((elapsed % 3600) // 60)
                lines.append(f'已运行: {h}小时{m}分钟')
            except Exception:
                pass
        if total_pages > 0:
            pct = round(cur_page / total_pages * 100, 1) if total_pages else 0
            lines.append(f'进度: {cur_page}/{total_pages} ({pct}%)')
            # 预计剩余时间
            try:
                if started and cur_page > 0:
                    start_dt = datetime.fromisoformat(started)
                    elapsed = (datetime.now(_BJ_TZ) - start_dt).total_seconds()
                    if elapsed > 0:
                        avg_per_page = elapsed / cur_page
                        remaining_pages = max(0, total_pages - cur_page)
                        remaining_sec = avg_per_page * remaining_pages
                        rh = int(remaining_sec // 3600)
                        rm = int((remaining_sec % 3600) // 60)
                        lines.append(f'预计剩余: {rh}小时{rm}分钟')
            except Exception:
                pass
        lines.append(f'新帖: {mst.get("threads_new", 0)} | 种子: {mst.get("seeds_downloaded", 0)}')
        if msg:
            lines.append(f'状态: {msg}')
        lines.append('')

    # 增量监控进度
    if inc_running:
        cur_page = ist.get('current_page', 0)
        total_pages = ist.get('total_pages', 0) or ist.get('planned_pages', 0) or 0
        started = ist.get('started_at', '')
        msg = ist.get('message', '')

        lines.append(f'【增量监控】')
        if started:
            try:
                start_dt = datetime.fromisoformat(started)
                elapsed = (datetime.now(_BJ_TZ) - start_dt).total_seconds()
                h = int(elapsed // 3600)
                m = int((elapsed % 3600) // 60)
                lines.append(f'已运行: {h}小时{m}分钟')
            except Exception:
                pass
        if total_pages > 0:
            pct = round(cur_page / total_pages * 100, 1) if total_pages else 0
            lines.append(f'进度: {cur_page}/{total_pages} ({pct}%)')
        lines.append(f'新帖: {ist.get("threads_new", 0)} | 种子: {ist.get("seeds_downloaded", 0)}')
        if msg:
            lines.append(f'状态: {msg}')
        lines.append('')

    lines.append(f'推送时间: {datetime.now(_BJ_TZ).strftime("%Y-%m-%d %H:%M:%S")}')
    return '\n'.join(lines)


def _push_wechat_notice(task_label: str, status: str, message: str,
                        stats: Optional[Dict[str, Any]] = None) -> None:
    """任务结束（完成/取消/异常）时推送微信通知

    延迟导入 wechat_work 避免循环依赖。推送失败只记录日志，不影响主流程。

    Args:
        task_label: 任务标签，如 "全量拉取" / "增量监控" / "二次拉取"
        status: 状态文本，如 "完成" / "已取消" / "异常中断"
        message: 详细消息（异常信息或统计摘要）
        stats: 可选统计字段 {'pages_crawled', 'threads_new', 'seeds_downloaded', ...}
    """
    try:
        # 延迟导入避免循环依赖（wechat_work 不应在模块加载时被引用）
        import wechat_work

        lines: List[str] = [f'【论坛监控·{task_label}】', f'状态: {status}']
        if stats:
            parts: List[str] = []
            if 'pages_crawled' in stats:
                parts.append(f"爬取{stats['pages_crawled']}页")
            if 'threads_found' in stats:
                parts.append(f"发现{stats['threads_found']}帖")
            if 'threads_new' in stats:
                parts.append(f"新增{stats['threads_new']}帖")
            if 'seeds_downloaded' in stats:
                parts.append(f"下载{stats['seeds_downloaded']}种子")
            if 'processed' in stats:
                parts.append(f"处理{stats['processed']}帖")
            if 'found_seeds' in stats:
                parts.append(f"发现有种{stats['found_seeds']}个")
            if parts:
                lines.append(' | '.join(parts))
        if message:
            # 限制消息长度，避免微信消息过长
            lines.append(f'详情: {message[:500]}')
        lines.append(f'时间: {datetime.now(_BJ_TZ).strftime("%Y-%m-%d %H:%M:%S")}')

        text = '\n'.join(lines)
        ok, err = wechat_work.send_wechat_message(text)
        if ok:
            logger.info(f'[论坛监控] 微信通知推送成功（{task_label}-{status}）')
        else:
            logger.warning(f'[论坛监控] 微信通知推送失败: {err}')
    except Exception as e:
        # 推送失败不影响主流程
        logger.warning(f'[论坛监控] 微信通知推送异常: {e}')


# ==================== 核心爬取逻辑 ====================

def _download_seeds_for_thread(thread: Dict[str, str]) -> Tuple[List[str], List[Dict[str, str]]]:
    """下载单个帖子的种子（独立函数，便于线程池调用）

    Returns:
        (seed_paths, magnet_links)，异常时返回 ([], [])
    """
    try:
        return download_thread_seeds(thread['tid'], thread['fid'])
    except Exception:
        return [], []


def crawl_forum(fid: str, forum_name: str, mode: str,
                page_delay: float, thread_delay: float,
                max_pages: int, concurrent_threads: int,
                run_id: str, started_at: str,
                status_ref: Optional[Dict[str, Any]] = None,
                update_fn: Optional[Any] = None,
                sortid: str = '') -> Dict[str, Any]:
    """爬取单个板块（可指定分类）

    Args:
        mode: 'full' 全量 / 'incremental' 增量
        max_pages: 本次最多爬多少页
        concurrent_threads: 每页内新帖种子下载并发数（1=串行）
        status_ref: 状态字典引用（用于检查 running 标志），默认主任务状态
        update_fn: 状态更新回调，默认 _update_status（主任务）
            增量监控传入 _incremental_status / _update_incremental_status，
            使其与主任务状态隔离、可并发运行。
        sortid: 分类ID。空串=无过滤视图（覆盖所有分类）；'1'/'2'/...=按分类筛选。

    Returns:
        {'pages_crawled', 'threads_found', 'threads_new', 'seeds_downloaded', 'message', 'status'}
    """
    if status_ref is None:
        status_ref = _monitor_status
    if update_fn is None:
        update_fn = _update_status

    s = baidu_forum._get_session()
    pages_crawled = 0
    threads_found = 0
    threads_new = 0
    seeds_downloaded = 0
    message = ''
    status = 'success'
    # 重新登录连续失败计数：达到 10 次中断整个任务，避免无限重试
    relogin_fail_count = 0
    _RELOGIN_FAIL_LIMIT = 10

    # 记录当前板块开始时间（ETA 计算，隔离多板块任务的耗时）
    update_fn(forum_started_at=_now_iso())
    # 增量模式：计划爬 max_pages 页；全量模式：计划爬 total_pages 页（解析首页后更新）
    if mode == 'incremental':
        update_fn(planned_pages=max_pages)

    # 断点续传：全量模式下从上次中断的页码继续，而不是每次都从第1页开始
    # 只读 mode='full' 的进度（按 fid+sortid 隔离），不受增量监控的进度污染
    start_page = 1
    if mode == 'full':
        prog = _get_progress(fid, 'full', sortid)
        if prog and prog.get('last_page') and prog.get('total_pages'):
            # 仅当上次未完成时才断点续传（last_page < total_pages）
            # 上次已完成（last_page >= total_pages）则从第1页重新爬取新帖
            if prog['last_page'] < prog['total_pages']:
                start_page = prog['last_page']
                logger.info(f'[论坛监控] {forum_name} 全量断点续传：从第{start_page}页开始（总{prog["total_pages"]}页）')
            else:
                logger.info(f'[论坛监控] {forum_name} 上次全量已完成，从第1页重新爬取新帖')
    page = start_page
    # 全量模式：max_pages 设大值（99999），实际靠 total_pages 自然停止
    # 增量模式：max_pages 解释为"最多爬多少页"（相对数量），从第1页开始
    end_page = max_pages
    actual_end = end_page  # 会在解析首页后用 total_pages 更新
    stop = False
    empty_pages_count = 0  # 连续空页计数，达到阈值才停止
    while page <= end_page and page <= actual_end and not stop:
        # 检查取消标志
        if not status_ref.get('running', False):
            message = '已被取消'
            status = 'cancelled'
            break

        # 列表页URL：sortid 为空串时不加分类过滤（覆盖所有分类+未分类帖子）
        url = baidu_forum.BASE + f'forum.php?mod=forumdisplay&fid={fid}&page={page}'
        if sortid:
            url = baidu_forum.BASE + f'forum.php?mod=forumdisplay&fid={fid}&filter=sortid&sortid={sortid}&page={page}'
        # 请求+解析合并重试：最多6次尝试（1次原始 + 5次重试）
        # 请求异常或解析到0帖都算失败，重试。5次重试后仍0帖才跳过本页。
        threads: List[Dict[str, str]] = []
        total_pages = 1
        max_attempts = 6
        for attempt in range(max_attempts):
            # 每次尝试前检查取消标志
            if not status_ref.get('running', False):
                message = '已被取消'
                status = 'cancelled'
                stop = True
                break
            r = None
            try:
                r = s.get(url, timeout=(10, 30))
                r.encoding = 'gbk'
            except Exception as e:
                logger.warning(f'[论坛监控] {forum_name} 第{page}页第{attempt+1}/{max_attempts}次请求失败: {e}')
                if attempt < max_attempts - 1:
                    time.sleep(5)
                continue
            # 登录态失效检测：服务器返回登录页时重置 session、重新登录并推送微信通知
            if _is_login_page(r.text):
                logger.warning(f'[论坛监控] {forum_name}(fid={fid}) 第{page}页第{attempt+1}/{max_attempts}次响应为登录页，触发重新登录')
                try:
                    s = _relogin_with_notice(f"{forum_name}(fid={fid})")
                    # 重新登录成功，重置连续失败计数
                    relogin_fail_count = 0
                except Exception as e:
                    relogin_fail_count += 1
                    logger.error(f'[论坛监控] {forum_name} 重新登录失败({relogin_fail_count}/{_RELOGIN_FAIL_LIMIT}): {e}')
                    # 连续失败达上限：推送微信通知并中断整个任务
                    if relogin_fail_count >= _RELOGIN_FAIL_LIMIT:
                        message = f'重新登录连续失败{relogin_fail_count}次，任务中断: {e}'
                        status = 'error'
                        stop = True
                        logger.error(f'[论坛监控] {forum_name} {message}')
                        _push_wechat_notice(
                            f"{forum_name}(fid={fid})",
                            '登录失败中断',
                            f'重新登录连续失败{relogin_fail_count}次，任务中断。最后错误: {e}',
                        )
                        break
                    if attempt < max_attempts - 1:
                        time.sleep(5)
                    continue
                # 重新登录成功，重试当前页（不消耗本次 attempt 的解析结果）
                if attempt < max_attempts - 1:
                    time.sleep(2)
                continue
            threads, total_pages = parse_forum_page(r.text, fid, forum_name)
            if total_pages > 0:
                actual_end = min(end_page, total_pages) if mode == 'full' else end_page
                update_fn(total_pages=total_pages)
                if mode == 'full':
                    update_fn(planned_pages=total_pages)
            if threads:
                logger.info(f'[论坛监控] {forum_name} 第{page}页: HTTP {r.status_code}, '
                            f'解析到{len(threads)}帖, 总页数={total_pages}, 爬到第{actual_end}页止')
                break
            # 0帖：记录 HTML 片段帮助诊断，5秒后重试
            snippet = r.text[:1500] if len(r.text) > 1500 else r.text
            logger.warning(f'[论坛监控] {forum_name}(fid={fid}) 第{page}页第{attempt+1}/{max_attempts}次解析到0帖，HTML片段:\n{snippet}')
            if attempt < max_attempts - 1:
                logger.info(f'[论坛监控] {forum_name} 第{page}页5秒后第{attempt+2}次重试')
                time.sleep(5)
        # 被取消则直接退出主循环
        if stop:
            break
        # 6次尝试后仍0帖：跳过本页（不中断任务），连续3页都失败才结束
        if not threads:
            empty_pages_count = empty_pages_count + 1
            logger.error(f'[论坛监控] {forum_name} 第{page}页{max_attempts}次尝试均无帖子，跳过（连续{empty_pages_count}页失败）')
            if empty_pages_count >= 3:
                message = f'连续{empty_pages_count}页{max_attempts}次重试均无帖子，结束'
                break
            page += 1
            time.sleep(page_delay)
            continue
        else:
            empty_pages_count = 0  # 重置连续空页计数

        threads_found += len(threads)

        # 查询本页哪些帖子已存在
        tids_this_page = [t['tid'] for t in threads]
        known = _get_known_tids(tids_this_page)
        new_threads = [t for t in threads if t['tid'] not in known]

        # 增量模式：如果整页都已爬过，说明后面都是更老的旧帖，停止
        if mode == 'incremental' and len(new_threads) == 0 and len(known) > 0:
            message = f'第{page}页全部已爬过，增量结束'
            stop = True
            break

        # 处理新帖：下载种子
        if new_threads:
            if concurrent_threads <= 1:
                # 串行：每个帖子后 sleep thread_delay
                for t in new_threads:
                    if not status_ref.get('running', False):
                        message = '已被取消'
                        status = 'cancelled'
                        stop = True
                        break
                    seed_paths, magnet_links = _download_seeds_for_thread(t)
                    is_new = _upsert_thread(t, seed_paths, magnet_links)
                    if is_new:
                        threads_new += 1
                    seeds_downloaded += len(seed_paths)
                    # 每帖实时更新状态，供前端轮询检测变化
                    update_fn(
                        threads_new=threads_new,
                        seeds_downloaded=seeds_downloaded,
                    )
                    time.sleep(thread_delay)
            else:
                # 并发：用线程池下载本页新帖种子
                with ThreadPoolExecutor(max_workers=concurrent_threads) as pool:
                    future_to_thread = {
                        pool.submit(_download_seeds_for_thread, t): t
                        for t in new_threads
                    }
                    for fut in as_completed(future_to_thread):
                        if not status_ref.get('running', False):
                            message = '已被取消'
                            status = 'cancelled'
                            stop = True
                            break
                        t = future_to_thread[fut]
                        try:
                            seed_paths, magnet_links = fut.result()
                        except Exception:
                            seed_paths, magnet_links = [], []
                        is_new = _upsert_thread(t, seed_paths, magnet_links)
                        if is_new:
                            threads_new += 1
                        seeds_downloaded += len(seed_paths)
                        # 每帖实时更新状态
                        update_fn(
                            threads_new=threads_new,
                            seeds_downloaded=seeds_downloaded,
                        )
                # 并发模式批次间隔
                if not stop and page < actual_end:
                    time.sleep(thread_delay)

        # 更新进度（记录本页第一个帖子 tid，即本页最新的帖子；按 fid+sortid+mode 隔离）
        _update_progress(fid, forum_name, page, threads[0]['tid'], total_pages, mode, sortid)
        update_fn(
            current_forum=forum_name,
            current_page=page,
            threads_found=threads_found,
            threads_new=threads_new,
            seeds_downloaded=seeds_downloaded,
        )

        pages_crawled += 1
        page += 1
        # 页间延迟
        if page <= actual_end and not stop:
            time.sleep(page_delay)

    if not message:
        message = f'完成：爬取{pages_crawled}页，发现{threads_found}帖，新增{threads_new}帖'

    # 写日志
    _insert_log(run_id, started_at, _now_iso(), mode, fid, forum_name,
                pages_crawled, threads_found, threads_new, seeds_downloaded,
                status, message)

    return {
        'pages_crawled': pages_crawled,
        'threads_found': threads_found,
        'threads_new': threads_new,
        'seeds_downloaded': seeds_downloaded,
        'message': message,
        'status': status,
    }


def run_full_crawl() -> Dict[str, Any]:
    """全量拉取所有板块（首次使用）

    遍历所有板块的所有页面（受 max_pages_per_run 限制），
    已存在的帖子跳过种子下载，只下载新帖种子。
    """
    run_id = str(uuid.uuid4())[:8]
    started_at = _now_iso()

    if not _monitor_lock.acquire(blocking=False):
        return {'success': False, 'message': '已有监控任务在运行'}

    try:
        _init_db()
        cfg = get_monitor_config()
        _monitor_status.update({
            'running': True, 'mode': 'full', 'started_at': started_at,
            'current_forum': '', 'current_page': 0, 'total_pages': 0,
            'forum_started_at': '', 'planned_pages': 0,
            'threads_found': 0, 'threads_new': 0, 'seeds_downloaded': 0,
            'message': '正在发现板块...'
        })
        logger.info('[论坛监控] 全量拉取开始')

        forums = discover_forums()
        if not forums:
            _monitor_status.update({'running': False, 'message': '未发现任何板块'})
            logger.warning('[论坛监控] 全量拉取失败：未发现任何板块')
            return {'success': False, 'message': '未发现任何板块，请检查论坛登录状态'}

        total_new = 0
        total_seeds = 0
        forum_results: List[Dict[str, Any]] = []
        for forum in forums:
            if not _monitor_status.get('running', False):
                _monitor_status['message'] = '已取消'
                break
            # 探测爬取单元：无过滤视图（覆盖全部分类）或逐分类爬取
            units = _discover_crawl_units(forum['fid'], forum['name'])
            for unit in units:
                if not _monitor_status.get('running', False):
                    _monitor_status['message'] = '已取消'
                    break
                logger.info(f'[论坛监控] 开始爬取: {unit["label"]}'
                            f'(fid={forum["fid"]}, 分类={unit["sortid"] or "无过滤"})')
                # 全量模式：max_pages 设为 99999 表示爬到论坛最后一页（受 total_pages 自然限制）
                # 不再受配置的 max_pages_per_run 限制，否则 9099 页的论坛永远爬不完
                result = crawl_forum(
                    forum['fid'], unit['label'], 'full',
                    cfg['page_delay'], cfg['thread_delay'],
                    99999, cfg['concurrent_threads'],
                    run_id, started_at,
                    sortid=unit['sortid'],
                )
                total_new += result['threads_new']
                total_seeds += result['seeds_downloaded']
                forum_results.append({'fid': forum['fid'], 'name': unit['label'], **result})
            if not _monitor_status.get('running', False):
                break

        cfg['last_full_crawl_at'] = _now_iso()
        save_monitor_config(cfg)

        # 判断是否被取消（取消时 message 会被爬取循环设为"已取消..."）
        was_cancelled = '取消' in _monitor_status.get('message', '')
        if was_cancelled:
            final_status = '已取消'
            final_msg = _monitor_status.get('message', '用户取消')
        else:
            final_status = '完成'
            final_msg = f'新增{total_new}帖，下载{total_seeds}种子'

        _monitor_status.update({
            'running': False,
            'message': f'全量{final_status}：{final_msg}',
        })
        logger.info(f'[论坛监控] 全量拉取{final_status}：{final_msg}')

        _push_wechat_notice('全量拉取', final_status, final_msg, {
            'threads_new': total_new,
            'seeds_downloaded': total_seeds,
        })

        return {
            'success': True,
            'run_id': run_id,
            'forums': forum_results,
            'total_new': total_new,
            'total_seeds': total_seeds,
        }
    except Exception as e:
        _monitor_status.update({'running': False, 'message': f'全量失败: {e}'})
        logger.error(f'[论坛监控] 全量拉取异常: {e}', exc_info=True)
        _push_wechat_notice('全量拉取', '异常中断', str(e))
        return {'success': False, 'message': str(e)}
    finally:
        _monitor_lock.release()


def run_incremental() -> Dict[str, Any]:
    """增量监控：只爬每个板块的新帖

    从第1页开始，遇到整页都已爬过则停止该板块。
    限制最多爬 20 页（增量只需覆盖最新帖）。

    使用独立的 _incremental_lock / _incremental_status，与全量拉取/二次拉取
    互不阻塞：全量拉取进行中时，定时增量仍可正常运行，实现"监控一直在线"。
    """
    run_id = str(uuid.uuid4())[:8]
    started_at = _now_iso()

    # 独立锁：不与主任务（全量/二次拉取）互斥，仅防止增量自身重入
    if not _incremental_lock.acquire(blocking=False):
        return {'success': False, 'message': '增量监控已在运行'}

    try:
        _init_db()
        cfg = get_monitor_config()
        _incremental_status.update({
            'running': True, 'mode': 'incremental', 'started_at': started_at,
            'current_forum': '', 'current_page': 0, 'total_pages': 0,
            'forum_started_at': '', 'planned_pages': 0,
            'threads_found': 0, 'threads_new': 0, 'seeds_downloaded': 0,
            'message': '正在发现板块...'
        })

        forums = discover_forums()
        if not forums:
            _incremental_status.update({'running': False, 'message': '未发现任何板块'})
            return {'success': False, 'message': '未发现任何板块，请检查论坛登录状态'}

        # 增量模式最多爬20页
        inc_max_pages = min(cfg['max_pages_per_run'], 20)

        total_new = 0
        total_seeds = 0
        forum_results: List[Dict[str, Any]] = []
        for forum in forums:
            if not _incremental_status.get('running', False):
                _incremental_status['message'] = '已取消'
                break
            # 探测爬取单元：无过滤视图（覆盖全部分类）或逐分类爬取
            units = _discover_crawl_units(forum['fid'], forum['name'])
            for unit in units:
                if not _incremental_status.get('running', False):
                    _incremental_status['message'] = '已取消'
                    break
                result = crawl_forum(
                    forum['fid'], unit['label'], 'incremental',
                    cfg['page_delay'], cfg['thread_delay'],
                    inc_max_pages, cfg['concurrent_threads'],
                    run_id, started_at,
                    status_ref=_incremental_status,
                    update_fn=_update_incremental_status,
                    sortid=unit['sortid'],
                )
                total_new += result['threads_new']
                total_seeds += result['seeds_downloaded']
                forum_results.append({'fid': forum['fid'], 'name': unit['label'], **result})
            if not _incremental_status.get('running', False):
                break

        cfg['last_incremental_at'] = _now_iso()
        save_monitor_config(cfg)

        # 判断是否被取消
        was_cancelled = '取消' in _incremental_status.get('message', '')
        if was_cancelled:
            final_status = '已取消'
            final_msg = _incremental_status.get('message', '用户取消')
        else:
            final_status = '完成'
            final_msg = f'新增{total_new}帖，下载{total_seeds}种子'

        _incremental_status.update({
            'running': False,
            'message': f'增量{final_status}：{final_msg}',
        })
        logger.info(f'[论坛监控] 增量监控{final_status}：{final_msg}')

        _push_wechat_notice('增量监控', final_status, final_msg, {
            'threads_new': total_new,
            'seeds_downloaded': total_seeds,
        })

        return {
            'success': True,
            'run_id': run_id,
            'forums': forum_results,
            'total_new': total_new,
            'total_seeds': total_seeds,
        }
    except Exception as e:
        _incremental_status.update({'running': False, 'message': f'增量失败: {e}'})
        logger.error(f'[论坛监控] 增量监控异常: {e}', exc_info=True)
        _push_wechat_notice('增量监控', '异常中断', str(e))
        return {'success': False, 'message': str(e)}
    finally:
        _incremental_lock.release()


def run_recheck_all_no_seeds(thread_delay: float = 3.0) -> Dict[str, Any]:
    """全量二次拉取所有无种子帖子的种子

    查询数据库中所有 seed_count=0 的帖子，逐个重新访问页面下载种子。
    发现种子则更新数据库记录。异步执行，通过 _monitor_status 汇报进度。
    复用 _monitor_lock 防止与爬取任务并发。
    """
    run_id = str(uuid.uuid4())[:8]
    started_at = _now_iso()

    if not _monitor_lock.acquire(blocking=False):
        return {'success': False, 'message': '已有监控任务在运行'}

    try:
        _init_db()
        # 查询所有无种子帖子的 tid 和 title
        with _db_ctx() as conn:
            cur = conn.execute(
                'SELECT tid, title, fid FROM threads WHERE seed_count=0 ORDER BY fetched_at ASC'
            )
            no_seed_threads = [dict(r) for r in cur.fetchall()]

        total = len(no_seed_threads)
        if total == 0:
            return {'success': True, 'message': '没有无种子的帖子', 'total': 0, 'found_seeds': 0}

        _monitor_status.update({
            'running': True, 'mode': 'recheck', 'started_at': started_at,
            'current_forum': '全量二次拉取', 'current_page': 0,
            'total_pages': total, 'planned_pages': total,
            'forum_started_at': started_at,
            'threads_found': total, 'threads_new': 0, 'seeds_downloaded': 0,
            'message': f'二次拉取开始：共{total}个无种帖子',
        })
        logger.info(f'[论坛监控] 全量二次拉取开始：共{total}个无种帖子')

        found_count = 0
        processed = 0
        for t in no_seed_threads:
            # 检查取消标志
            if not _monitor_status.get('running', False):
                _monitor_status['message'] = f'已取消（{processed}/{total}，发现{found_count}个种子）'
                logger.info(f'[论坛监控] 二次拉取被取消：{processed}/{total}')
                break

            processed += 1
            try:
                result = recheck_thread_seeds(t['tid'])
                if result.get('has_seeds'):
                    found_count += 1
            except Exception as e:
                logger.error(f'[论坛监控] 二次拉取 {t["tid"]} 异常: {e}')

            # 实时更新进度
            _update_status(
                current_page=processed,
                threads_new=found_count,
                seeds_downloaded=found_count,
                message=f'二次拉取 {processed}/{total}（发现{found_count}个有种）',
            )

            # 帖间限流（最后一个不等）
            if processed < total and thread_delay > 0:
                time.sleep(thread_delay)

        status = 'success' if _monitor_status.get('running', False) else 'cancelled'
        if status == 'success':
            final_status = '完成'
            msg = f'共{total}个，发现种子{found_count}个，仍无种{total - found_count}个'
        else:
            final_status = '已取消'
            msg = _monitor_status.get('message', '已取消')

        _monitor_status.update({
            'running': False,
            'message': f'二次拉取{final_status}：{msg}',
        })
        logger.info(f'[论坛监控] 全量二次拉取{final_status}：{msg}')

        _push_wechat_notice('二次拉取', final_status, msg, {
            'processed': processed,
            'found_seeds': found_count,
        })

        return {
            'success': True,
            'run_id': run_id,
            'total': total,
            'processed': processed,
            'found_seeds': found_count,
            'still_empty': total - found_count,
        }
    except Exception as e:
        _monitor_status.update({'running': False, 'message': f'二次拉取失败: {e}'})
        logger.error(f'[论坛监控] 全量二次拉取异常: {e}', exc_info=True)
        _push_wechat_notice('二次拉取', '异常中断', str(e))
        return {'success': False, 'message': str(e)}
    finally:
        _monitor_lock.release()


def run_backfill_magnets() -> Dict[str, Any]:
    """补齐历史帖子的磁力链接（纯本地操作，不访问论坛）

    背景：2026-07-27 之前入库的帖子只下载了 .torrent 存盘，未计算磁力链接，
    而本地搜索只返回 magnet_links 非空的帖子，导致这批帖子搜不到。
    本函数遍历「seed_paths 非空但 magnet_links 为空」的帖子，读取本地
    种子文件重新计算磁力链接回填，无需重新请求论坛。
    """
    if not _monitor_lock.acquire(blocking=False):
        return {'success': False, 'message': '已有监控任务在运行'}

    started_at = _now_iso()
    try:
        _init_db()
        with _db_ctx() as conn:
            cur = conn.execute('''
                SELECT tid, seed_paths FROM threads
                WHERE (magnet_links IS NULL OR magnet_links='' OR magnet_links='[]')
                  AND seed_paths IS NOT NULL AND seed_paths!='' AND seed_paths!='[]'
            ''')
            candidates = [(r['tid'], r['seed_paths']) for r in cur.fetchall()]

        total = len(candidates)
        if total == 0:
            return {'success': True, 'message': '没有需要补齐磁力链接的帖子', 'total': 0, 'backfilled': 0}

        _monitor_status.update({
            'running': True, 'mode': 'backfill', 'started_at': started_at,
            'current_forum': '补齐磁力链接', 'current_page': 0,
            'total_pages': total, 'planned_pages': total,
            'forum_started_at': started_at,
            'threads_found': total, 'threads_new': 0, 'seeds_downloaded': 0,
            'message': f'磁力链接补齐开始：共{total}个帖子',
        })
        logger.info(f'[论坛监控] 磁力链接补齐开始：共{total}个帖子')

        backfilled = 0
        failed = 0
        seed_root = os.path.abspath(_SEED_DIR) + os.sep
        for idx, (tid, paths_json) in enumerate(candidates, 1):
            if not _monitor_status.get('running', False):
                _monitor_status['message'] = f'已取消（{idx - 1}/{total}，补齐{backfilled}个）'
                logger.info(f'[论坛监控] 磁力链接补齐被取消：{idx - 1}/{total}')
                break

            try:
                paths = json.loads(paths_json) or []
            except (ValueError, TypeError):
                paths = []
            if not isinstance(paths, list):
                paths = []

            magnets: List[Dict[str, str]] = []
            tid_prefix = f'{tid}_'
            for rel in paths:
                if not isinstance(rel, str):
                    continue
                filepath = os.path.abspath(os.path.join(_SEED_DIR, rel))
                if not filepath.startswith(seed_root):
                    continue
                try:
                    with open(filepath, 'rb') as f:
                        content = f.read()
                    m = baidu_forum.torrent_to_magnet(content)
                    stem = os.path.splitext(os.path.basename(filepath))[0]
                    magnets.append({
                        'aid': stem[len(tid_prefix):] if stem.startswith(tid_prefix) else '',
                        'magnet': m['magnet'],
                        'name': m.get('name', ''),
                        'source': 'attachment',
                    })
                except Exception as e:
                    logger.warning(f'[论坛监控] 补齐 {tid} 种子文件 {rel} 解析失败: {e}')

            if magnets:
                with _db_ctx() as conn:
                    conn.execute('UPDATE threads SET magnet_links=? WHERE tid=?',
                                 (json.dumps(magnets, ensure_ascii=False), tid))
                backfilled += 1
            else:
                failed += 1

            if idx % 50 == 0 or idx == total:
                _update_status(
                    current_page=idx,
                    threads_new=backfilled,
                    message=f'补齐磁力链接 {idx}/{total}（成功{backfilled}，失败{failed}）',
                )

        status = '完成' if _monitor_status.get('running', False) else '已取消'
        msg = f'共{total}个，补齐{backfilled}个，失败{failed}个'
        _monitor_status.update({'running': False, 'message': f'磁力链接补齐{status}：{msg}'})
        logger.info(f'[论坛监控] 磁力链接补齐{status}：{msg}')
        _push_wechat_notice('磁力链接补齐', status, msg, {
            'total': total, 'backfilled': backfilled, 'failed': failed,
        })
        return {'success': True, 'total': total, 'backfilled': backfilled, 'failed': failed}
    except Exception as e:
        _monitor_status.update({'running': False, 'message': f'磁力链接补齐失败: {e}'})
        logger.error(f'[论坛监控] 磁力链接补齐异常: {e}', exc_info=True)
        return {'success': False, 'message': str(e)}
    finally:
        _monitor_lock.release()


# ==================== 查询接口 ====================

def list_threads(fid: Optional[str] = None, keyword: str = '',
                 limit: int = 50, offset: int = 0,
                 seed_filter: str = '') -> Tuple[List[Dict[str, Any]], int]:
    """查询帖子列表

    Args:
        fid: 板块ID过滤，None 表示全部
        keyword: 标题关键词模糊搜索
        limit/offset: 分页
        seed_filter: 种子筛选，'no_seeds' 只看无种子帖子，'with_seeds' 只看有种子的帖子，
                     ''（默认）不筛选

    Returns:
        (rows, total)
    """
    with _db_ctx() as conn:
        where: List[str] = []
        params: List[Any] = []
        if fid:
            where.append('fid=?')
            params.append(fid)
        if keyword:
            where.append('title LIKE ?')
            params.append(f'%{keyword}%')
        if seed_filter == 'no_seeds':
            where.append('seed_count = 0')
        elif seed_filter == 'with_seeds':
            where.append('seed_count > 0')
        where_clause = (' WHERE ' + ' AND '.join(where)) if where else ''

        cur = conn.execute(f'SELECT COUNT(*) as c FROM threads{where_clause}', params)
        total = cur.fetchone()['c']

        cur = conn.execute(
            f'SELECT * FROM threads{where_clause} ORDER BY fetched_at DESC LIMIT ? OFFSET ?',
            params + [limit, offset]
        )
        rows = [dict(r) for r in cur.fetchall()]
        return rows, total


def get_local_thread_magnets(tid: str) -> List[Dict[str, Any]]:
    """按帖子 tid 读取本地库已缓存的磁力链接，无缓存返回空列表"""
    if not tid:
        return []
    try:
        with _db_ctx() as conn:
            row = conn.execute(
                'SELECT magnet_links FROM threads WHERE tid=?', (str(tid),)
            ).fetchone()
    except Exception as e:
        logger.warning(f'[本地磁力] 查询 tid={tid} 失败: {e}')
        return []
    if not row or not row['magnet_links']:
        return []
    try:
        magnets = json.loads(row['magnet_links'])
    except (ValueError, TypeError):
        return []
    return magnets if isinstance(magnets, list) else []


_LOCAL_SEARCH_STRIP_CHARS = (
    ' ', '.', ':', '：', '-', '_', '·', '[', ']', '(', ')',
    '【', '】', '「', '」', '『', '』', '《', '》', '+', '@',
    ',', '，', '!', '！', '?', '？', '/', '／', '\\', '"', "'",
    '“', '”', '‘', '’',
)


def _local_search_norm_expr(col: str = 'title') -> str:
    expr = col
    for _ in _LOCAL_SEARCH_STRIP_CHARS:
        expr = f"REPLACE({expr}, ?, '')"
    return expr


def search_local_magnets(keyword: str, page: int = 1, page_size: int = 20) -> Dict[str, Any]:
    """从本地数据库搜索帖子，返回与 baidu_forum.search 兼容的结构并附带磁力链接

    优先使用本地数据库（全量拉取/增量监控已爬取的帖子）。
    本地无结果时调用方应回退到 baidu_forum.search 实时搜索论坛。

    Args:
        keyword: 搜索关键词
        page: 页码（从1开始）
        page_size: 每页结果数

    Returns:
        {
            'results': [{'tid', 'title', 'forum', 'author', 'date',
                          'replies', 'views', 'magnet', 'magnets', 'source'}, ...],
            'page', 'total_pages', 'total_count', 'source': 'local'
        }
    """
    if not keyword or page < 1:
        return {'results': [], 'page': page, 'total_pages': 0,
                'total_count': 0, 'source': 'local'}

    offset = (page - 1) * page_size
    # 过滤条件：仅返回已缓存磁力链接的帖子（magnet_links 非空且非 []）
    # 避免返回无种帖子导致用户点击"获取磁链"时得到"未找到附件"
    magnet_filter = "(magnet_links IS NOT NULL AND magnet_links != '' AND magnet_links != '[]')"
    with _db_ctx() as conn:
        # 统计匹配总数（仅有种帖子）。LIKE 必须与下方结果查询一致用 %kw% 包含匹配，
        # 旧代码漏了结尾 % 导致计数偏少、总页数偏小，第2页起的结果翻页不可见
        cur = conn.execute(
            f'SELECT COUNT(*) as c FROM threads WHERE title LIKE ? AND {magnet_filter}',
            (f'%{keyword}%',)
        )
        total_count = cur.fetchone()['c']
        rows: List[Dict[str, Any]] = []

        if total_count > 0:
            # 查询当前页结果（仅有种帖子）
            cur = conn.execute(
                f'''SELECT tid, title, fid, forum_name, author, post_date,
                           seed_count, magnet_links
                    FROM threads
                    WHERE title LIKE ? AND {magnet_filter}
                    ORDER BY fetched_at DESC
                    LIMIT ? OFFSET ?''',
                (f'%{keyword}%', page_size, offset)
            )
            rows = [dict(r) for r in cur.fetchall()]
        else:
            # 精确子串无结果时，按去除空格/标点后的规范化标题再搜一次
            # 解决 TMDB 片名用空格，而本地库标题用点号（如 .第一章.）导致漏检
            norm_kw = re.sub(r'[\s\W_]+', '', keyword, flags=re.UNICODE).lower()
            if norm_kw:
                norm_expr = _local_search_norm_expr('title')
                like_kw = f'%{norm_kw}%'
                params = list(_LOCAL_SEARCH_STRIP_CHARS)
                cur = conn.execute(
                    f'SELECT COUNT(*) as c FROM threads WHERE {norm_expr} LIKE ? AND {magnet_filter}',
                    (*params, like_kw)
                )
                total_count = cur.fetchone()['c']
                if total_count > 0:
                    cur = conn.execute(
                        f'''SELECT tid, title, fid, forum_name, author, post_date,
                                   seed_count, magnet_links
                            FROM threads
                            WHERE {norm_expr} LIKE ? AND {magnet_filter}
                            ORDER BY fetched_at DESC
                            LIMIT ? OFFSET ?''',
                        (*params, like_kw, page_size, offset)
                    )
                    rows = [dict(r) for r in cur.fetchall()]

    results: List[Dict[str, Any]] = []
    for r in rows:
        # 解析 magnet_links JSON
        magnets: List[Dict[str, str]] = []
        if r.get('magnet_links'):
            try:
                magnets = json.loads(r['magnet_links']) or []
            except Exception:
                magnets = []
        # 取第一个磁力链接作为 magnet 字段（与 baidu_forum.get_magnet_from_thread 返回结构兼容）
        first_magnet = magnets[0]['magnet'] if magnets else ''

        results.append({
            'tid': r['tid'],
            'title': r['title'],
            'forum': r.get('forum_name') or '',
            'replies': '0',     # 本地数据库未存储回复数
            'views': '0',       # 本地数据库未存储查看数
            'author': r.get('author') or '',
            'date': r.get('post_date') or '',
            'magnet': first_magnet,
            'magnets': magnets,
            'source': 'local',
        })

    total_pages = (total_count + page_size - 1) // page_size if total_count > 0 else 0
    return {
        'results': results,
        'page': page,
        'total_pages': total_pages,
        'total_count': total_count,
        'source': 'local',
    }


def list_forums_with_progress() -> List[Dict[str, Any]]:
    """列出所有板块及其爬取进度

    复合主键(fid, sortid, mode)下每个板块可能有多行（全量/增量 × 各分类），
    这里按 fid 去重：优先显示全量进度（取最近爬取的一行），无全量则显示增量进度。
    """
    with _db_ctx() as conn:
        cur = conn.execute('''
            SELECT p.fid, p.forum_name, p.last_page, p.last_tid,
                   p.last_crawl_at, p.total_pages, p.mode,
                   (SELECT COUNT(*) FROM threads t WHERE t.fid=p.fid) as thread_count
            FROM crawl_progress p
            WHERE p.last_crawl_at = (
                      SELECT MAX(p2.last_crawl_at) FROM crawl_progress p2
                      WHERE p2.fid=p.fid AND p2.mode='full'
                  )
               OR (
                  p.mode='incremental'
                  AND p.fid NOT IN (SELECT fid FROM crawl_progress WHERE mode='full')
                  AND p.last_crawl_at = (
                      SELECT MAX(p2.last_crawl_at) FROM crawl_progress p2
                      WHERE p2.fid=p.fid AND p2.mode='incremental'
                  ))
            ORDER BY p.forum_name
        ''')
        return [dict(r) for r in cur.fetchall()]


def get_statistics() -> Dict[str, Any]:
    """获取统计信息"""
    with _db_ctx() as conn:
        cur = conn.execute('SELECT COUNT(*) as c, SUM(seed_count) as s FROM threads')
        row = cur.fetchone()
        cur2 = conn.execute('SELECT COUNT(DISTINCT fid) as f FROM crawl_progress')
        forums_crawled = cur2.fetchone()['f']
        return {
            'total_threads': row['c'],
            'total_seeds': row['s'] or 0,
            'forums_crawled': forums_crawled,
        }


def list_recent_logs(limit: int = 20) -> List[Dict[str, Any]]:
    """获取最近监控日志"""
    with _db_ctx() as conn:
        cur = conn.execute(
            'SELECT * FROM monitor_log ORDER BY id DESC LIMIT ?',
            (limit,)
        )
        return [dict(r) for r in cur.fetchall()]


def get_dashboard() -> Dict[str, Any]:
    """获取监控统计仪表盘数据

    Returns:
        {
            'total_threads': 总帖子数,
            'threads_with_seeds': 有种子的帖子数,
            'threads_without_seeds': 无种子的帖子数,
            'total_seeds': 种子文件总数,
            'seed_rate': 种子覆盖率百分比,
            'progress': {'fid', 'forum_name', 'last_page', 'total_pages', 'percent'},
            'recent_runs': 最近10次运行记录,
            'daily_stats': 最近7天每日新增帖子和种子数,
        }
    """
    with _db_ctx() as conn:
        # 总帖子数和种子统计
        cur = conn.execute(
            'SELECT COUNT(*) as total, '
            'SUM(CASE WHEN seed_count > 0 THEN 1 ELSE 0 END) as with_seeds, '
            'SUM(CASE WHEN seed_count = 0 THEN 1 ELSE 0 END) as without_seeds, '
            'SUM(seed_count) as total_seeds '
            'FROM threads'
        )
        row = cur.fetchone()
        total_threads = row['total'] or 0
        threads_with_seeds = row['with_seeds'] or 0
        threads_without_seeds = row['without_seeds'] or 0
        total_seeds = row['total_seeds'] or 0
        seed_rate = round(threads_with_seeds / total_threads * 100, 1) if total_threads > 0 else 0

        # 各板块进度（按 fid 去重，优先全量模式，同模式取最近爬取的一行）
        cur = conn.execute(
            'SELECT fid, forum_name, last_page, total_pages, last_crawl_at, mode '
            'FROM crawl_progress p '
            'WHERE last_crawl_at = (SELECT MAX(p2.last_crawl_at) FROM crawl_progress p2 '
            "                       WHERE p2.fid=p.fid AND p2.mode='full') "
            "   OR (mode='incremental' "
            "       AND fid NOT IN (SELECT fid FROM crawl_progress WHERE mode='full') "
            '       AND last_crawl_at = (SELECT MAX(p2.last_crawl_at) FROM crawl_progress p2 '
            '                            WHERE p2.fid=p.fid AND p2.mode=\'incremental\')) '
            'ORDER BY fid'
        )
        progress = []
        for r in cur.fetchall():
            tp = r['total_pages'] or 0
            lp = r['last_page'] or 0
            percent = round(lp / tp * 100, 1) if tp > 0 else 0
            progress.append({
                'fid': r['fid'],
                'forum_name': r['forum_name'],
                'last_page': lp,
                'total_pages': tp,
                'percent': percent,
                'last_crawl_at': r['last_crawl_at'],
                'mode': r['mode'],
            })

        # 最近10次运行记录
        cur = conn.execute(
            'SELECT started_at, finished_at, mode, forum_name, pages_crawled, '
            'threads_new, seeds_downloaded, status '
            'FROM monitor_log ORDER BY id DESC LIMIT 10'
        )
        recent_runs = [dict(r) for r in cur.fetchall()]

        # 最近7天每日统计：按 fetched_at 日期分组
        cur = conn.execute(
            "SELECT substr(fetched_at, 1, 10) as day, "
            "COUNT(*) as threads, SUM(seed_count) as seeds "
            "FROM threads "
            "WHERE fetched_at >= date('now', '-7 days', 'localtime') "
            "GROUP BY substr(fetched_at, 1, 10) ORDER BY day"
        )
        daily_stats = [dict(r) for r in cur.fetchall()]

    return {
        'total_threads': total_threads,
        'threads_with_seeds': threads_with_seeds,
        'threads_without_seeds': threads_without_seeds,
        'total_seeds': total_seeds,
        'seed_rate': seed_rate,
        'progress': progress,
        'recent_runs': recent_runs,
        'daily_stats': daily_stats,
    }


# 模块加载时初始化数据库
try:
    _init_db()
except Exception:
    pass
