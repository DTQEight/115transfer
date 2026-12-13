"""电影域：列表/搜索/增删改、详情聚合、TMDB ID 维护、海报与详情缓存。"""
import hashlib
import json
import os
import threading
import time
from typing import Any, Dict, Optional, Tuple

import pandas as pd
from flask import Blueprint, redirect, render_template, request, jsonify, send_file, url_for

import transfer_history
from media.tmdb import find_by_imdb_id, get_media_by_id, get_tmdb_api_key, identify_media
from core import *
from core import _subject_id

bp = Blueprint('movies', __name__)

# 详情 TMDB 磁盘缓存（跨重启生效）
_detail_tmdb_cache: Dict[str, Any] = {}
_detail_cache_loaded: bool = False
_detail_cache_lock: threading.Lock = threading.Lock()
# 详情缓存的"未命中"标记（缓存里存 None 表示查询过但没有结果）
_DETAIL_CACHE_MISS: Any = object()


@bp.route('/')
def index() -> str:
    page_num = request.args.get('page', 1)
    try:
        page_num = int(page_num)
    except ValueError:
        page_num = 1

    # 筛选参数：all(默认) / in(已入库) / out(未入库)
    lib_filter = (request.args.get('filter') or 'all').strip().lower()

    try:
        with data_lock:
            df = load_movies()

        if df.empty:
            return render_template('index.html', movies=[], current_page=0, all_page_nums=[], version=VERSION,
                                  stats={'total': 0, 'pages': 0, 'filled': 0, 'empty': 0, 'complete_rate': 0},
                                  current_filter='all')

        # 按入库状态筛选
        if lib_filter == 'in' and '已入库' in df.columns:
            df = df[df['已入库'].apply(lambda v: str(v).strip() == '是' if not pd.isna(v) else False)]
        elif lib_filter == 'out' and '已入库' in df.columns:
            df = df[df['已入库'].apply(lambda v: str(v).strip() != '是' if not pd.isna(v) else True)]
        else:
            lib_filter = 'all'

        if df.empty:
            return render_template('index.html', movies=[], current_page=0, all_page_nums=[], version=VERSION,
                                  stats={'total': 0, 'pages': 0, 'filled': 0, 'empty': 0, 'complete_rate': 0},
                                  current_filter=lib_filter)

        all_page_nums = sorted(df['页码'].unique())

        if page_num not in all_page_nums:
            if all_page_nums:
                page_num = all_page_nums[0]
            else:
                page_num = 0

        page_df = df[df['页码'] == page_num]
        movies = build_movie_list(page_df)

        # 计算统计数据
        total = len(df)
        page_count = len(all_page_nums)
        filled = 0
        empty = 0
        for _, row in df.iterrows():
            m = row['磁力链接']
            if pd.isna(m) or str(m).strip() == '':
                empty += 1
            else:
                filled += 1
        complete_rate = round(filled / total * 100, 1) if total > 0 else 0
        stats = {
            'total': total,
            'pages': page_count,
            'filled': filled,
            'empty': empty,
            'complete_rate': complete_rate,
        }

        return render_template('index.html',
                              movies=movies,
                              current_page=page_num,
                              all_page_nums=all_page_nums,
                              version=VERSION,
                              stats=stats,
                              current_filter=lib_filter)
    except Exception as e:
        logger.error(f'[首页] 加载数据失败: {e}', exc_info=True)
        return render_template('index.html', movies=[], current_page=0, all_page_nums=[], version=VERSION,
                              stats={'total': 0, 'pages': 0, 'filled': 0, 'empty': 0, 'complete_rate': 0},
                              current_filter='all',
                              error='加载数据失败，请检查日志'), 500

@bp.route('/search')
def search():
    keyword = request.args.get('keyword', '')

    try:
        with data_lock:
            df = load_movies()

        if not keyword or df.empty:
            return redirect(url_for('movies.index'))

        mask = df['电影名'].astype(str).str.lower().str.contains(keyword.lower(), na=False, regex=False)
        result_df = df[mask]
        movies = build_movie_list(result_df)

        return render_template('search.html', movies=movies, keyword=keyword, version=VERSION)
    except Exception as e:
        logger.error(f'[搜索] 失败 keyword={keyword}: {e}', exc_info=True)
        # 显示错误信息而非静默重定向，便于用户排查
        return render_template('search.html', movies=[], keyword=keyword, version=VERSION,
                              error=f'搜索失败，请重试'), 500

@bp.route('/add', methods=['POST'])
def add_movie():
    """手动添加电影：标记"来源=手动"，豆瓣自动同步会保留并始终排在豆瓣列表之后"""
    name = (request.form.get('name') or '').strip()
    magnet = (request.form.get('magnet') or '').strip()
    if not name:
        return jsonify({'success': False, 'message': '电影名不能为空'})
    if len(name) > 200:
        return jsonify({'success': False, 'message': '电影名过长（最多200字）'})
    if magnet and not magnet.startswith('magnet:'):
        return jsonify({'success': False, 'message': '磁力链接需以 magnet: 开头'})
    try:
        with data_lock:
            df = load_movies()
            per_page = 15
            idx = len(df)
            page = idx // per_page + 1
            new_row = {
                '序号': idx % per_page + 1,
                '页码': page,
                '电影名': name,
                '磁力链接': magnet,
                '保存时间': get_beijing_time().strftime('%Y-%m-%d %H:%M:%S'),
                '豆瓣链接': '',
                '已入库': '否',
                'IMDB_ID': '',
                'TMDB_ID': '',
                '来源': '手动',
            }
            df = pd.concat([df, pd.DataFrame([new_row])], ignore_index=True)
            save_movies(df)
        logger.info(f'[手动添加] {name} → 第{page}页（同步豁免）')
        return jsonify({'success': True, 'message': f'已添加「{name}」，位于第{page}页', 'page': page})
    except Exception as e:
        logger.error(f'[手动添加] 失败 {name}: {e}')
        return jsonify({'success': False, 'message': f'添加失败: {e}'})

@bp.route('/delete/<int:movie_id>', methods=['POST'])
def delete_movie(movie_id):
    page = request.args.get('page', type=int)
    # 豆瓣URL精确定位（同名电影独立入库后，(序号,页码)可能撞车）
    url_param = (request.args.get('url', '') or request.form.get('url', '')).strip()
    try:
        with data_lock:
            df = load_movies()

            if url_param and '豆瓣链接' in df.columns:
                mask = df['豆瓣链接'].astype(str) == url_param
            elif page is not None:
                mask = (df['序号'] == movie_id) & (df['页码'] == page)
            else:
                mask = df['序号'] == movie_id

            if not mask.any():
                return jsonify({'success': False, 'message': '电影记录不存在'})

            _ignored = []
            if '豆瓣链接' in df.columns:
                for _, _row in df[mask].iterrows():
                    if str(_row.get('来源') or '') == '豆瓣':
                        _sid = _subject_id(str(_row.get('豆瓣链接') or ''))
                        if _sid:
                            _ignored.append((_sid, str(_row.get('电影名') or '')))
            
            df = df[~mask]
            for pg in df['页码'].unique():
                m = df['页码'] == pg
                df.loc[m, '序号'] = range(1, m.sum() + 1)
            save_movies(df)
            for _sid, _nm in _ignored:
                add_ignore_subject(_sid, _nm)
        
        return jsonify({'success': True, 'message': '删除成功'})
    except Exception as e:
        return jsonify({'success': False, 'message': f'删除失败: {str(e)}'})

@bp.route('/update/<int:movie_id>', methods=['POST'])
def update_movie(movie_id):
    page = request.form.get('page', '').strip()
    name = request.form.get('name')
    magnet = request.form.get('magnet')
    # 豆瓣URL精确定位（同名电影独立入库后，(序号,页码)可能撞车）
    url_param = request.form.get('url', '').strip()

    try:
        with data_lock:
            df = load_movies()

            if not page and not url_param:
                return jsonify({'success': False, 'message': '页码不能为空'})

            try:
                page_int = int(page) if page else None
            except (ValueError, TypeError):
                return jsonify({'success': False, 'message': '页码必须是数字'})

            if url_param and '豆瓣链接' in df.columns:
                mask = df['豆瓣链接'].astype(str) == url_param
            elif page_int is not None:
                mask = (df['序号'] == movie_id) & (df['页码'] == page_int)
            else:
                mask = df['序号'] == movie_id
            if not mask.any():
                return jsonify({'success': False, 'message': '电影记录不存在'})
            
            if name is not None:
                df.loc[mask, '电影名'] = name
            if magnet is not None:
                df.loc[mask, '磁力链接'] = magnet
            df.loc[mask, '保存时间'] = get_beijing_time().strftime('%Y-%m-%d %H:%M:%S')
            
            save_movies(df)
        
        return jsonify({'success': True, 'message': '更新成功'})
    except Exception as e:
        return jsonify({'success': False, 'message': f'更新失败: {str(e)}'})

@bp.route('/reorder', methods=['POST'])
def reorder_movies():
    order = request.form.get('order', '')
    page = request.form.get('page', '')
    
    if not order or not page:
        return jsonify({'success': False, 'message': '排序数据不完整'})
    
    try:
        id_list = [int(x) for x in order.split(',')]
    except (ValueError, TypeError):
        return jsonify({'success': False, 'message': '排序数据格式错误'})
    
    try:
        page_num = int(page)
        with data_lock:
            df = load_movies()
            
            if df.empty:
                return jsonify({'success': False, 'message': '没有电影数据'})
            
            page_df = df[df['页码'] == page_num]
            other_df = df[df['页码'] != page_num]
            
            id_to_data = {}
            for _, row in page_df.iterrows():
                id_to_data[row['序号']] = row.to_dict()
            
            if not all(mid in id_to_data for mid in id_list):
                return jsonify({'success': False, 'message': '排序数据包含无效记录'})
            
            reordered_rows = [id_to_data[mid] for mid in id_list]
            for idx, row_data in enumerate(reordered_rows, 1):
                row_data['序号'] = idx
            
            reordered = pd.DataFrame(reordered_rows)
            df = pd.concat([other_df, reordered], ignore_index=True)
            save_movies(df)
        
        return jsonify({'success': True, 'message': '排序已保存'})
    except Exception as e:
        return jsonify({'success': False, 'message': f'排序失败: {str(e)}'})

@bp.route('/copy_magnet/<int:movie_id>/<int:page>')
def copy_magnet(movie_id, page):
    try:
        with data_lock:
            df = load_movies()
        
        row = df[(df['序号'] == movie_id) & (df['页码'] == page)]
        
        if not row.empty:
            magnet = row.iloc[0]['磁力链接']
            if not pd.isna(magnet) and str(magnet).strip() != '':
                return jsonify({'success': True, 'magnet': str(magnet)})
        
        return jsonify({'success': False, 'message': '磁力链接为空'})
    except Exception as e:
        return jsonify({'success': False, 'message': f'获取失败: {str(e)}'})

# ===== TMDB ID 批量同步 =====
_tmdb_sync_lock: threading.Lock = threading.Lock()
_tmdb_sync_status: Dict[str, Any] = {'running': False, 'last_summary': '', 'last_time': ''}


def _do_tmdb_sync(overwrite: bool = False) -> None:
    """后台按 IMDb 精确补齐 TMDB_ID（严格模式：无兜底名称匹配）。

    规则：
      - 仅对本地有 IMDB_ID 的条目调用 find_by_imdb_id（零歧义），取 tmdb_id + media_type。
      - **没有 IMDB_ID，或 IMDB_ID 在 TMDB 侧查不到 → 绝不走名称匹配**，只打日志由用户后续手动识别。
      - 写入格式：movie:xxx / tv:xxx 前缀，类型来自 TMDB find 端点的分桶判定。
    控制：
      - 每条 sleep 0.2s（find_by_imdb_id 有全局缓存，真实 HTTP 更慢）。
      - 每 50 部批量 save_movies；中途失败不会丢失已写入部分。
    """
    from media.tmdb import find_by_imdb_id, get_tmdb_api_key
    if not _tmdb_sync_lock.acquire(blocking=False):
        logger.info('[TMDB批量同步] 上一次同步仍在执行，跳过本次请求')
        return
    try:
        _tmdb_sync_status['running'] = True
        if not get_tmdb_api_key():
            logger.warning('[TMDB批量同步] 未配置 TMDB API Key，中止')
            return

        with data_lock:
            df = load_movies()
        if df.empty:
            logger.info('[TMDB批量同步] 电影列表为空，结束')
            return

        total = len(df)
        rows_idx: List[int] = []
        for i, r in df.iterrows():
            tid, _mt = parse_tmdb_id(r['TMDB_ID']) if ('TMDB_ID' in r.index and pd.notna(r['TMDB_ID'])) else ('', None)
            if tid and not overwrite:
                continue
            rows_idx.append(i)

        need = len(rows_idx)
        logger.info(f'[TMDB批量同步] 开始（严格IMDb模式，无兜底）: 共{total}部，待处理{need}部（overwrite={overwrite}）')

        imdb_ok = 0
        no_imdb_rows = []    # 本地无IMDb，需要用户手动
        imdb_miss_rows = []  # 有IMDb但TMDB查不到
        failed = 0
        updates: Dict[int, str] = {}
        COMMIT_EVERY = 50

        for pos, i in enumerate(rows_idx, start=1):
            r = df.iloc[i]
            name = str(r['电影名']) if pd.notna(r['电影名']) else ''
            douban_url = str(r['豆瓣链接']) if '豆瓣链接' in r.index and pd.notna(r['豆瓣链接']) else ''
            imdb_raw = str(r['IMDB_ID']) if 'IMDB_ID' in r.index and pd.notna(r['IMDB_ID']) else ''
            imdb_id = imdb_raw.strip() if imdb_raw and imdb_raw != 'N/A' else ''
            matched_tmdb_id = ''
            matched_type: Optional[str] = None

            if not imdb_id:
                no_imdb_rows.append((name, douban_url))
                failed += 1
            else:
                res, err = find_by_imdb_id(imdb_id)
                if res and res.get('tmdb_id'):
                    matched_tmdb_id = str(res['tmdb_id'])
                    matched_type = res.get('media_type') or None
                    imdb_ok += 1
                else:
                    imdb_miss_rows.append((name, imdb_id, err or '无结果', douban_url))
                    failed += 1

            if matched_tmdb_id:
                updates[i] = compose_tmdb_id(matched_tmdb_id, matched_type)

            # 进度日志（每100条或最后）
            if pos % 100 == 0 or pos == need:
                logger.info(f'[TMDB批量同步] 进度{pos}/{need} 写入{len(updates)} IMDb命中{imdb_ok} 失败{failed}')

            # 50条落盘
            if len(updates) >= COMMIT_EVERY:
                with data_lock:
                    df2 = load_movies()
                    if 'TMDB_ID' not in df2.columns:
                        df2['TMDB_ID'] = ''
                    for ri, val in updates.items():
                        if ri < len(df2):
                            df2.at[ri, 'TMDB_ID'] = val
                    save_movies(df2)
                    df = df2
                updates.clear()

            time.sleep(0.2)

        # 最终落盘
        if updates:
            with data_lock:
                df2 = load_movies()
                if 'TMDB_ID' not in df2.columns:
                    df2['TMDB_ID'] = ''
                for ri, val in updates.items():
                    if ri < len(df2):
                        df2.at[ri, 'TMDB_ID'] = val
                save_movies(df2)

        # —— 逐条日志输出两类待手动处理的清单（用户要求：无 IMDb/IMDb未命中 交给他手动）——
        if no_imdb_rows:
            logger.info(f'[TMDB批量同步] 无IMDb待手动识别 共{len(no_imdb_rows)}条（以下为完整清单）:')
            for n, url in no_imdb_rows:
                logger.info(f'[TMDB批量同步]   无IMDb: {n!r} | 豆瓣: {url}')
        else:
            logger.info('[TMDB批量同步] 无IMDb的条目: 0')

        if imdb_miss_rows:
            logger.info(f'[TMDB批量同步] 有IMDb但TMDB查不到 共{len(imdb_miss_rows)}条（以下为完整清单）:')
            for n, tid, err, url in imdb_miss_rows:
                logger.info(f'[TMDB批量同步]   IMDb未命中: {n!r} IMDb={tid} 原因={err} 豆瓣: {url}')
        else:
            logger.info('[TMDB批量同步] IMDb未命中的条目: 0')

        summary = (f'完成（严格IMDb模式，无名称兜底）: 待处理{need}/总{total} 写入{imdb_ok} 失败{failed}'
                   f' （无IMDb待手动{len(no_imdb_rows)} IMDb查不到{len(imdb_miss_rows)}）')
        logger.info(f'[TMDB批量同步] {summary}')
        _tmdb_sync_status['last_summary'] = summary
        _tmdb_sync_status['last_time'] = get_beijing_time().strftime('%Y-%m-%d %H:%M:%S')
    except Exception as e:
        logger.error(f'[TMDB批量同步] 异常: {e}', exc_info=True)
        _tmdb_sync_status['last_summary'] = '异常中止: ' + str(e)
        _tmdb_sync_status['last_time'] = get_beijing_time().strftime('%Y-%m-%d %H:%M:%S')
    finally:
        _tmdb_sync_status['running'] = False
        try:
            _tmdb_sync_lock.release()
        except RuntimeError:
            pass

# ===== TMDB ID 批量同步路由 =====
@bp.route('/movies/tmdb_sync', methods=['POST'])
def movies_tmdb_sync():
    """一键批量同步 TMDB ID（严格 IMDb 模式，无名称兜底）。

    Body / Form:
        mode: 'fill'     仅补缺失（已有 TMDB_ID 的跳过）—— 默认
              'refresh'  全量重新识别，覆盖已有 TMDB_ID
    运行规则:
        - 本地有 IMDB_ID → find_by_imdb_id 精确匹配，写入 movie:xxx / tv:xxx
        - 没有 IMDB_ID，或 IMDB 查不到 → **绝不做名称匹配**，统一输出 INFO 级清单日志（电影名+豆瓣链接），
          交由用户通过详情卡手动识别弹窗处理。
    进度通过 /logs 或 /movies/tmdb_sync_status 查看。
    """
    try:
        payload = request.get_json(silent=True) or request.form
        mode = (payload.get('mode') or 'fill').strip().lower() or 'fill'
        if mode not in ('fill', 'refresh'):
            return jsonify({'success': False, 'message': 'mode 必须是 fill 或 refresh'}), 400

        overwrite = (mode == 'refresh')

        import threading as _threading_local
        _threading_local.Thread(target=_do_tmdb_sync, args=(overwrite,), daemon=True).start()

        mode_label = '仅补缺失' if mode == 'fill' else '覆盖刷新'
        message = f'已启动后台批量同步 TMDB ID（严格 IMDb 模式，无名称兜底）。请到【实时日志】查看进度；无 IMDb / IMDb 未命中的条目会逐条打印清单，便于手动识别。（模式：{mode_label}）'
        return jsonify({
            'success': True,
            'message': message,
            'mode': mode,
        })
    except Exception as e:
        logger.error(f'[TMDB批量同步] 启动失败: {e}')
        return jsonify({'success': False, 'message': f'操作失败: {str(e)}'}), 500


@bp.route('/movies/tmdb_sync_status')
def movies_tmdb_sync_status():
    try:
        return jsonify({
            'success': True,
            'running': bool(_tmdb_sync_status.get('running')),
            'last_time': _tmdb_sync_status.get('last_time') or '',
            'last_summary': _tmdb_sync_status.get('last_summary') or '',
        })
    except Exception as e:
        return jsonify({'success': False, 'message': str(e)})

# ===== 转存历史 =====

@bp.route('/history/recent')
def history_recent():
    """获取最近转存记录"""
    try:
        limit = request.args.get('limit', 10, type=int)
        if limit < 1 or limit > 100:
            limit = 10
        records = transfer_history.get_recent(limit=limit)
        return jsonify({'success': True, 'records': records})
    except Exception as e:
        logger.error(f'[转存历史] 查询失败: {e}')
        return jsonify({'success': False, 'message': str(e), 'records': []})


@bp.route('/history/statistics')
def history_statistics():
    """获取转存统计数据"""
    try:
        stats = transfer_history.get_statistics()
        return jsonify({'success': True, 'statistics': stats})
    except Exception as e:
        logger.error(f'[转存历史] 统计失败: {e}')
        return jsonify({'success': False, 'message': str(e), 'statistics': {}})


@bp.route('/history/by_name/<path:movie_name>')
def history_by_name(movie_name: str):
    """按电影名查询转存历史"""
    try:
        records = transfer_history.get_by_name(movie_name, limit=20)
        return jsonify({'success': True, 'records': records})
    except Exception as e:
        logger.error(f'[转存历史] 按名查询失败: {e}')
        return jsonify({'success': False, 'message': str(e), 'records': []})


@bp.route('/tmdb/search')
def tmdb_search():
    """TMDB候选搜索（供手动识别：返回多个候选由用户点选）。

    Query:
        q: 电影名（必填）
        year: 年份（可选，辅助搜索）
        limit: 最大返回条数（默认10，最多20）
    Returns:
        { success: bool, candidates: [...] , message: err }
        candidates 元素见 media.tmdb.identify_media_candidates。
    """
    q = (request.args.get('q') or '').strip()
    year = (request.args.get('year') or '').strip() or None
    try:
        limit = max(1, min(20, int(request.args.get('limit') or 10)))
    except ValueError:
        limit = 10
    try:
        from media.tmdb import identify_media_candidates
        candidates, err = identify_media_candidates(q, year=year, limit=limit)
        if err:
            return jsonify({'success': False, 'message': err, 'candidates': []})
        return jsonify({'success': True, 'candidates': candidates})
    except Exception as e:
        logger.error(f'[TMDB搜索] 失败 q={q!r}: {e}')
        return jsonify({'success': False, 'message': str(e), 'candidates': []}), 500


@bp.route('/movie/<int:movie_id>/tmdb_id', methods=['POST'])
def save_movie_tmdb_id(movie_id: int):
    """按序号+页码+豆瓣链接定位电影行，写入 TMDB_ID 列（支持带类型前缀 tv:/movie:）。

    Body:
        page: 页码（int，因为每页序号从1重新编号，必传）
        douban_url: 豆瓣链接（可选：有值时优先作为定位键；手动添加的电影没有豆瓣链接，
                    此时按 序号+页码 定位）
        tmdb_id: 新的 TMDB ID（纯数字或空字符串清除）
        tmdb_type: 可选 'movie' | 'tv'；有值时拼成 "movie:xxx" / "tv:xxx" 前缀，
                   彻底解决 TMDB 电影/剧集同 ID 命名空间冲突。
    返回:
        { success, message, row_url }
    """
    try:
        payload = request.get_json(silent=True) or request.form
        page = payload.get('page')
        douban_url = (payload.get('douban_url') or '').strip()
        tmdb_id_raw = (payload.get('tmdb_id') or '').strip()
        tmdb_type = (payload.get('tmdb_type') or '').strip() or None
        if tmdb_type not in ('movie', 'tv'):
            tmdb_type = None
        if page is None:
            return jsonify({'success': False, 'message': '缺少定位参数（page）'}), 400
        try:
            page = int(page)
        except (ValueError, TypeError):
            return jsonify({'success': False, 'message': 'page 必须是数字'}), 400
        if tmdb_id_raw and not str(tmdb_id_raw).isdigit():
            return jsonify({'success': False, 'message': 'TMDB ID 必须是纯数字或留空'}), 400
        # 合成存储格式："movie:xxx" / "tv:xxx" / "xxx" / ""
        new_tmdb_id = compose_tmdb_id(tmdb_id_raw, tmdb_type) if tmdb_id_raw else ''

        with data_lock:
            df = load_movies()
            # 按 douban_url 定位（最强），兜底再按序号+页码
            idx = None
            for i, row in df.iterrows():
                row_url = str(row['豆瓣链接']) if '豆瓣链接' in row.index and not pd.isna(row['豆瓣链接']) else ''
                if row_url and row_url == douban_url:
                    idx = i
                    break
            if idx is None:
                for i, row in df.iterrows():
                    try:
                        if int(row['序号']) == int(movie_id) and int(row['页码']) == page:
                            idx = i
                            break
                    except (ValueError, TypeError):
                        pass
            if idx is None:
                return jsonify({'success': False, 'message': '未找到该电影，请刷新列表'}), 404

            if 'TMDB_ID' not in df.columns:
                df['TMDB_ID'] = ''
            df.at[idx, 'TMDB_ID'] = new_tmdb_id
            save_movies(df)
            actual_url = str(df.at[idx, '豆瓣链接']) if '豆瓣链接' in df.columns and pd.notna(df.at[idx, '豆瓣链接']) else ''
        logger.info(f'[TMDB手动识别] 已写入 TMDB_ID={new_tmdb_id or "清除"} (type={tmdb_type or "auto"}) 电影#{movie_id} 页{page} URL={douban_url}')
        return jsonify({'success': True,
                        'message': ('已写入 TMDB ID ' + tmdb_id_raw + ('（剧集）' if tmdb_type == 'tv' else '（电影）' if tmdb_type == 'movie' else '')) if tmdb_id_raw else '已清除手动 TMDB ID',
                        'row_url': actual_url})
    except Exception as e:
        logger.error(f'[TMDB手动识别] 写入失败 #{movie_id}: {e}')
        return jsonify({'success': False, 'message': str(e)}), 500


def _detail_cache_load() -> None:
    """惰性加载详情 TMDB 缓存文件（只读一次）"""
    global _detail_cache_loaded
    if _detail_cache_loaded:
        return
    _detail_cache_loaded = True
    try:
        if os.path.exists(DETAIL_TMDB_CACHE_FILE):
            with open(DETAIL_TMDB_CACHE_FILE, 'r', encoding='utf-8') as f:
                data = json.load(f)
            if isinstance(data, dict):
                _detail_tmdb_cache.update(data)
    except Exception as e:
        logger.debug(f'[电影详情] TMDB缓存读取失败: {e}')


def _detail_cache_get(key: str) -> Any:
    """取详情 TMDB 缓存

    返回 _DETAIL_CACHE_MISS 表示没有缓存或已过期；缓存命中“无结果”时原样返回 None。
    """
    with _detail_cache_lock:
        _detail_cache_load()
        item = _detail_tmdb_cache.get(key)
    if not item:
        return _DETAIL_CACHE_MISS
    if time.time() - float(item.get('ts', 0)) > DETAIL_TMDB_CACHE_TTL:
        return _DETAIL_CACHE_MISS
    return item.get('tmdb')


def _detail_cache_put(key: str, tmdb_info: Optional[Dict[str, Any]]) -> None:
    """写入详情 TMDB 缓存（含未命中结果，避免重复慢查询）"""
    with _detail_cache_lock:
        _detail_cache_load()
        _detail_tmdb_cache[key] = {'ts': time.time(), 'tmdb': tmdb_info}
        if len(_detail_tmdb_cache) > 3000:
            ordered = sorted(_detail_tmdb_cache.items(), key=lambda kv: kv[1].get('ts', 0))
            for k, _ in ordered[:1000]:
                _detail_tmdb_cache.pop(k, None)
        try:
            tmp = DETAIL_TMDB_CACHE_FILE + '.tmp'
            with open(tmp, 'w', encoding='utf-8') as f:
                json.dump(_detail_tmdb_cache, f, ensure_ascii=False)
            os.replace(tmp, DETAIL_TMDB_CACHE_FILE)
        except Exception as e:
            logger.debug(f'[电影详情] TMDB缓存写入失败: {e}')


def _poster_local_url(poster_path: str, size: str = 'w300') -> str:
    """把 TMDB 图片路径转为本地海报代理地址（首次下载后由本地直接返回）"""
    return f"/poster?f={str(poster_path).lstrip('/')}&size={size}"


@bp.route('/poster')
def tmdb_poster():
    """TMDB 海报本地代理 + 磁盘缓存：第一次从 TMDB 取，之后全部走本地文件"""
    f = (request.args.get('f') or '').strip().lstrip('/')
    size = (request.args.get('size') or 'w300').strip()
    if not f or '/' in f or '..' in f:
        return '', 404
    if size not in ('w92', 'w154', 'w185', 'w300', 'w342', 'w500', 'original'):
        size = 'w300'
    fname = f'{size}_{hashlib.md5(f.encode("utf-8")).hexdigest()}.jpg'
    path = os.path.join(POSTER_DIR, fname)
    if os.path.exists(path):
        return send_file(path, mimetype='image/jpeg', max_age=2592000, conditional=True)
    url = f'https://image.tmdb.org/t/p/{size}/{f}'
    content = b''
    try:
        import requests as _rq
        resp = _rq.get(url, timeout=15)
        if resp.status_code == 200:
            content = resp.content
        else:
            # 代理不通时退回直连
            resp = _rq.get(url, timeout=15, proxies={'http': None, 'https': None})
            if resp.status_code == 200:
                content = resp.content
            else:
                logger.debug(f'[海报] 下载失败 {resp.status_code} {url}')
    except Exception as e:
        logger.debug(f'[海报] 下载异常 {url}: {e}')
    if not content:
        return '', 404
    try:
        os.makedirs(POSTER_DIR, exist_ok=True)
        with open(path, 'wb') as fp:
            fp.write(content)
    except Exception as e:
        logger.debug(f'[海报] 缓存写入失败 {fname}: {e}')
    return send_file(path, mimetype='image/jpeg', max_age=2592000, conditional=True)


@bp.route('/movies/detail/<int:movie_id>')
def movies_detail(movie_id: int):
    """获取电影详情（聚合电影信息、TMDB信息、转存历史）

    返回:
        {
            'success': True,
            'movie': {id, page, name, magnet, save_time, is_empty},
            'tmdb': {url, year, rating} or None,
            'history': [...]
        }
    """
    try:
        with data_lock:
            df = load_movies()
        if df.empty:
            return jsonify({'success': False, 'message': '数据为空'}), 404

        # 定位优先级：豆瓣URL（唯一键，同名不串）> (序号,页码) > 序号
        # 序号是页内序号（每页从1开始），同名独立入库后仅靠(序号,页码)仍可能撞车，
        # 前端已传 douban_url 时优先按URL精确定位
        url_param = request.args.get('url', '').strip()
        page_param = request.args.get('page', '').strip()
        row = pd.DataFrame()
        if url_param and '豆瓣链接' in df.columns:
            row = df[df['豆瓣链接'].astype(str) == url_param]
        if row.empty and page_param:
            try:
                page_num = int(page_param)
                row = df[(df['序号'] == movie_id) & (df['页码'] == page_num)]
            except (ValueError, TypeError):
                row = df[df['序号'] == movie_id]
        if row.empty and not url_param:
            row = df[df['序号'] == movie_id]
        if row.empty:
            return jsonify({'success': False, 'message': '电影不存在'}), 404

        r = row.iloc[0]
        magnet = r['磁力链接']
        is_empty = pd.isna(magnet) or str(magnet).strip() == ''
        name = str(r['电影名']) if not pd.isna(r['电影名']) else ''
        magnet_str = '' if is_empty else str(magnet)

        movie = {
            'id': int(r['序号']),
            'page': int(r['页码']),
            'name': name,
            'magnet': magnet_str,
            'magnet_display': (magnet_str[:50] + '...') if len(magnet_str) > 50 else magnet_str,
            'is_empty': is_empty,
            'save_time': str(r['保存时间']) if not pd.isna(r['保存时间']) else '',
            'douban_url': str(r['豆瓣链接']) if '豆瓣链接' in r.index and not pd.isna(r['豆瓣链接']) else '',
        }

        # 转存历史
        history = transfer_history.get_by_name(name, limit=10)

        # TMDB 信息（可选，失败不影响主流程）
        tmdb_info = None
        ids_info = {'imdb_id': '', 'tmdb_id': ''}
        try:
            from media.tmdb import identify_media, get_tmdb_api_key, find_by_imdb_id, get_media_by_id
            # 先取本机编号（前端"手动识别TMDB"按钮显隐要用：TMDB 缺失即显示，不再要求两个都为空）
            imdb_id = ''
            tmdb_id = ''
            tmdb_media_type: Optional[str] = None
            if 'IMDB_ID' in r.index and not pd.isna(r['IMDB_ID']):
                raw = str(r['IMDB_ID']).strip()
                if raw and raw != 'N/A':
                    imdb_id = raw
            if 'TMDB_ID' in r.index and not pd.isna(r['TMDB_ID']):
                tid, mt = parse_tmdb_id(r['TMDB_ID'])
                if tid:
                    tmdb_id = tid
                    tmdb_media_type = mt
            # ids_info.tmdb_id 给前端 meta-chip 用：展示纯 ID；另外返回 tmdb_media_type 控制类型标签
            ids_info = {'imdb_id': imdb_id, 'tmdb_id': tmdb_id, 'tmdb_media_type': tmdb_media_type}

            # 详情 TMDB 信息走磁盘缓存：同一部片第二次打开直接命中，不再请求 TMDB
            cache_key = f'{imdb_id}|{tmdb_id}|{name}'
            cached = _detail_cache_get(cache_key)
            if cached is not _DETAIL_CACHE_MISS:
                tmdb_info = cached
            elif get_tmdb_api_key():
                result = None
                # 1. 优先按 IMDb 编号精确查询（零歧义，解决同名电影卡片串信息）
                if imdb_id:
                    result, _ = find_by_imdb_id(imdb_id)
                # 2. 再按本地 TMDB_ID 精确查询（手动识别，国产片无IMDb兜底）——**定向类型**，避免 tv/movie 同ID冲突
                if (not result or not result.get('poster_path')) and tmdb_id:
                    try:
                        res, _err = get_media_by_id(tmdb_id, media_type=tmdb_media_type)
                        if res:
                            result = res
                    except Exception:
                        result = None
                # 3. 两个 ID 都没时：退回按电影名搜索（仍可能误匹配，但比无海报好）
                if (not result or not result.get('poster_path')) and name and not imdb_id and not tmdb_id:
                    result, _ = identify_media(name)
                if result and result.get('poster_path'):
                    tmdb_info = {
                        'url': _poster_local_url(result['poster_path']),
                        'year': result.get('year', ''),
                        'rating': str(result.get('vote_average', '')) if result.get('vote_average') else '',
                        'overview': result.get('overview', ''),
                        'source': 'imdb' if imdb_id else ('tmdb' if tmdb_id else 'name'),
                        'tmdb_id': result.get('tmdb_id', ''),
                    }
                _detail_cache_put(cache_key, tmdb_info)
        except Exception as te:
            logger.debug(f'[电影详情] TMDB获取失败: {te}')

        return jsonify({
            'success': True,
            'movie': movie,
            'tmdb': tmdb_info,
            'ids': ids_info,
            'history': history,
        })
    except Exception as e:
        logger.error(f'[电影详情] 获取失败: {e}')
        return jsonify({'success': False, 'message': f'操作失败: {str(e)}'}), 500
