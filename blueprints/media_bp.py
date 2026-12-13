"""媒体整理域：115 目录扫描、TMDB 识别、分类整理、去前缀、无效文件清理。"""
from flask import Blueprint, render_template, request, jsonify, Response

import cloud115
from core import *

bp = Blueprint('media', __name__)


# ==================== 115网盘整理路由 ====================

from media.scanner import (scan_115_directory, get_directory_tree, strip_site_prefix,
                          scan_junk_files, JUNK_MAX_BYTES, strip_prefixes_recursive)
from media.tmdb import identify_media, identify_batch, get_tmdb_api_key, set_tmdb_api_key
from media.tmdb import _load_config as _tmdb_load_config
from media.classifier import classify, get_all_categories
from media.organizer import organize_files


@bp.route('/media/organize_root', methods=['GET'])
def media_get_organize_root():
    try:
        cfg = _tmdb_load_config()
        cid = cfg.get('organize_root_cid', '')
        name = cfg.get('organize_root_name', '')
        return jsonify({'success': True, 'cid': cid, 'name': name})
    except Exception as e:
        logger.error(f'[媒体] 获取整理根目录失败: {e}')
        return jsonify({'success': False, 'message': f'操作失败: {str(e)}'}), 500


@bp.route('/media/organize_root', methods=['POST'])
def media_set_organize_root():
    try:
        cid = request.form.get('cid', '').strip()
        name = request.form.get('name', '').strip()

        def _update(cfg):
            cfg['organize_root_cid'] = cid
            cfg['organize_root_name'] = name
        cloud115.update_config(_update)
        return jsonify({'success': True})
    except Exception as e:
        logger.error(f'[媒体] 设置整理根目录失败: {e}')
        return jsonify({'success': False, 'message': f'操作失败: {str(e)}'}), 500


@bp.route('/media')
def media_page():
    return render_template('media.html', version=VERSION)


@bp.route('/media/browse', methods=['GET'])
def media_browse():
    try:
        cid = request.args.get('cid', '0')
        success, msg, items = cloud115.list_files(cid, show_dir=1)
        if success:
            return jsonify({'success': True, 'items': items})
        return jsonify({'success': False, 'message': msg})
    except Exception as e:
        logger.error(f'[媒体] 浏览目录失败: {e}')
        return jsonify({'success': False, 'message': f'操作失败: {str(e)}'}), 500


@bp.route('/media/scan', methods=['POST'])
def media_scan():
    try:
        cid = request.form.get('cid', '0').strip()
        recursive = request.form.get('recursive', 'true').lower() == 'true'
        files = scan_115_directory(cid, recursive)
        return jsonify({'success': True, 'files': files, 'count': len(files)})
    except Exception as e:
        logger.error(f'[媒体] 扫描目录失败: {e}')
        return jsonify({'success': False, 'message': f'操作失败: {str(e)}'}), 500


@bp.route('/media/identify', methods=['POST'])
def media_identify():
    try:
        name = request.form.get('name', '').strip()
        year = request.form.get('year', '').strip()
        if not name:
            return jsonify({'success': False, 'message': '请输入名称'})
        year_int = int(year) if year.isdigit() else None
        result, err = identify_media(name, year_int)
        if err:
            logger.warning(f'[TMDB] 识别失败: name={name}, year={year_int}, err={err}')
            return jsonify({'success': False, 'message': err})
        primary, secondary = classify(result)
        logger.info(f'[TMDB] 识别成功: name={name} -> {result.get("title")} ({primary}/{secondary})')
        return jsonify({
            'success': True,
            'tmdb': result,
            'primary': primary,
            'secondary': secondary,
        })
    except Exception as e:
        logger.error(f'[媒体] 识别失败: {e}')
        return jsonify({'success': False, 'message': f'操作失败: {str(e)}'}), 500


@bp.route('/movies/posters', methods=['POST'])
def movies_posters():
    """批量获取电影海报 URL（用于封面墙视图）

    请求参数:
        names: JSON 字符串，电影名列表 ['电影名1', '电影名2', ...]

    返回:
        {
            'success': True,
            'posters': {'电影名1': {'url': '...', 'year': '2019'}, ...}
        }
    """
    import json as _json
    from media.tmdb import identify_media, get_tmdb_api_key

    # 未配置 TMDB API Key 时直接返回空，避免无效查询
    if not get_tmdb_api_key():
        return jsonify({'success': False, 'message': '未配置TMDB API Key', 'posters': {}})

    names_json = request.form.get('names', '[]')
    try:
        names: List[str] = _json.loads(names_json)
    except (ValueError, TypeError):
        return jsonify({'success': False, 'message': 'names 参数格式错误'}), 400

    if not isinstance(names, list) or len(names) == 0:
        return jsonify({'success': True, 'posters': {}})

    # 限制单次查询数量，避免请求过多
    if len(names) > 50:
        names = names[:50]

    posters: Dict[str, Dict[str, str]] = {}
    try:
        for name in names:
            if not name or not isinstance(name, str):
                continue
            result, err = identify_media(name)
            if result and result.get('poster_path'):
                posters[name] = {
                    'url': f"https://image.tmdb.org/t/p/w300{result['poster_path']}",
                    'year': result.get('year', ''),
                    'rating': str(result.get('vote_average', '')) if result.get('vote_average') else '',
                }
        return jsonify({'success': True, 'posters': posters})
    except Exception as e:
        logger.error(f'[电影海报] 批量获取失败: {e}')
        return jsonify({'success': False, 'message': f'操作失败: {str(e)}'}), 500


@bp.route('/media/identify_batch', methods=['POST'])
def media_identify_batch():
    """批量识别媒体（并发）"""
    import json as _json
    items_json = request.form.get('items', '[]')
    try:
        items = _json.loads(items_json)
    except Exception:
        return jsonify({'success': False, 'message': 'items参数格式错误'})

    if not items:
        return jsonify({'success': False, 'message': '无待识别项'})

    try:
        results = identify_batch(items, max_workers=5)
        # 整理结果，附加分类
        out = []
        for r in results:
            if r and r.get('success') and r.get('result'):
                tmdb = r['result']
                primary, secondary = classify(tmdb)
                out.append({
                    'success': True,
                    'tmdb': tmdb,
                    'primary': primary,
                    'secondary': secondary,
                })
            else:
                out.append({
                    'success': False,
                    'error': (r or {}).get('error', '未识别'),
                })
        success_count = sum(1 for x in out if x['success'])
        return jsonify({
            'success': True,
            'results': out,
            'count': len(out),
            'success_count': success_count,
        })
    except Exception as e:
        logger.error(f'[媒体] 批量识别失败: {e}')
        return jsonify({'success': False, 'message': f'操作失败: {str(e)}'}), 500


@bp.route('/media/search', methods=['POST'])
def media_search():
    """手动搜索TMDB，返回多个结果供选择。支持TMDB ID直接识别。"""
    try:
        query = request.form.get('query', '').strip()
        year = request.form.get('year', '').strip()
        if not query:
            return jsonify({'success': False, 'message': '请输入搜索名称'})
        year_int = int(year) if year.isdigit() else None

        # 如果输入是纯数字，当作TMDB ID直接查询
        if query.isdigit():
            from media.tmdb import get_media_by_id
            result, err = get_media_by_id(int(query))
            if result:
                primary, secondary = classify(result)
                result['primary'] = primary
                result['secondary'] = secondary
                return jsonify({'success': True, 'results': [result], 'count': 1})
            # ID查询失败，继续搜索
            pass

        from media.tmdb import search_multi
        results, err = search_multi(query, year=year_int)
        if err:
            return jsonify({'success': False, 'message': err})
        # 取前10个结果，补充详情
        output = []
        for r in results[:10]:
            media_type = r.get('media_type', 'movie')
            item = {
                'tmdb_id': r.get('id'),
                'media_type': media_type,
                'title': r.get('title') or r.get('name', ''),
                'original_title': r.get('original_title') or r.get('original_name', ''),
                'year': (r.get('release_date') or r.get('first_air_date') or '')[:4],
                'genres': [],
                'genre_ids': r.get('genre_ids', []),
                'original_language': r.get('original_language', ''),
                'production_countries': [],
                'poster_path': r.get('poster_path', ''),
                'vote_average': r.get('vote_average', 0),
            }
            primary, secondary = classify(item)
            item['primary'] = primary
            item['secondary'] = secondary
            output.append(item)
        return jsonify({'success': True, 'results': output, 'count': len(output)})
    except Exception as e:
        logger.error(f'[媒体] 搜索失败: {e}')
        return jsonify({'success': False, 'message': f'操作失败: {str(e)}'}), 500


@bp.route('/media/organize', methods=['POST'])
def media_organize():
    try:
        data = request.get_json(force=True, silent=True) or {}
        file_list = data.get('files', [])
        root_cid = data.get('root_cid', '0')
        source_cid = data.get('source_cid', '0')
        if not file_list:
            return jsonify({'success': False, 'message': '没有要整理的文件'})
        logger.info(f'[整理] 开始整理 {len(file_list)} 个文件, 根目录:{root_cid}, 源目录:{source_cid}')
        results = organize_files(file_list, root_cid, source_cid)
        success_count = len(results["success"])
        fail_count = len(results["failed"])
        logger.info(f'[整理] 完成: 成功 {success_count}, 失败 {fail_count}')
        if fail_count > 0:
            for f in results["failed"][:5]:
                logger.warning(f'[整理] 失败: {f.get("name", "")} - {f.get("reason", "")}')
        return jsonify({
            'success': True,
            'message': f'整理完成: 成功 {success_count} 个, 失败 {fail_count} 个',
            'results': results,
        })
    except Exception as e:
        logger.error(f'[媒体] 整理失败: {e}')
        return jsonify({'success': False, 'message': f'操作失败: {str(e)}'}), 500


@bp.route('/media/strip_prefix', methods=['POST'])
def media_strip_prefix():
    """去除文件夹名开头的站点前缀；apply=1 时真正调用115重命名"""
    try:
        data = request.get_json(force=True, silent=True) or {}
        items = data.get('items') or []
        apply_now = str(data.get('apply', '')).lower() in ('1', 'true', 'yes')

        changed = []
        for it in items[:500]:
            if it.get('kind', 'file') != 'dir':
                continue  # 只处理文件夹，里面的文件不改名
            fid = str(it.get('fid') or '').strip()
            name = (it.get('name') or '').strip()
            if not fid or not name:
                continue
            new_name = strip_site_prefix(name)
            if new_name and new_name != name:
                changed.append({
                    'fid': fid,
                    'kind': 'dir',
                    'name': name,
                    'new_name': new_name,
                })

        if not apply_now:
            return jsonify({'success': True, 'count': len(changed), 'items': changed})

        if not changed:
            return jsonify({'success': True, 'message': '没有需要重命名的条目', 'renamed': 0})

        logger.info(f'[去前缀] 开始重命名 {len(changed)} 项')
        ok, msg = cloud115.rename_files([(c['fid'], c['new_name']) for c in changed])
        if not ok:
            logger.warning(f'[去前缀] 重命名失败: {msg}')
            return jsonify({'success': False, 'message': msg, 'renamed': 0})
        logger.info(f'[去前缀] 重命名完成: {len(changed)} 项')
        return jsonify({'success': True, 'message': f'已重命名 {len(changed)} 项',
                        'renamed': len(changed), 'items': changed})
    except Exception as e:
        logger.error(f'[去前缀] 异常: {e}')
        return jsonify({'success': False, 'message': f'操作失败: {str(e)}'}), 500


@bp.route('/media/junk_files', methods=['POST'])
def media_junk_files():
    """查找/删除疑似无效的小文件；apply=1 且带 items 时真正删除"""
    try:
        data = request.get_json(force=True, silent=True) or {}
        apply_now = str(data.get('apply', '')).lower() in ('1', 'true', 'yes')

        if apply_now:
            targets = []
            for it in (data.get('items') or [])[:500]:
                fid = str(it.get('fid') or '').strip()
                if not fid:
                    continue
                pid = str(it.get('parent_id') or '0').strip() or '0'
                targets.append((fid, pid))
            if not targets:
                return jsonify({'success': False, 'message': '没有要删除的文件'})

            logger.info(f'[清理] 开始删除 {len(targets)} 个无效文件')
            ok, msg = cloud115.delete_files(targets)
            if not ok:
                logger.warning(f'[清理] 删除失败: {msg}')
                return jsonify({'success': False, 'message': msg, 'deleted': 0})
            logger.info(f'[清理] 删除完成: {len(targets)} 个')
            return jsonify({'success': True, 'message': f'已删除 {len(targets)} 个文件',
                            'deleted': len(targets)})

        cid = str(data.get('cid') or '0').strip() or '0'
        logger.info(f'[清理] 扫描无效文件, cid={cid}')
        files = scan_junk_files(cid)
        return jsonify({'success': True, 'items': files, 'count': len(files),
                        'max_bytes': JUNK_MAX_BYTES})
    except Exception as e:
        logger.error(f'[清理] 异常: {e}')
        return jsonify({'success': False, 'message': f'操作失败: {str(e)}'}), 500


@bp.route('/media/tmdb_key', methods=['GET'])
def media_get_tmdb_key():
    try:
        return jsonify({'success': True, 'key': get_tmdb_api_key()})
    except Exception as e:
        logger.error(f'[媒体] 获取TMDB Key失败: {e}')
        return jsonify({'success': False, 'message': f'操作失败: {str(e)}'}), 500


@bp.route('/media/tmdb_key', methods=['POST'])
def media_set_tmdb_key():
    try:
        key = request.form.get('key', '').strip()
        set_tmdb_api_key(key)
        return jsonify({'success': True, 'message': 'TMDB API Key 已保存'})
    except Exception as e:
        logger.error(f'[媒体] 设置TMDB Key失败: {e}')
        return jsonify({'success': False, 'message': f'操作失败: {str(e)}'}), 500


@bp.route('/media/categories', methods=['GET'])
def media_categories():
    try:
        categories = get_all_categories()
        return jsonify({'success': True, 'categories': categories})
    except Exception as e:
        logger.error(f'[媒体] 获取分类失败: {e}')
        return jsonify({'success': False, 'message': f'操作失败: {str(e)}'}), 500


@bp.route('/media/tree', methods=['GET'])
def media_tree():
    try:
        cid = request.args.get('cid', '0')
        try:
            depth = int(request.args.get('depth', '3'))
        except ValueError:
            depth = 3
        tree = get_directory_tree(cid, depth)
        return jsonify({'success': True, 'tree': tree})
    except Exception as e:
        logger.error(f'[媒体] 获取目录树失败: {e}')
        return jsonify({'success': False, 'message': f'操作失败: {str(e)}'}), 500

