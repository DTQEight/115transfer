"""豆瓣域：观影列表同步、想看清单、自动同步调度、TMDB 批量补齐入口。"""
import threading
import time

from flask import Blueprint, render_template, request, jsonify, Response, url_for

import douban
from crypto_utils import encrypt
from blueprints.jellyfin_bp import _refresh_jellyfin_status
from core import *
from core import _backfill_imdb_ids, _has_missing_ids, _parse_cron_expr, _subject_id

bp = Blueprint('douban', __name__)


# ===== 豆瓣同步 =====

@bp.route('/douban')
def douban_page():
    return render_template('douban.html', version=VERSION)


# ===== 豆瓣想看（独立 Excel：wishlist_data.xlsx） =====

_wishlist_sync_lock: threading.Lock = threading.Lock()
_wishlist_sync_status: Dict[str, Any] = {'running': False, 'last_result': '', 'last_time': ''}


def _reindex_movies(df: pd.DataFrame) -> pd.DataFrame:
    """按当前行顺序重排 页码/序号（每页 15 条）"""
    if df.empty:
        return df
    df = df.reset_index(drop=True).copy()
    per_page = 15
    df['页码'] = [i // per_page + 1 for i in range(len(df))]
    df['序号'] = [i % per_page + 1 for i in range(len(df))]
    return df


def _do_wishlist_sync() -> None:
    """抓取豆瓣想看并合并进 wishlist_data.xlsx（磁力链接等本地字段按豆瓣链接保留）"""
    if not _wishlist_sync_lock.acquire(blocking=False):
        return
    try:
        _wishlist_sync_status['running'] = True
        _wishlist_sync_status['last_result'] = ''
        user_id = douban.load_config().get('user_id', '')
        if not user_id:
            _wishlist_sync_status['last_result'] = '未配置豆瓣账号，请先到「豆瓣同步」页配置'
            return
        movies, err = douban.fetch_all_wish_movies(user_id)
        if err and not movies:
            _wishlist_sync_status['last_result'] = f'抓取失败：{err}'
            logger.error(f'[想看] 抓取失败: {err}')
            return

        now_str = get_beijing_time().strftime('%Y-%m-%d %H:%M:%S')
        with data_lock:
            old = load_wishlist_movies()
            old_by_url: Dict[str, Any] = {}
            if not old.empty and '豆瓣链接' in old.columns:
                for _, r in old.iterrows():
                    u = str(r['豆瓣链接']).strip() if not pd.isna(r['豆瓣链接']) else ''
                    if u:
                        old_by_url[u] = r

            rows: List[Dict[str, Any]] = []
            new_cnt = 0
            kept_cnt = 0
            for m in movies:
                name = (m.get('title') or '').strip()
                url = (m.get('url') or '').strip()
                if not name:
                    continue
                prev = old_by_url.get(url) if url else None
                if prev is not None:
                    kept_cnt += 1

                    def _pv(col):
                        if col not in prev.index or pd.isna(prev[col]):
                            return ''
                        return str(prev[col])

                    rows.append({
                        '序号': 0,
                        '页码': 0,
                        '电影名': name,
                        '磁力链接': _pv('磁力链接'),
                        '保存时间': _pv('保存时间'),
                        '豆瓣链接': url,
                        '已入库': _pv('已入库') or '否',
                        'IMDB_ID': _pv('IMDB_ID'),
                        'TMDB_ID': _pv('TMDB_ID'),
                        '来源': '豆瓣',
                        '年份': (m.get('year') or _pv('年份')),
                    })
                else:
                    new_cnt += 1
                    rows.append({
                        '序号': 0,
                        '页码': 0,
                        '电影名': name,
                        '磁力链接': '',
                        '保存时间': now_str,
                        '豆瓣链接': url,
                        '已入库': '否',
                        'IMDB_ID': '',
                        'TMDB_ID': '',
                        '来源': '豆瓣',
                        '年份': m.get('year') or '',
                    })
            removed = max(0, len(old) - kept_cnt)
            df = pd.DataFrame(rows, columns=MOVIE_COLUMNS + ['年份']) if rows else _empty_movie_df(['年份'])
            df = _reindex_movies(df)
            save_wishlist_movies(df)

        _wishlist_sync_status['last_result'] = (
            f'同步完成：共{len(df)}部（新增{new_cnt}，保留{kept_cnt}，移除{removed}）')
        _wishlist_sync_status['last_time'] = now_str
        logger.info(f'[想看] {_wishlist_sync_status["last_result"]}')
    except Exception as e:
        logger.error(f'[想看] 同步异常: {e}', exc_info=True)
        _wishlist_sync_status['last_result'] = f'同步异常：{e}'
    finally:
        _wishlist_sync_status['running'] = False
        _wishlist_sync_lock.release()


@bp.route('/wishlist')
def wishlist_page():
    """豆瓣想看独立页面：数据存放在 wishlist_data.xlsx，可保存磁力链接"""
    page_num = request.args.get('page', 1)
    try:
        page_num = int(page_num)
    except (ValueError, TypeError):
        page_num = 1
    keyword = (request.args.get('q') or '').strip()

    empty_stats = {'total': 0, 'pages': 0, 'filled': 0, 'empty': 0, 'complete_rate': 0}
    try:
        with data_lock:
            df = load_wishlist_movies()

        if keyword and not df.empty:
            mask = (df['电影名'].astype(str).str.contains(keyword, case=False, na=False, regex=False)
                    | df['年份'].astype(str).str.contains(keyword, na=False, regex=False))
            df = df[mask]

        if df.empty:
            return render_template('wishlist.html', movies=[], current_page=0, all_page_nums=[],
                                   version=VERSION, stats=empty_stats, keyword=keyword,
                                   sync_status=_wishlist_sync_status)

        all_page_nums = sorted(int(p) for p in df['页码'].unique())
        if page_num not in all_page_nums:
            page_num = all_page_nums[0]

        movies = build_wish_movie_list(df[df['页码'] == page_num])
        total = len(df)
        filled = sum(1 for _, row in df.iterrows()
                     if not pd.isna(row['磁力链接']) and str(row['磁力链接']).strip())
        stats = {
            'total': total,
            'pages': len(all_page_nums),
            'filled': filled,
            'empty': total - filled,
            'complete_rate': round(filled / total * 100, 1) if total else 0,
        }
        return render_template('wishlist.html', movies=movies, current_page=page_num,
                               all_page_nums=all_page_nums, version=VERSION, stats=stats,
                               keyword=keyword, sync_status=_wishlist_sync_status)
    except Exception as e:
        logger.error(f'[想看] 页面加载失败: {e}', exc_info=True)
        return render_template('wishlist.html', movies=[], current_page=0, all_page_nums=[],
                               version=VERSION, stats=empty_stats, keyword=keyword,
                               sync_status=_wishlist_sync_status,
                               error='加载数据失败，请检查日志'), 500


@bp.route('/wishlist/update/<int:movie_id>', methods=['POST'])
def wishlist_update(movie_id):
    """保存想看电影的磁力链接（只改 wishlist_data.xlsx）"""
    page = request.form.get('page', '').strip()
    magnet = request.form.get('magnet')
    url_param = request.form.get('url', '').strip()
    if magnet is not None and magnet.strip() and not magnet.strip().startswith('magnet:'):
        return jsonify({'success': False, 'message': '磁力链接需以 magnet: 开头'})
    try:
        with data_lock:
            df = load_wishlist_movies()
            if df.empty:
                return jsonify({'success': False, 'message': '想看列表为空'})
            if url_param and '豆瓣链接' in df.columns:
                mask = df['豆瓣链接'].astype(str) == url_param
            elif page:
                mask = (df['序号'] == movie_id) & (df['页码'] == int(page))
            else:
                mask = df['序号'] == movie_id
            if not mask.any():
                return jsonify({'success': False, 'message': '记录不存在'})
            if magnet is not None:
                df.loc[mask, '磁力链接'] = magnet.strip()
            df.loc[mask, '保存时间'] = get_beijing_time().strftime('%Y-%m-%d %H:%M:%S')
            save_wishlist_movies(df)
        return jsonify({'success': True, 'message': '磁力链接已保存'})
    except Exception as e:
        logger.error(f'[想看] 保存磁力失败: {e}', exc_info=True)
        return jsonify({'success': False, 'message': f'保存失败: {e}'})


@bp.route('/wishlist/delete/<int:movie_id>', methods=['POST'])
def wishlist_delete(movie_id):
    page = request.args.get('page', type=int)
    url_param = (request.args.get('url', '') or request.form.get('url', '')).strip()
    try:
        with data_lock:
            df = load_wishlist_movies()
            if url_param and '豆瓣链接' in df.columns:
                mask = df['豆瓣链接'].astype(str) == url_param
            elif page is not None:
                mask = (df['序号'] == movie_id) & (df['页码'] == page)
            else:
                mask = df['序号'] == movie_id
            if not mask.any():
                return jsonify({'success': False, 'message': '记录不存在'})
            df = df[~mask].reset_index(drop=True)
            df = _reindex_movies(df)
            save_wishlist_movies(df)
        return jsonify({'success': True, 'message': '删除成功'})
    except Exception as e:
        logger.error(f'[想看] 删除失败: {e}', exc_info=True)
        return jsonify({'success': False, 'message': f'删除失败: {e}'})


@bp.route('/wishlist/sync', methods=['POST'])
def wishlist_sync():
    """后台抓取豆瓣想看并写入 Excel"""
    if _wishlist_sync_status['running']:
        return jsonify({'success': False, 'message': '同步正在进行中，请稍候'})
    threading.Thread(target=_do_wishlist_sync, daemon=True).start()
    return jsonify({'success': True, 'message': '同步已开始'})


@bp.route('/wishlist/sync_status')
def wishlist_sync_status():
    return jsonify({'success': True, **_wishlist_sync_status})


@bp.route('/douban/config', methods=['GET', 'POST'])
def douban_config():
    if request.method == 'GET':
        try:
            config = douban.load_config()
            # 不返回 cookie 明文，只返回是否已配置
            return jsonify({
                'success': True,
                'config': {
                    'user_id': config.get('user_id', ''),
                    'has_cookie': bool(config.get('cookie', '')),
                }
            })
        except Exception as e:
            logger.error(f'[豆瓣] 加载配置失败: {e}')
            return jsonify({'success': False, 'message': f'加载配置失败: {str(e)}'}), 500
    try:
        cookie = request.form.get('cookie', '').strip()
        user_id = request.form.get('user_id', '').strip()

        def _update(cfg):
            if cookie:
                cfg['cookie'] = encrypt(cookie)
            if user_id:
                cfg['user_id'] = user_id
        douban.update_config(_update)
        return jsonify({'success': True, 'message': '配置已保存'})
    except Exception as e:
        logger.error(f'[豆瓣] 保存配置失败: {e}')
        return jsonify({'success': False, 'message': f'保存失败: {str(e)}'}), 500


@bp.route('/douban/check', methods=['POST'])
def douban_check():
    try:
        user_id = request.form.get('user_id', '').strip()
        if not user_id:
            config = douban.load_config()
            user_id = config.get('user_id', '')
        if not user_id:
            return jsonify({'success': False, 'message': '请输入豆瓣用户ID'})
        ok, msg = douban.check_cookie(user_id)
        return jsonify({'success': ok, 'message': msg})
    except Exception as e:
        logger.error(f'[豆瓣] 检查Cookie失败: {e}')
        return jsonify({'success': False, 'message': f'操作失败: {str(e)}'}), 500


@bp.route('/douban/fetch', methods=['POST'])
def douban_fetch():
    """获取豆瓣看过的电影列表（按页）"""
    try:
        user_id = request.form.get('user_id', '').strip()
        if not user_id:
            config = douban.load_config()
            user_id = config.get('user_id', '')
        if not user_id:
            return jsonify({'success': False, 'message': '请输入豆瓣用户ID'})

        # 支持按页获取，默认第1页，每页15部
        try:
            page = int(request.form.get('page', 1))
            if page < 1:
                page = 1
        except Exception:
            page = 1
        per_page = 15
        start = (page - 1) * per_page

        movies, total, err = douban.fetch_watched_movies(user_id, start, per_page)
        if err:
            return jsonify({'success': False, 'message': err})

        # 豆瓣链接优先判重（与 /douban/sync 一致）：同名不同条目（翻拍/重映/同名不同片）
        # 按 subject URL 视为独立条目；仅无豆瓣链接的旧数据/手动条目才回退按电影名
        try:
            with data_lock:
                df = load_movies()
            existing_urls = set()
            existing_names = set()
            if not df.empty:
                has_url_col = '豆瓣链接' in df.columns
                for _, row in df.iterrows():
                    name = str(row['电影名']).strip() if pd.notna(row['电影名']) else ''
                    url = str(row['豆瓣链接']).strip() if has_url_col and pd.notna(row['豆瓣链接']) else ''
                    if url:
                        existing_urls.add(url.rstrip('/'))
                    elif name:
                        existing_names.add(name)
        except Exception:
            existing_urls, existing_names = set(), set()

        # 标记哪些是新的（豆瓣链接优先；无链接条目才按电影名）
        for m in movies:
            url = (m.get('url') or '').strip()
            m['exists'] = (url.rstrip('/') in existing_urls) if url else (m['title'] in existing_names)

        import math
        total_pages = math.ceil(total / per_page) if total > 0 else 0

        return jsonify({
            'success': True,
            'movies': movies,
            'total': total,
            'page': page,
            'per_page': per_page,
            'total_pages': total_pages,
            'new_count': sum(1 for m in movies if not m['exists']),
        })
    except Exception as e:
        logger.error(f'[豆瓣] 获取电影列表失败: {e}')
        return jsonify({'success': False, 'message': f'操作失败: {str(e)}'}), 500


@bp.route('/douban/movie_info', methods=['POST'])
def douban_movie_info():
    """获取单个电影的中文名（访问subject页面）"""
    try:
        subject_url = request.form.get('url', '').strip()
        if not subject_url:
            return jsonify({'success': False, 'message': '缺少电影URL'})

        # SSRF 防护：校验 URL 必须是豆瓣电影 subject 页面
        import re as _re
        if not _re.match(r'^https://movie\.douban\.com/subject/\d+/?', subject_url):
            return jsonify({'success': False, 'message': 'URL格式不合法，仅支持豆瓣电影页面'})

        name, err = douban.fetch_movie_chinese_name(subject_url)
        if err:
            return jsonify({'success': False, 'message': err})

        return jsonify({'success': True, 'name': name})
    except Exception as e:
        logger.error(f'[豆瓣] 获取电影信息失败: {e}')
        return jsonify({'success': False, 'message': f'操作失败: {str(e)}'}), 500


@bp.route('/douban/sync', methods=['POST'])
def douban_sync():
    """同步选中的电影到数据库"""
    try:
        data = request.get_json(silent=True)
        if not data or 'movies' not in data:
            return jsonify({'success': False, 'message': '没有要同步的电影'})

        movies = data['movies']
        douban_page = data.get('page', 1)
        if not movies:
            return jsonify({'success': False, 'message': '没有要同步的电影'})

        try:
            with data_lock:
                df = load_movies()

                # 豆瓣页码 → 系统页码: 1:1对应
                page = douban_page
                added = 0
                skipped = 0
                # 已存在判断：优先按豆瓣URL（唯一键，同名独立）；旧数据无URL回退按名字
                existing_urls = set()
                existing_names_set = set()
                if not df.empty:
                    if '豆瓣链接' in df.columns:
                        existing_urls = {str(u) for u in df['豆瓣链接'].dropna() if str(u).strip()}
                    existing_names_set = {str(n) for n in df['电影名'].dropna() if str(n).strip()}

                for m in movies:
                    name = m.get('title', '').strip()
                    url = (m.get('url') or '').strip()
                    if not name:
                        continue

                    # 检查是否已存在（URL优先；无URL数据按名字，同名会跳过——
                    # 后台全量同步会按URL重新独立入库）
                    if (url and url in existing_urls) or (not url and name in existing_names_set):
                        skipped += 1
                        continue

                    new_id = 1
                    if not df.empty:
                        page_df = df[df['页码'] == page]
                        if not page_df.empty:
                            new_id = int(page_df['序号'].max()) + 1

                    new_movie = {
                        '序号': new_id,
                        '页码': page,
                        '电影名': name,
                        '磁力链接': '',
                        '保存时间': get_beijing_time().strftime('%Y-%m-%d %H:%M:%S'),
                        '豆瓣链接': url,
                        '来源': '豆瓣',
                    }
                    df = pd.concat([df, pd.DataFrame([new_movie])], ignore_index=True)
                    if url:
                        existing_urls.add(url)
                    existing_names_set.add(name)
                    added += 1

                save_movies(df)

            # 勾选同步只把新电影追加到页尾，顺序会与豆瓣错位
            # （豆瓣新增电影后整体后移，本地已有电影不会跟着移动）。
            # 新增了电影时，后台自动触发一次全量同步，按豆瓣顺序重建列表。
            # _do_douban_auto_sync 内部有锁保护，若已在运行会自动跳过；
            # 全量同步失败也不影响本次已添加的数据。
            if added > 0 and not _auto_sync_status['running']:
                import threading as _threading
                _threading.Thread(target=_do_douban_auto_sync, daemon=True).start()
                logger.info('[豆瓣] 勾选同步新增%d部，已启动后台全量同步对齐顺序' % added)

            return jsonify({
                'success': True,
                'message': f'同步完成: 新增{added}部，跳过{skipped}部（已存在），页码{page}。'
                           f'正在后台按豆瓣顺序全量对齐，磁力链接和保存时间会保留，稍候自动完成',
                'added': added,
                'skipped': skipped,
                'page': page,
            })
        except Exception as e:
            return jsonify({'success': False, 'message': f'同步失败: {str(e)}'})
    except Exception as e:
        logger.error(f'[豆瓣] 同步异常: {e}')
        return jsonify({'success': False, 'message': f'操作失败: {str(e)}'}), 500


# ===== 豆瓣自动同步 =====


# 同步锁：防止自动同步和手动同步同时执行
_auto_sync_lock: threading.Lock = threading.Lock()
# 同步状态
_auto_sync_status: Dict[str, Any] = {'running': False, 'last_result': '', 'last_time': ''}

def _do_douban_auto_sync():
    """执行豆瓣全量自动同步（由调度器调用）"""
    # 原子地检查并获取锁，避免 TOCTOU 竞态条件
    if not _auto_sync_lock.acquire(blocking=False):
        logger.info('[豆瓣自动同步] 上一次同步仍在执行，跳过')
        return

    try:
        _auto_sync_status['running'] = True
        try:
            config = douban.load_config()
            user_id = config.get('user_id', '').strip()
            if not user_id:
                logger.warning('[豆瓣自动同步] 未配置豆瓣用户ID，跳过')
                _auto_sync_status['last_result'] = '未配置用户ID'
                _auto_sync_status['last_time'] = get_beijing_time().strftime('%Y-%m-%d %H:%M:%S')
                return

            logger.info(f'[豆瓣自动同步] 开始同步用户 {user_id} 的观影记录（优先缓存增量拉取）...')
            movies, err = douban.fetch_all_watched_movies_cached(user_id, max_pages=200, page_delay=2.0)
            if err:
                logger.error(f'[豆瓣自动同步] 拉取失败: {err}')
                _auto_sync_status['last_result'] = f'失败: {err}'
                _auto_sync_status['last_time'] = get_beijing_time().strftime('%Y-%m-%d %H:%M:%S')
                return

            logger.info(f'[豆瓣自动同步] 拉取到 {len(movies)} 部电影，开始按豆瓣顺序重建数据库...')

            # sanity check 第一道：拉取数量骤降（跌到一半以下）直接中止。
            # 防止豆瓣限流/解析异常返回残缺列表导致误删本地电影
            # （正常使用中豆瓣"看过"列表只会缓慢变化，不会一夜少一半）
            try:
                with data_lock:
                    _existing_df = load_movies()
                existing_count = 0 if _existing_df.empty else len(_existing_df)
            except Exception:
                existing_count = 0
            if existing_count > 100 and len(movies) < existing_count * 0.5:
                msg = (f'拉取数量异常: 豆瓣返回{len(movies)}部，本地有{existing_count}部，'
                       f'疑似豆瓣限流或数据不完整，本次同步中止（未做任何修改）。'
                       f'如确属豆瓣大幅删除标记，可先备份 data/movies_data.xlsx，'
                       f'再用豆瓣同步页的"重置缓存（强制全量）"重试')
                logger.error(f'[豆瓣自动同步] {msg}')
                _auto_sync_status['last_result'] = msg
                _auto_sync_status['last_time'] = get_beijing_time().strftime('%Y-%m-%d %H:%M:%S')
                return

            # sanity check 第二道：部分缩水保护。
            # Cookie 半失效（例如只有前若干页可访问）时拉取量可能仍有本地库的
            # 50%~98%，第一道拦不住，而重建会把"豆瓣里不存在"的差额整段删除。
            # 因此只要跌幅超过阈值（默认 max(5, 2%)）也中止，宁可不同步也不误删。
            # 阈值可用 douban_config.json 的 max_shrink 覆盖。
            try:
                _max_shrink = int(douban.load_config().get('max_shrink') or 0)
            except (TypeError, ValueError):
                _max_shrink = 0
            if _max_shrink <= 0:
                _max_shrink = max(5, int(existing_count * 0.02))
            if existing_count > 0 and existing_count - len(movies) > _max_shrink:
                msg = (f'拉取数量缩水: 豆瓣返回{len(movies)}部，本地有{existing_count}部，'
                       f'减少{existing_count - len(movies)}部（超过允许的{_max_shrink}部），'
                       f'疑似Cookie部分失效或豆瓣限流，本次同步中止（未做任何修改）。'
                       f'若确实在豆瓣取消了这些标记，可先把 douban_config.json 里的 '
                       f'max_shrink 调大后重试')
                logger.error(f'[豆瓣自动同步] {msg}')
                _auto_sync_status['last_result'] = msg
                _auto_sync_status['last_time'] = get_beijing_time().strftime('%Y-%m-%d %H:%M:%S')
                return


            # 顺序对齐策略：每次同步都按豆瓣顺序重建列表，保证系统顺序与豆瓣完全一致。
            # - 豆瓣中的电影严格按豆瓣顺序排列（页码 = i//15+1，序号 = i%15+1）
            # - 已存在电影的磁力链接和保存时间会被保留
            # - 本地存在但豆瓣已不存在的电影（移除标记/手动添加）直接删除，列表严格等于豆瓣
            # - 唯一键为豆瓣subject URL：同名电影（翻拍/重映/同名不同片）独立入库互不覆盖
            with data_lock:
                df = load_movies()
                ignore_ids = load_ignore_subjects()
                added = 0
                skipped = 0
                url_matched = 0
                name_matched = 0
                per_page = 15

                # 建立现有电影映射：豆瓣URL → {磁力链接, 保存时间, 电影名}；
                # 旧数据无URL的按电影名建回退映射（名字→第一条记录），本次同步后即全部有URL
                existing_by_url: Dict[str, Dict[str, str]] = {}
                existing_by_name: Dict[str, Dict[str, str]] = {}
                manual_rows: List[Dict[str, str]] = []
                if not df.empty:
                    for _, row in df.iterrows():
                        name = str(row['电影名']) if not pd.isna(row['电影名']) else ''
                        if not name:
                            continue
                        magnet = str(row['磁力链接']) if not pd.isna(row['磁力链接']) else ''
                        save_time = str(row['保存时间']) if not pd.isna(row['保存时间']) else ''
                        url = str(row['豆瓣链接']) if '豆瓣链接' in row.index and not pd.isna(row['豆瓣链接']) else ''
                        in_lib = '是' if ('已入库' in row.index and not pd.isna(row['已入库']) and str(row['已入库']) == '是') else '否'
                        imdb_id = str(row['IMDB_ID']) if 'IMDB_ID' in row.index and not pd.isna(row['IMDB_ID']) else ''
                        tmdb_id = str(row['TMDB_ID']) if 'TMDB_ID' in row.index and not pd.isna(row['TMDB_ID']) else ''
                        rec = {'磁力链接': magnet, '保存时间': save_time, '电影名': name, '已入库': in_lib,
                               'imdb_id': imdb_id, 'tmdb_id': tmdb_id}
                        # 手动添加的条目同步豁免：不参与豆瓣匹配，也不参与删除
                        if '来源' in row.index and not pd.isna(row['来源']) and str(row['来源']) == '手动':
                            manual_rows.append(rec)
                            continue
                        if url:
                            existing_by_url[url] = rec
                        elif name not in existing_by_name:
                            # 同名旧数据（无URL）：优先保留有磁链的，否则保留最新的
                            old = existing_by_name.get(name)
                            if old is None or (not old['磁力链接'] and magnet) or \
                               (not old['磁力链接'] and not magnet and save_time > old['保存时间']):
                                existing_by_name[name] = rec

                new_rows: List[Dict[str, Any]] = []
                seen_urls: set = set()
                ignored_urls: set = set()
                out_idx = 0

                # 严格按豆瓣顺序重建：同名独立入库（每条豆瓣标记一个条目）
                for i, m in enumerate(movies):
                    url = (m.get('url') or '').strip()
                    name = m.get('title', '').strip()
                    if not url or url in seen_urls:
                        continue
                    if _subject_id(url) in ignore_ids:
                        ignored_urls.add(url)
                        continue
                    seen_urls.add(url)

                    page = (out_idx // per_page) + 1
                    seq = (out_idx % per_page) + 1  # 页内序号从1开始
                    out_idx += 1

                    # 优先按URL匹配（新数据）；回退按名字匹配（旧数据迁移，一次性）
                    rec = existing_by_url.get(url)
                    if rec is not None:
                        skipped += 1
                        url_matched += 1
                        magnet = rec['磁力链接']
                        save_time = rec['保存时间']
                        in_lib = rec['已入库']
                        imdb_id = rec.get('imdb_id', '')
                        tmdb_id = rec.get('tmdb_id', '')
                        if rec['电影名'] != name:
                            name = rec['电影名']  # 保留用户可能改过的电影名
                    elif name in existing_by_name:
                        skipped += 1
                        name_matched += 1
                        magnet = existing_by_name[name]['磁力链接']
                        save_time = existing_by_name[name]['保存时间']
                        in_lib = existing_by_name[name]['已入库']
                        imdb_id = existing_by_name[name].get('imdb_id', '')
                        tmdb_id = existing_by_name[name].get('tmdb_id', '')
                    else:
                        added += 1
                        magnet = ''
                        save_time = get_beijing_time().strftime('%Y-%m-%d %H:%M:%S')
                        in_lib = '否'
                        imdb_id = ''
                        tmdb_id = ''

                    new_rows.append({
                        '序号': seq,
                        '页码': page,
                        '电影名': name,
                        '磁力链接': magnet,
                        '保存时间': save_time,
                        '豆瓣链接': url,
                        '已入库': in_lib,
                        'IMDB_ID': imdb_id,
                        'TMDB_ID': tmdb_id,
                        '来源': '豆瓣',
                    })

                # 手动添加的条目：同步豁免，始终追加在豆瓣列表之后，页码/序号按总长度重排
                manual_base = len(new_rows)
                for j, rec in enumerate(manual_rows):
                    m_idx = manual_base + j
                    new_rows.append({
                        '序号': m_idx % per_page + 1,
                        '页码': m_idx // per_page + 1,
                        '电影名': rec['电影名'],
                        '磁力链接': rec['磁力链接'],
                        '保存时间': rec['保存时间'],
                        '豆瓣链接': '',
                        '已入库': rec['已入库'],
                        'IMDB_ID': rec.get('imdb_id', ''),
                        'TMDB_ID': rec.get('tmdb_id', ''),
                        '来源': '手动',
                    })

                # 豆瓣中不存在的本地电影 → 删除（不追加）
                # 按实际匹配数分桶计算（之前用 skipped 总数扣减会出现 -1 这类错值）
                # 被忽略的条目是用户主动删除的，不计入删除数，避免虚高
                ignored_in_existing = sum(1 for u in ignored_urls if u in existing_by_url)
                removed = (len(existing_by_url) - url_matched - ignored_in_existing) + (len(existing_by_name) - name_matched)
                if removed > 0:
                    kept_urls = seen_urls
                    kept_names = {r['电影名'] for r in new_rows}
                    removed_items = [
                        f"{v['电影名']}" for k, v in existing_by_url.items() if k not in kept_urls and k not in ignored_urls
                    ] + [
                        f"{v['电影名']}(旧数据)" for k, v in existing_by_name.items() if k not in kept_names
                    ]
                    logger.info(f'[豆瓣自动同步] 删除{removed}部豆瓣已不存在的电影: {removed_items[:10]}')

                new_df = pd.DataFrame(new_rows, columns=['序号', '页码', '电影名', '磁力链接', '保存时间', '豆瓣链接', '已入库', 'IMDB_ID', 'TMDB_ID', '来源'])

                # 判断是否需要保存：有新增/删除 或 顺序/页码/URL发生变化
                need_save = added > 0 or removed > 0
                if not need_save and not df.empty:
                    if len(df) != len(new_df):
                        need_save = True
                    else:
                        old_order = df[['电影名', '页码', '序号']].reset_index(drop=True)
                        new_order = new_df[['电影名', '页码', '序号']].reset_index(drop=True)
                        if not old_order.equals(new_order):
                            need_save = True

                _write_blocked = False
                if need_save:
                    # 第三道防线（最后关口）：真正落盘前再确认一次"净减少量"没超阈值。
                    # 前两道检查基于"豆瓣报告总数"，若豆瓣计数本身也缩水或中途
                    # Cookie 失效，仍可能走到这里；此处以本地实际条数兜底，
                    # 超阈值就不写盘，宁可本次不同步也不误删。
                    _shrink = max(0, len(df) - len(new_df) - ignored_in_existing) if not df.empty else 0
                    if _shrink > _max_shrink and len(df) > 0:
                        _write_blocked = True
                        logger.error(
                            f'[豆瓣自动同步] 落盘前拦截: 本次重建将净减少{_shrink}部'
                            f'（{len(df)} → {len(new_df)}），超过阈值{_max_shrink}部，'
                            f'疑似Cookie失效/豆瓣限流，已放弃本次写盘，数据保持不变。'
                            f'若确属豆瓣批量取消标记，可调大 douban_config.json 的 max_shrink')
                    else:
                        save_movies(new_df)
                        logger.info(f'[豆瓣自动同步] 数据库已重建，共{len(new_rows)}部（豆瓣{len(movies)}部，删除{removed}部）')
                else:
                    logger.info('[豆瓣自动同步] 顺序已一致，无需更新')

            # 解除忽略放在落盘之后：写盘被拦截时保持忽略清单与表格一致
            if not _write_blocked:
                unignore_restored_subjects(movies)

            # 回填缺失的 IMDB_ID（抓豆瓣详情页）——IMDB_ID 回填归属豆瓣同步
            # 首次全量较慢（每部0.8s），之后仅新增电影需回填；'N/A' 占位的不重抓
            try:
                with data_lock:
                    _df_for_imdb = load_movies()
                if not _df_for_imdb.empty and _has_missing_ids(_df_for_imdb, 'IMDB_ID'):
                    logger.info('[豆瓣自动同步] 检测到缺失 IMDB_ID，开始抓取豆瓣详情页回填')
                    _backfill_imdb_ids(_df_for_imdb)
            except Exception as imdb_err:
                logger.warning(f'[豆瓣自动同步] IMDB_ID回填失败（不影响同步）: {imdb_err}')

            manual_note = f'（含手动{len(manual_rows)}部）' if manual_rows else ''
            result_msg = f'成功: 新增{added}部，跳过{skipped}部（已存在），删除{removed}部，共{len(new_df)}部{manual_note}'
            # 如实反映"豆瓣报告数 vs 实际入库数"的缺口，避免状态栏显示成功
            # 但实际少了几部（缺口由 douban 模块记录，见 _LAST_FETCH_GAP）
            try:
                result_msg += douban._format_gap_note(
                    len(movies),
                    douban._LAST_FETCH_GAP.get('claimed'),
                    int(douban._LAST_FETCH_GAP.get('gap') or 0),
                )
            except Exception:
                pass
            logger.info(f'[豆瓣自动同步] {result_msg}')
            _auto_sync_status['last_result'] = result_msg
            _auto_sync_status['last_time'] = get_beijing_time().strftime('%Y-%m-%d %H:%M:%S')

            # 更新配置中的最后同步时间
            try:
                douban.update_config(lambda cfg: cfg.update({
                    'last_sync_time': _auto_sync_status['last_time'],
                    'last_sync_result': result_msg,
                }))
            except Exception:
                pass

            # 豆瓣同步完成后刷新 Jellyfin 入库状态（已配置时）
            # 失败不影响同步结果
            try:
                jf_count = _refresh_jellyfin_status()
                if jf_count >= 0:
                    logger.info(f'[豆瓣自动同步] Jellyfin入库状态已刷新: {jf_count}部已入库')
            except Exception as jf_err:
                logger.warning(f'[豆瓣自动同步] Jellyfin状态刷新失败（不影响同步）: {jf_err}')

        except Exception as e:
            logger.error(f'[豆瓣自动同步] 异常: {e}', exc_info=True)
            _auto_sync_status['last_result'] = f'异常: {str(e)}'
            _auto_sync_status['last_time'] = get_beijing_time().strftime('%Y-%m-%d %H:%M:%S')
        finally:
            _auto_sync_status['running'] = False
    finally:
        _auto_sync_lock.release()

def _reschedule_auto_sync():
    """根据配置重新调度自动同步任务"""
    global scheduler
    if scheduler is None:
        return

    # 移除旧任务（如果存在）
    try:
        scheduler.remove_job('douban_auto_sync')
    except Exception:
        pass

    config = douban.load_config()
    enabled = config.get('auto_sync_enabled', False)
    cron_expr = config.get('auto_sync_cron', '0 3 * * *')

    if not enabled:
        logger.info('[豆瓣自动同步] 自动同步未启用')
        return

    trigger = _parse_cron_expr(cron_expr)
    if trigger is None:
        logger.warning(f'[豆瓣自动同步] cron表达式无效: {cron_expr}')
        return

    scheduler.add_job(
        _do_douban_auto_sync,
        trigger=trigger,
        id='douban_auto_sync',
        replace_existing=True,
        max_instances=1,
        coalesce=True,
    )
    logger.info(f'[豆瓣自动同步] 已启用，调度表达式: {cron_expr}')

@bp.route('/douban/auto_sync_config', methods=['GET', 'POST'])
def douban_auto_sync_config():
    """读取/配置豆瓣自动同步"""
    if request.method == 'GET':
        try:
            config = douban.load_config()
            return jsonify({
                'success': True,
                'config': {
                    'auto_sync_enabled': config.get('auto_sync_enabled', False),
                    'auto_sync_cron': config.get('auto_sync_cron', '0 3 * * *'),
                    'cache_full_refresh_days': config.get('cache_full_refresh_days', 7),
                    'last_sync_time': config.get('last_sync_time', ''),
                    'last_sync_result': config.get('last_sync_result', ''),
                    'running': _auto_sync_status['running'],
                }
            })
        except Exception as e:
            return jsonify({'success': False, 'message': str(e)})

    # POST: 更新配置
    try:
        enabled = request.form.get('enabled', '').lower() == 'true'
        cron_expr = (request.form.get('cron', '')).strip()

        # 验证 cron 表达式
        if enabled:
            if not cron_expr:
                return jsonify({'success': False, 'message': '请填写cron表达式'})
            trigger = _parse_cron_expr(cron_expr)
            if trigger is None:
                return jsonify({'success': False, 'message': 'cron表达式格式错误（应为5段：分 时 日 月 周）'})

        _days_raw = (request.form.get('cache_full_refresh_days', '') or '').strip()
        _days_val = None
        if _days_raw:
            try:
                _days_val = float(_days_raw)
            except ValueError:
                return jsonify({'success': False, 'message': '缓存刷新周期需为数字'})
            if not (0.5 <= _days_val <= 30):
                return jsonify({'success': False, 'message': '缓存刷新周期需在 0.5~30 天之间'})

        def _apply_cfg(cfg):
            cfg['auto_sync_enabled'] = enabled
            cfg['auto_sync_cron'] = cron_expr
            if _days_val is not None:
                cfg['cache_full_refresh_days'] = _days_val

        douban.update_config(_apply_cfg)

        # 重新调度
        _reschedule_auto_sync()

        status = '已启用' if enabled else '已关闭'
        logger.info(f'[豆瓣自动同步] 配置更新: {status}, cron={cron_expr}')
        return jsonify({'success': True, 'message': f'自动同步{status}'})
    except Exception as e:
        logger.error(f'[豆瓣自动同步] 配置失败: {e}')
        return jsonify({'success': False, 'message': str(e)})


@bp.route('/douban/auto_sync_now', methods=['POST'])
def douban_auto_sync_now():
    """手动触发一次自动同步"""
    if _auto_sync_status['running']:
        return jsonify({'success': False, 'message': '同步正在进行中，请稍候'})
    # 异步执行，避免请求超时
    import threading as _threading
    t = _threading.Thread(target=_do_douban_auto_sync, daemon=True)
    t.start()
    return jsonify({'success': True, 'message': '全量同步已启动，请在日志或状态页查看进度'})


@bp.route('/douban/cache_reset', methods=['POST'])
def douban_cache_reset():
    """丢弃观影列表缓存，下次同步强制全量重拉

    用于缺口导致同步中止后手工复位：删掉 douban_movies_cache.json 即可，
    不触碰电影库本身（movies_data.xlsx 不动）。
    """
    try:
        cache_file = douban._CACHE_FILE
        existed = os.path.exists(cache_file)
        if existed:
            os.remove(cache_file)
        logger.info(f'[豆瓣] 缓存已重置（{cache_file}，原文件{"已删除" if existed else "不存在"}），'
                    f'下次同步将强制全量拉取')
        return jsonify({'success': True,
                        'message': ('缓存已删除，下次同步将强制全量拉取'
                                    if existed else '缓存文件本来就不存在，下次同步即全量拉取')})
    except Exception as e:
        logger.error(f'[豆瓣] 缓存重置失败: {e}')
        return jsonify({'success': False, 'message': f'重置失败: {str(e)}'}), 500


@bp.route('/douban/auto_sync_status')
def douban_auto_sync_status():
    """查询自动同步状态"""
    try:
        config = douban.load_config()
        return jsonify({
            'success': True,
            'status': {
                'running': _auto_sync_status['running'],
                'last_time': _auto_sync_status['last_time'] or config.get('last_sync_time', ''),
                'last_result': _auto_sync_status['last_result'] or config.get('last_sync_result', ''),
                'enabled': config.get('auto_sync_enabled', False),
                'cron': config.get('auto_sync_cron', '0 3 * * *'),
            }
        })
    except Exception as e:
        return jsonify({'success': False, 'message': str(e)})
