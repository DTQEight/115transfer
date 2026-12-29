"""115 转存域：配置、单个/批量转存、任务状态、目录与会话路径、转存后维护。"""
import threading
import time
from datetime import timedelta

from flask import Blueprint, request, jsonify, Response

import cloud115
import transfer_history
from crypto_utils import encrypt
from media.scanner import scan_junk_files, strip_prefixes_recursive
from core import *

bp = Blueprint('cloud115', __name__)




@bp.route('/cloud115/config', methods=['GET'])
def cloud115_get_config():
    try:
        config = cloud115.load_config()
        cookie = config.get('cookie', '')
        # Cookie 掩码：始终只显示前后各4位，防止短Cookie泄露明文
        if cookie:
            if len(cookie) > 16:
                masked = cookie[:4] + '****' + cookie[-4:]
            else:
                masked = '****'
        else:
            masked = ''
        return jsonify({'success': True, 'cookie_masked': masked, 'has_cookie': bool(cookie)})
    except Exception as e:
        logger.error(f'[115] 加载配置失败: {e}')
        return jsonify({'success': False, 'message': '加载配置失败'}), 500


@bp.route('/cloud115/config', methods=['POST'])
def cloud115_set_config():
    try:
        cookie = request.form.get('cookie', '').strip()
        if not cookie:
            return jsonify({'success': False, 'message': 'Cookie不能为空'})

        def _update(cfg):
            cfg['cookie'] = encrypt(cookie)
        cloud115.update_config(_update)
        cloud115.invalidate_cookie_cache()
        return jsonify({'success': True, 'message': 'Cookie保存成功'})
    except Exception as e:
        logger.error(f'[115] 保存配置失败: {e}')
        return jsonify({'success': False, 'message': '保存配置失败'}), 500


@bp.route('/cloud115/verify', methods=['POST'])
def cloud115_verify():
    try:
        success, msg = cloud115.verify_cookie()
        return jsonify({'success': success, 'message': msg})
    except Exception as e:
        logger.error(f'[115] 验证Cookie失败: {e}')
        return jsonify({'success': False, 'message': f'操作失败: {str(e)}'}), 500


@bp.route('/cloud115/transfer/<int:movie_id>/<int:page>', methods=['POST'])
def cloud115_transfer(movie_id, page):
    try:
        # source=wishlist 时从独立想看 Excel 读取，与主页数据互不影响
        is_wish = (request.args.get('source') or request.form.get('source') or '') == 'wishlist'
        with data_lock:
            df = load_wishlist_movies() if is_wish else load_movies()

        row = df[(df['序号'] == movie_id) & (df['页码'] == page)]
        if row.empty:
            return jsonify({'success': False, 'message': '电影记录不存在'})

        movie_name = row.iloc[0]['电影名']
        magnet = row.iloc[0]['磁力链接']
        if pd.isna(magnet) or str(magnet).strip() == '':
            return jsonify({'success': False, 'message': '磁力链接为空'})

        # 获取或创建页码子目录（想看页用「想看第N页」，避免与主页目录混在一起）
        save_path = get_or_create_page_dir(page, '想看' if is_wish else '')
        success, msg = cloud115.add_offline_task(str(magnet), save_path_id=save_path)
        dir_name = f"{'想看' if is_wish else ''}第{page}页"
        dir_info = f'（保存到: {dir_name}）' if save_path else ''
        if success:
            logger.info(f'[转存] 成功: {movie_name} (ID:{movie_id}, 页:{page})')
            _schedule_auto_clean(save_path)
        else:
            logger.warning(f'[转存] 失败: {movie_name} - {msg}')
        # 记录转存历史
        try:
            transfer_history.add_record(
                movie_id=movie_id, page=page, movie_name=str(movie_name),
                magnet=str(magnet), success=success,
                message=msg + dir_info, source='wishlist' if is_wish else 'single'
            )
        except Exception as hist_err:
            logger.error(f'[转存历史] 记录失败: {hist_err}')
        return jsonify({'success': success, 'message': msg + dir_info})
    except Exception as e:
        logger.error(f'[转存] 异常: {str(e)}')
        return jsonify({'success': False, 'message': f'转存失败: {str(e)}'})


def get_or_create_page_dir(page_num, prefix=''):
    """获取或创建页码子目录，返回目录cid"""
    root_cid, root_name = cloud115.get_default_save_path()
    if not root_cid or root_cid == '0':
        return None  # 使用根目录

    dir_name = f'{prefix}第{page_num}页'
    # 先查找是否已存在
    success, msg, items = cloud115.list_files(root_cid, show_dir=1)
    if success:
        for item in items:
            if item.get('type') == 'dir' and item.get('name') == dir_name:
                return item['cid']

    # 不存在则创建
    success, msg = cloud115.create_dir(root_cid, dir_name)
    if success:
        success2, msg2, items = cloud115.list_files(root_cid, show_dir=1)
        if success2:
            for item in items:
                if item.get('type') == 'dir' and item.get('name') == dir_name:
                    return item['cid']
    return None


# ==================== 转存后自动处理（去前缀 + 清理无效小文件） ====================
# 转存后文件落地有延迟（离线任务下载完成才出现），分几次延迟扫描
AUTO_CLEAN_DELAYS: Tuple[int, ...] = (30, 300, 1200, 3600)  # 30秒 / 5 / 20 / 60 分钟后各执行一次


def _auto_strip_prefixes_in_dir(cid: str) -> None:
    """去掉指定目录下文件夹名的站点前缀（转存完成后自动执行，只改文件夹，不动文件）"""
    try:
        changed = strip_prefixes_recursive(cid)
    except Exception as e:
        logger.warning(f'[自动改名] 扫描失败 cid={cid}: {e}')
        return
    if not changed:
        logger.info(f'[自动改名] cid={cid} 未发现站点前缀')
        return
    for kind, fid, old_name, new_name in changed[:10]:
        logger.info(f'[自动改名] cid={cid} {kind} {old_name} -> {new_name}')
    logger.info(f'[自动改名] cid={cid} 已重命名 {len(changed)} 项')


def _clean_junk_in_dir(cid: str) -> None:
    """扫描并删除指定目录下的无效小文件（转存完成后自动执行）"""
    try:
        junk = scan_junk_files(cid)
    except Exception as e:
        logger.warning(f'[自动清理] 扫描失败 cid={cid}: {e}')
        return
    if not junk:
        logger.info(f'[自动清理] cid={cid} 未发现无效文件')
        return
    try:
        ok, msg = cloud115.delete_files([(j['fid'], j['parent_id']) for j in junk])
    except Exception as e:
        logger.warning(f'[自动清理] 删除异常 cid={cid}: {e}')
        return
    if ok:
        names = '、'.join(j['name'] for j in junk[:5])
        logger.info(f'[自动清理] cid={cid} 已删除 {len(junk)} 个无效文件: {names}')
    else:
        logger.warning(f'[自动清理] cid={cid} 删除失败: {msg}')


def _post_transfer_maintenance(cid: str) -> None:
    """转存完成后的自动处理：先清理无效小文件（含带前缀的广告文件），再去站点前缀；
    完成后联动 LitePan 执行 STRM 分支扫描"""
    _clean_junk_in_dir(cid)
    _auto_strip_prefixes_in_dir(cid)
    try:
        import litepan
        res = litepan.trigger_branch_scan(cid)
        if res.get('success'):
            logger.info(f'[LitePan] cid={cid} {res.get("message")}')
        elif not res.get('skipped'):
            logger.warning(f'[LitePan] cid={cid} 联动扫描未执行: {res.get("message")}')
    except Exception as e:
        logger.warning(f'[LitePan] cid={cid} 联动扫描异常: {e}')


def _resolve_clean_cid(save_path: Optional[str]) -> str:
    """转存目标目录：优先页面子目录，其次默认转存目录"""
    if save_path:
        return str(save_path)
    cid, _name = cloud115.get_default_save_path()
    return str(cid or '0')


def _schedule_auto_clean(save_path: Optional[str]) -> None:
    """转存成功后登记自动处理；根目录(0)不处理，避免全盘扫描"""
    cid = _resolve_clean_cid(save_path)
    if cid == '0':
        logger.info('[转存后处理] 转存目录为根目录，跳过自动处理')
        return
    if scheduler is None:
        logger.info('[转存后处理] 调度器未启动，跳过自动处理')
        return
    for delay in AUTO_CLEAN_DELAYS:
        try:
            scheduler.add_job(
                _post_transfer_maintenance, trigger='date',
                run_date=get_beijing_time() + timedelta(seconds=delay),
                args=[cid], id=f'auto_after_transfer_{cid}_{delay}',
                replace_existing=True, max_instances=1, coalesce=True,
            )
        except Exception as e:
            logger.warning(f'[转存后处理] 登记失败: {e}')
    logger.info(f'[转存后处理] 已登记目录 {cid} 的自动去前缀+清理（30秒/5/20/60 分钟后）')


@bp.route('/cloud115/batch_transfer', methods=['POST'])
def cloud115_batch_transfer():
    page = request.form.get('page', '')

    if not page:
        return jsonify({'success': False, 'message': '未指定页码'})

    try:
        page_num = int(page)
    except (ValueError, TypeError):
        return jsonify({'success': False, 'message': '页码格式错误'})

    # 获取或创建页码子目录（想看页用「想看第N页」）
    is_wish = (request.args.get('source') or request.form.get('source') or '') == 'wishlist'
    save_path = get_or_create_page_dir(page_num, '想看' if is_wish else '')

    try:
        with data_lock:
            df = load_wishlist_movies() if is_wish else load_movies()

        if df.empty:
            return jsonify({'success': False, 'message': '没有电影数据'})

        page_df = df[df['页码'] == page_num]
        magnets = []
        movie_map = {}  # magnet -> {movie_id, movie_name}
        for _, row in page_df.iterrows():
            magnet = row['磁力链接']
            if not pd.isna(magnet) and str(magnet).strip() != '':
                m = str(magnet)
                magnets.append(m)
                movie_map[m] = {
                    'movie_id': row['序号'],
                    'movie_name': str(row['电影名']) if not pd.isna(row['电影名']) else '',
                }

        if not magnets:
            return jsonify({'success': False, 'message': '当前页没有有效的磁力链接'})

        results = cloud115.batch_add_offline_tasks(magnets, save_path_id=save_path)
        success_count = sum(1 for r in results if r['success'])
        fail_count = len(results) - success_count
        dir_info = f"（保存到: {'想看' if is_wish else ''}第{page_num}页）" if save_path else ''
        logger.info(f'[批量转存] 页码:{page_num}, 成功:{success_count}, 失败:{fail_count}')
        if success_count:
            _schedule_auto_clean(save_path)
        # 记录转存历史
        try:
            transfer_history.add_batch_records(results, page=page_num, movie_map=movie_map,
                                              source='batch-wishlist' if is_wish else 'batch')
        except Exception as hist_err:
            logger.error(f'[转存历史] 批量记录失败: {hist_err}')
        return jsonify({
            'success': True,
            'message': f'批量转存完成: 成功 {success_count}, 失败 {fail_count}{dir_info}',
            'results': results
        })
    except Exception as e:
        return jsonify({'success': False, 'message': f'批量转存失败: {str(e)}'})


@bp.route('/cloud115/tasks', methods=['GET'])
def cloud115_tasks():
    try:
        page = request.args.get('page', 1)
        try:
            page = int(page)
        except (ValueError, TypeError):
            page = 1
        success, msg, tasks = cloud115.get_task_list(page)
        return jsonify({'success': success, 'message': msg, 'tasks': tasks})
    except Exception as e:
        logger.error(f'[115] 获取任务列表失败: {e}')
        return jsonify({'success': False, 'message': f'操作失败: {str(e)}'}), 500


@bp.route('/cloud115/dirs', methods=['GET'])
def cloud115_dirs():
    try:
        cid = request.args.get('cid', '0')
        success, msg, dirs = cloud115.get_dir_list(cid)
        return jsonify({'success': success, 'message': msg, 'dirs': dirs})
    except Exception as e:
        logger.error(f'[115] 获取目录列表失败: {e}')
        return jsonify({'success': False, 'message': f'操作失败: {str(e)}'}), 500


@bp.route('/cloud115/save_path', methods=['GET'])
def cloud115_get_save_path():
    try:
        path_id, path_name = cloud115.get_default_save_path()
        return jsonify({'success': True, 'path_id': path_id, 'path_name': path_name})
    except Exception as e:
        logger.error(f'[115] 获取保存路径失败: {e}')
        return jsonify({'success': False, 'message': f'操作失败: {str(e)}'}), 500


@bp.route('/cloud115/save_path', methods=['POST'])
def cloud115_set_save_path():
    try:
        path_id = request.form.get('path_id', '').strip() or '0'
        path_name = request.form.get('path_name', '').strip() or None
        cloud115.set_default_save_path(path_id, path_name)
        return jsonify({'success': True, 'message': '默认保存目录已更新'})
    except Exception as e:
        logger.error(f'[115] 设置保存路径失败: {e}')
        return jsonify({'success': False, 'message': f'操作失败: {str(e)}'}), 500

