"""共享层：路径、日志、电影表读写、TMDB ID 工具、调度器。

被 app.py 与 blueprints/* 共同依赖，保持无 Flask 依赖（除日志/持久化外）。
"""
import glob as glob_mod
import json
import logging
import os
import queue
import re
import shutil
import threading
import time
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional, Tuple, Union
from logging.handlers import RotatingFileHandler

import zoneinfo

import pandas as pd
from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger

import douban


LOG_DIR: str = os.environ.get('DATA_DIR', os.path.dirname(os.path.abspath(__file__)))
os.makedirs(LOG_DIR, exist_ok=True)
LOG_FILE: str = os.path.join(LOG_DIR, 'app.log')

logger = logging.getLogger('115transfer')
logger.setLevel(logging.INFO)

# 实时日志订阅器：维护一个订阅者队列列表，新日志会推送到所有队列
_log_subscribers: List[queue.Queue[str]] = []
_log_subscribers_lock: threading.Lock = threading.Lock()

class _SubscriberLogHandler(logging.Handler):
    """自定义日志处理器：将新日志推送给所有订阅者"""
    def emit(self, record: logging.LogRecord) -> None:
        msg: str = self.format(record)
        with _log_subscribers_lock:
            for q in _log_subscribers:
                try:
                    q.put_nowait(msg)
                except queue.Full:
                    pass  # 队列满则丢弃，避免阻塞

# 文件日志（轮转：单个文件最大10MB，保留5个备份，JSON格式）
fh: RotatingFileHandler = RotatingFileHandler(LOG_FILE, maxBytes=10*1024*1024, backupCount=5, encoding='utf-8')
fh.setLevel(logging.INFO)
from pythonjsonlogger import jsonlogger
# pythonjsonlogger 3.x 参数名为 json_ensure_ascii；旧版为 ensure_ascii。
# 这里同时兼容：通过自定义 json_serializer 强制中文不转义，所有版本通用。
import json as _stdjson
def _zh_json_serializer(obj, default=None, **kwargs):
    kwargs.pop('ensure_ascii', None)
    return _stdjson.dumps(obj, default=default, ensure_ascii=False, **kwargs)
fh.setFormatter(jsonlogger.JsonFormatter(
    '%(asctime)s %(levelname)s %(message)s',
    json_serializer=_zh_json_serializer,
))
logger.addHandler(fh)

# 控制台日志
ch: logging.StreamHandler = logging.StreamHandler()
ch.setLevel(logging.INFO)
ch.setFormatter(logging.Formatter('%(asctime)s [%(levelname)s] %(message)s', datefmt='%H:%M:%S'))
logger.addHandler(ch)

# 实时推送日志处理器
sh: _SubscriberLogHandler = _SubscriberLogHandler()
sh.setLevel(logging.INFO)
sh.setFormatter(logging.Formatter('%(asctime)s [%(levelname)s] %(message)s', datefmt='%Y-%m-%d %H:%M:%S'))
logger.addHandler(sh)

# 模块logger接入同一管道：douban等模块的INFO/WARNING此前传播到root
# logger（无handler）被丢弃，诊断日志从未出现在日志文件/页面
for _mod_name in ('douban', 'crypto_utils', 'baidu_forum', 'forum_monitor', 'jellyfin', 'emby', 'moviepilot', 'qbittorrent', 'subscription'):
    _mod_logger = logging.getLogger(_mod_name)
    _mod_logger.setLevel(logging.INFO)
    _mod_logger.addHandler(fh)
    _mod_logger.addHandler(ch)
    _mod_logger.addHandler(sh)
    _mod_logger.propagate = False

def get_beijing_time() -> datetime:
    """获取北京时间"""
    return datetime.now(zoneinfo.ZoneInfo("Asia/Shanghai"))


# ---------- TMDB ID（带类型前缀）工具 ----------
# 存储格式："tv:85436" / "movie:1732766" / "85436"（旧纯数字，无类型）
# 这样不需要新增 Excel 列，向后兼容；同时彻底解决 movie/tv 同 ID 的命名空间冲突。
def parse_tmdb_id(raw) -> Tuple[str, Optional[str]]:
    """解析 TMDB_ID 单元格值 → (纯数字ID, media_type or None)

    例：
        "tv:85436"        → ("85436", "tv")
        "movie:1732766"   → ("1732766", "movie")
        "1732766.0"       → ("1732766", None)   旧浮点格式
        "" / NaN / "N/A"  → ("", None)
    """
    if raw is None:
        return "", None
    try:
        if pd.isna(raw):
            return "", None
    except (TypeError, ValueError):
        pass
    s = str(raw).strip()
    if not s or s == 'N/A':
        return "", None
    if s.lower().startswith('tv:'):
        tid = s[3:].strip()
        if tid.endswith('.0'):
            try:
                tid = str(int(float(tid)))
            except ValueError:
                pass
        return tid, 'tv'
    if s.lower().startswith('movie:'):
        tid = s[6:].strip()
        if tid.endswith('.0'):
            try:
                tid = str(int(float(tid)))
            except ValueError:
                pass
        return tid, 'movie'
    # 旧纯数字/浮点 → 规范化为整数串，类型未知
    try:
        f = float(s)
        if f.is_integer():
            return str(int(f)), None
    except (ValueError, TypeError):
        pass
    return s, None


def compose_tmdb_id(tmdb_id_raw, media_type: Optional[str]) -> str:
    """按 id + 类型拼接 Excel 单元格要存的字符串。"""
    if not tmdb_id_raw:
        return ""
    tid = str(tmdb_id_raw).strip()
    # 去尾 .0
    try:
        f = float(tid)
        if f.is_integer():
            tid = str(int(f))
    except (ValueError, TypeError):
        pass
    if media_type in ('movie', 'tv'):
        return f"{media_type}:{tid}"
    return tid


def tmdb_display(raw) -> str:
    """给前端展示用：返回带类型说明的纯ID或"tv:xxxx"去掉前缀后的数字。
    这里只返回纯ID数字，类型另用 media_type 判断。"""
    tid, _mt = parse_tmdb_id(raw)
    return tid

DATA_DIR: str = os.environ.get('DATA_DIR', os.path.dirname(os.path.abspath(__file__)))
os.makedirs(DATA_DIR, exist_ok=True)
EXCEL_FILE: str = os.path.join(DATA_DIR, 'movies_data.xlsx')
IGNORE_FILE: str = os.path.join(DATA_DIR, 'movies_ignore.json')
# 豆瓣想看独立的 Excel 数据文件（与主页数据完全隔离）
WISHLIST_EXCEL_FILE: str = os.path.join(DATA_DIR, 'wishlist_data.xlsx')
BACKUP_DIR: str = os.path.join(DATA_DIR, 'backups')
MAX_BACKUPS: int = 10
data_lock: threading.Lock = threading.Lock()
_movie_cache: Dict[str, Any] = {'hash': None, 'data': None}
_wishlist_movie_cache: Dict[str, Any] = {'hash': None, 'data': None}
# 海报本地缓存目录（TMDB 图片下载一次后由本地直接返回，避免每次打开详情都等外网）
POSTER_DIR: str = os.path.join(DATA_DIR, 'posters')
# 电影详情 TMDB 信息的磁盘缓存（跨重启生效，避免每次打开详情都重新请求 TMDB）
DETAIL_TMDB_CACHE_FILE: str = os.path.join(DATA_DIR, 'detail_tmdb_cache.json')
DETAIL_TMDB_CACHE_TTL: int = 7 * 24 * 3600

# 版本号
VERSION: str = "1.0.0"
try:
    _version_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'VERSION')
    with open(_version_path, 'r') as f:
        VERSION = f.read().strip()
except Exception:
    pass

def _has_missing_ids(df: pd.DataFrame, col: str) -> bool:
    if col not in df.columns:
        return False
    return any(pd.isna(v) or str(v).strip() == '' for v in df[col])

def _apply_ids_by_url(url_to_values: Dict[str, str], col: str) -> int:
    """按豆瓣链接把某个ID列合并回写到最新 Excel（不覆盖并发写入的其他列）。

    col='IMDB_ID' 或 'TMDB_ID'。Returns: 实际写入的行数。
    """
    if not url_to_values or not col:
        return 0
    with data_lock:
        df = load_movies()
        if df.empty or col not in df.columns or '豆瓣链接' not in df.columns:
            return 0
        n = 0
        for idx, row in df.iterrows():
            url = str(row['豆瓣链接']) if pd.notna(row['豆瓣链接']) else ''
            if url in url_to_values:
                df.at[idx, col] = url_to_values[url]
                n += 1
        if n:
            save_movies(df)
    return n


def _apply_imdb_ids(url_to_imdb: Dict[str, str]) -> int:
    return _apply_ids_by_url(url_to_imdb, 'IMDB_ID')


def _backfill_imdb_ids(df: pd.DataFrame) -> None:
    """逐条访问豆瓣详情页解析 IMDb 编号并回写 IMDB_ID 列。

    由豆瓣全量同步调用（IMDB_ID 回填归属豆瓣同步，与 Jellyfin 入库比对职责分离）。
    串行 + 0.8s 延迟防反爬。已解析的（含 'N/A' 占位）跳过，失败留空下次再试。
    每50条持久化一次防中途丢失。按豆瓣链接合并回写，不覆盖 Excel 其他列。
    """
    try:
        import douban as douban_mod
    except Exception as e:
        logger.warning(f'[豆瓣] 导入豆瓣模块失败，跳过IMDb解析: {e}')
        return
    # 候选：IMDB_ID 为空（不含 'N/A' 占位）且有豆瓣链接的，按URL去重
    seen: set = set()
    urls = []
    for _, r in df.iterrows():
        imdb = r['IMDB_ID'] if 'IMDB_ID' in r.index and pd.notna(r['IMDB_ID']) else ''
        url = str(r['豆瓣链接']) if '豆瓣链接' in r.index and pd.notna(r['豆瓣链接']) else ''
        if url and str(imdb).strip() == '' and url not in seen:
            seen.add(url)
            urls.append(url)
    if not urls:
        return
    logger.info(f'[豆瓣] 开始解析IMDb编号: {len(urls)}个详情页待抓取')
    import time as _time
    url_to_imdb: Dict[str, str] = {}
    resolved = failed = 0
    for n, url in enumerate(urls, 1):
        meta, err = douban_mod.fetch_movie_meta(url)
        if err:
            failed += 1
            if 'Cookie' in err:
                logger.warning(f'[豆瓣] Cookie失效，中止IMDb解析: {err}')
                break
        else:
            imdb_id = meta.get('imdb_id', '')
            # 无IMDb编号置 'N/A' 占位，下次同步跳过，避免反复抓取国产片
            url_to_imdb[url] = imdb_id if imdb_id else 'N/A'
            if imdb_id:
                resolved += 1
        if n % 50 == 0:
            logger.info(f'[豆瓣] IMDb解析进度: {n}/{len(urls)}（成功{resolved}）')
            _apply_imdb_ids(url_to_imdb)
            url_to_imdb = {}
        _time.sleep(0.8)  # 防反爬
    logger.info(f'[豆瓣] IMDb解析完成: 成功{resolved}/{len(urls)}，失败{failed}')
    _apply_imdb_ids(url_to_imdb)  # 写入剩余

MOVIE_COLUMNS: List[str] = ['序号', '页码', '电影名', '磁力链接', '保存时间', '豆瓣链接', '已入库', 'IMDB_ID', 'TMDB_ID', '来源']


def _empty_movie_df(extra_cols: Optional[List[str]] = None) -> pd.DataFrame:
    return pd.DataFrame(columns=MOVIE_COLUMNS + list(extra_cols or []))


def _load_movies_df(file_path: str, cache: Dict[str, Any],
                    extra_cols: Optional[List[str]] = None) -> pd.DataFrame:
    """通用 Excel 读取：主页与想看页各用一套文件+缓存。

    缓存键使用 mtime+size，避免每次读整个文件算哈希。
    """
    if not os.path.exists(file_path):
        df = _empty_movie_df(extra_cols)
        df.to_excel(file_path, index=False)
        return df

    stat = os.stat(file_path)
    current_sig = f'{stat.st_mtime}:{stat.st_size}'
    if cache['hash'] == current_sig and cache['data'] is not None:
        return cache['data'].copy()

    df = pd.read_excel(file_path)
    # 兼容旧数据文件：无"豆瓣链接"列时自动补空列（同名电影独立入库的关键）
    if '豆瓣链接' not in df.columns:
        df['豆瓣链接'] = ''
    # 兼容旧数据文件：无"已入库"列时自动补空列（Jellyfin入库状态）
    if '已入库' not in df.columns:
        df['已入库'] = '否'
    # 兼容旧数据文件：无"IMDB_ID"列时自动补空列（Jellyfin入库精确匹配主键）
    if 'IMDB_ID' not in df.columns:
        df['IMDB_ID'] = ''
    # 兼容旧数据文件：无"TMDB_ID"列时自动补空列（手动识别的备用匹配主键，国产片常见无IMDb）
    if 'TMDB_ID' not in df.columns:
        df['TMDB_ID'] = ''
    # 兼容旧数据文件：无"来源"列时默认全部视为豆瓣同步条目；"手动"条目在同步时豁免删除
    if '来源' not in df.columns:
        df['来源'] = '豆瓣'
    # 调用方额外需要的列（想看页：年份）
    for col in (extra_cols or []):
        if col not in df.columns:
            df[col] = ''
    # 文本列强制 object dtype：空 Excel 读回时整列是 float64(NaN)，
    # 直接写入字符串会触发 pandas 的 LossySetitemError
    text_cols = ['电影名', '磁力链接', '保存时间', '豆瓣链接', 'IMDB_ID', 'TMDB_ID', '来源'] + list(extra_cols or [])
    for col in text_cols:
        if col in df.columns and df[col].dtype != object:
            df[col] = df[col].astype(object)
    # 规范化 TMDB_ID：支持 "tv:85436" / "movie:xxx" 前缀格式；旧浮点 1732766.0 → 1732766
    def _norm_tmdb(v):
        if pd.isna(v):
            return ''
        s = str(v).strip()
        if not s or s == 'N/A':
            return s if s == 'N/A' else ''
        # 走 parse → 再 compose，保证前缀统一、尾部 .0 被去掉
        tid, mt = parse_tmdb_id(s)
        if not tid:
            return '' if s != 'N/A' else 'N/A'
        return compose_tmdb_id(tid, mt)
    df['TMDB_ID'] = df['TMDB_ID'].apply(_norm_tmdb)
    # 过滤掉重复的表头行（序号列为非数字的行）
    if not df.empty:
        try:
            pd.to_numeric(df['序号'], errors='raise')
        except (ValueError, TypeError):
            # 序号列有非数字行，过滤掉
            df = df[pd.to_numeric(df['序号'], errors='coerce').notna()].reset_index(drop=True)
    cache['hash'] = current_sig
    cache['data'] = df
    return df.copy()


def load_movies() -> pd.DataFrame:
    return _load_movies_df(EXCEL_FILE, _movie_cache)


def load_wishlist_movies() -> pd.DataFrame:
    """读取豆瓣想看 Excel（独立文件 wishlist_data.xlsx）"""
    return _load_movies_df(WISHLIST_EXCEL_FILE, _wishlist_movie_cache, extra_cols=['年份'])


def backup_movies(file_path: Optional[str] = None, prefix: str = 'movies_data') -> None:
    src = file_path or EXCEL_FILE
    if not os.path.exists(src):
        return
    os.makedirs(BACKUP_DIR, exist_ok=True)
    timestamp: str = get_beijing_time().strftime('%Y%m%d_%H%M%S')
    backup_file: str = os.path.join(BACKUP_DIR, f'{prefix}_{timestamp}.xlsx')
    shutil.copy2(src, backup_file)
    backups: List[str] = sorted(glob_mod.glob(os.path.join(BACKUP_DIR, f'{prefix}_*.xlsx')))
    while len(backups) > MAX_BACKUPS:
        os.remove(backups.pop(0))


def _save_movies_df(df: pd.DataFrame, file_path: str, cache: Dict[str, Any],
                    prefix: str = 'movies_data') -> None:
    # 写盘前强制把 TMDB_ID / IMDB_ID 转为文本，防止 pandas 存为数值导致下次读回变成 xxx.0
    for col in ('TMDB_ID', 'IMDB_ID'):
        if col in df.columns:
            def _norm_col(v):
                if pd.isna(v):
                    return ''
                s = str(v).strip()
                if not s:
                    return ''
                if col == 'TMDB_ID' and s != 'N/A':
                    tid, mt = parse_tmdb_id(s)
                    if not tid:
                        return ''
                    return compose_tmdb_id(tid, mt)
                if col == 'IMDB_ID' and s != 'N/A':
                    try:
                        f = float(s)
                        if f.is_integer():
                            return str(int(f))
                    except (ValueError, TypeError):
                        pass
                return s
            df[col] = df[col].apply(_norm_col)
    backup_movies(file_path, prefix)
    df.to_excel(file_path, index=False)
    cache['hash'] = None
    cache['data'] = None


def save_movies(df: pd.DataFrame) -> None:
    _save_movies_df(df, EXCEL_FILE, _movie_cache, 'movies_data')


def save_wishlist_movies(df: pd.DataFrame) -> None:
    _save_movies_df(df, WISHLIST_EXCEL_FILE, _wishlist_movie_cache, 'wishlist_data')

def build_movie_list(df: pd.DataFrame) -> List[Dict[str, Any]]:
    movies: List[Dict[str, Any]] = []
    for _, row in df.iterrows():
        magnet = row['磁力链接']
        if pd.isna(magnet) or str(magnet).strip() == '':
            magnet_display: str = '(空)'
            magnet = ''
            is_empty: bool = True
        else:
            magnet = str(magnet)
            magnet_display = magnet[:50] + '...' if len(magnet) > 50 else magnet
            is_empty = False
        
        movies.append({
            'id': row['序号'],
            'page': row['页码'],
            'name': str(row['电影名']) if not pd.isna(row['电影名']) else '',
            'magnet': magnet,
            'magnet_display': magnet_display,
            'is_empty': is_empty,
            'save_time': row['保存时间'],
            'douban_url': str(row['豆瓣链接']) if '豆瓣链接' in row.index and not pd.isna(row['豆瓣链接']) else '',
            'in_library': ('是' == str(row['已入库'])) if '已入库' in row.index and not pd.isna(row['已入库']) else False,
            'is_manual': ('手动' == str(row['来源'])) if '来源' in row.index and not pd.isna(row['来源']) else False,
        })
    return movies


def build_wish_movie_list(df: pd.DataFrame) -> List[Dict[str, Any]]:
    """想看列表行数据（多带年份字段）"""
    movies: List[Dict[str, Any]] = []
    for _, row in df.iterrows():
        magnet = row['磁力链接']
        if pd.isna(magnet) or str(magnet).strip() == '':
            magnet = ''
            is_empty: bool = True
        else:
            magnet = str(magnet)
            is_empty = False
        _y = row['年份'] if '年份' in row.index else ''
        if pd.isna(_y):
            year_str = ''
        elif isinstance(_y, float) and _y.is_integer():
            year_str = str(int(_y))  # Excel 读回 2011.0 → 2011
        else:
            year_str = str(_y).strip()
        movies.append({
            'id': int(row['序号']) if not pd.isna(row['序号']) else 0,
            'page': int(row['页码']) if not pd.isna(row['页码']) else 0,
            'name': str(row['电影名']) if not pd.isna(row['电影名']) else '',
            'year': year_str,
            'magnet': magnet,
            'is_empty': is_empty,
            'save_time': row['保存时间'] if not pd.isna(row['保存时间']) else '',
            'douban_url': str(row['豆瓣链接']) if '豆瓣链接' in row.index and not pd.isna(row['豆瓣链接']) else '',
        })
    return movies

_ignore_cache: Dict[str, Any] = {'mtime': None, 'ids': set()}


def _subject_id(url: str) -> str:
    """从豆瓣链接中提取 subject id"""
    m = re.search(r'/subject/(\d+)', url or '')
    return m.group(1) if m else ''


def load_ignore_subjects() -> set:
    """读取忽略清单（豆瓣 subject id 集合），文件 mtime 变化时自动重载"""
    try:
        stat = os.stat(IGNORE_FILE)
    except FileNotFoundError:
        _ignore_cache['mtime'] = None
        _ignore_cache['ids'] = set()
        return set()
    if _ignore_cache['mtime'] != stat.st_mtime:
        try:
            with open(IGNORE_FILE, 'r', encoding='utf-8') as f:
                raw = json.load(f)
            _ignore_cache['ids'] = {str(x).strip() for x in raw if str(x).strip()}
            _ignore_cache['mtime'] = stat.st_mtime
        except Exception as e:
            logger.warning(f'[忽略清单] 读取失败: {e}')
    return _ignore_cache['ids']


def add_ignore_subject(subject_id: str, name: str = '') -> None:
    """把豆瓣 subject 加入忽略清单，自动同步不再将其加回列表"""
    if not subject_id:
        return
    try:
        try:
            with open(IGNORE_FILE, 'r', encoding='utf-8') as f:
                raw = json.load(f)
        except FileNotFoundError:
            raw = []
        raw_ids = [str(x) for x in raw]
        if subject_id not in raw_ids:
            raw_ids.append(subject_id)
            with open(IGNORE_FILE, 'w', encoding='utf-8') as f:
                json.dump(raw_ids, f, ensure_ascii=False, indent=2)
        _ignore_cache['mtime'] = None
        logger.info(f'[忽略清单] 已加入「{name}」({subject_id})，豆瓣同步不再加回')
    except Exception as e:
        logger.warning(f'[忽略清单] 写入失败: {e}')


def remove_ignore_subjects(subject_ids) -> List[str]:
    """从忽略清单移除指定豆瓣条目（用户重新加入豆瓣时自动解除忽略）"""
    ids = {str(x).strip() for x in (subject_ids or []) if str(x).strip()}
    if not ids:
        return []
    try:
        try:
            with open(IGNORE_FILE, 'r', encoding='utf-8') as f:
                raw = json.load(f)
        except FileNotFoundError:
            raw = []
        raw_ids = [str(x).strip() for x in raw]
        keep = [x for x in raw_ids if x not in ids]
        removed = [x for x in raw_ids if x in ids]
        if removed:
            with open(IGNORE_FILE, 'w', encoding='utf-8') as f:
                json.dump(keep, f, ensure_ascii=False, indent=2)
            _ignore_cache['mtime'] = None
        return removed
    except Exception as e:
        logger.warning(f'[忽略清单] 解除忽略失败: {e}')
        return []


def unignore_restored_subjects(movies) -> List[str]:
    """豆瓣源中重新出现被忽略的条目时自动解除忽略

    仅在全量拉取成功后调用：此时列表就是豆瓣真实数据，条目重新出现说明
    用户主动加回；增量同步返回的缓存可能仍残留已删除条目，不能据此解除。
    """
    if not getattr(douban, 'LAST_FETCH_WAS_FULL', False):
        return []
    ignored = load_ignore_subjects()
    if not ignored:
        return []
    present = set()
    for m in movies or []:
        sid = _subject_id((m.get('url') or '').strip())
        if sid:
            present.add(sid)
    restored = ignored & present
    if not restored:
        return []
    removed = remove_ignore_subjects(restored)
    for sid in removed:
        logger.info(f'[忽略清单] 豆瓣已重新加入 {sid}，自动解除忽略')
    return removed

def _parse_cron_expr(cron_expr: str) -> Optional[CronTrigger]:
    """解析 cron 表达式，返回 CronTrigger 或 None"""
    if not cron_expr or not cron_expr.strip():
        return None
    try:
        parts = cron_expr.strip().split()
        if len(parts) != 5:
            return None
        return CronTrigger(
            minute=parts[0], hour=parts[1],
            day=parts[2], month=parts[3], day_of_week=parts[4],
        )
    except Exception:
        return None

# 全局调度器：进程内单实例，由 app.py 的 __main__ 启动
scheduler: BackgroundScheduler = BackgroundScheduler(timezone='Asia/Shanghai')
