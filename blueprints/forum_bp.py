"""论坛域：百度论坛磁链搜索、本地库/2bt0 聚合搜索、全站监控与定时任务。"""
import concurrent.futures
import threading
import time
import uuid

from apscheduler.triggers.cron import CronTrigger
from flask import Blueprint, render_template, request, jsonify, Response

import baidu_forum
import bt0_library
import cloud115
import forum_monitor
import moviepilot
import qbittorrent
import transfer_history
import wechat_work
from blueprints.cloud115_bp import _schedule_auto_clean
from core import *
from core import _parse_cron_expr

bp = Blueprint('forum', __name__)


# ===== 论坛电影搜索 =====

import baidu_forum
import bt0_library


@bp.route('/baidu')
def baidu_page():
    return render_template('baidu.html', version=VERSION)


@bp.route('/baidu/config', methods=['GET', 'POST'])
def baidu_config():
    if request.method == 'GET':
        try:
            config = baidu_forum.load_config()
            manual = config.get('manual_cookie', '') or ''
            bt0_base, bt0_key, bt0_enabled = bt0_library.get_settings()
            # 不返回密码与Cookie明文，前端只需知道是否已配置
            return jsonify({
                'success': True,
                'config': {
                    'username': config.get('username', ''),
                    'has_password': bool(config.get('password', '')),
                    'has_manual_cookie': bool(manual),
                    'manual_cookie_len': len(manual),
                    'manual_ua': config.get('manual_ua', ''),
                    'bt0_base_url': bt0_base,
                    'bt0_enabled': bt0_enabled,
                    'bt0_has_api_key': bool(bt0_key),
                }
            })
        except Exception as e:
            logger.error(f'[百度] 加载配置失败: {e}')
            return jsonify({'success': False, 'message': f'操作失败: {str(e)}'}), 500
    try:
        data = request.get_json(force=True, silent=True) or {}
        username = (data.get('username') or '').strip()
        password = (data.get('password') or '').strip()
        # manual_cookie 为 None 表示不修改；clear_cookie 为 True 表示清除
        manual_cookie = data.get('manual_cookie')
        manual_ua = data.get('manual_ua')
        clear_cookie = bool(data.get('clear_cookie'))
        # 2bt0 资源库配置（字段缺省表示不修改）
        bt0_base_url = data.get('bt0_base_url')
        bt0_api_key = data.get('bt0_api_key')
        bt0_enabled = data.get('bt0_enabled')
        has_manual = bool((manual_cookie or '').strip())
        forum_dirty = bool(
            username or password or has_manual or clear_cookie
            or manual_ua is not None
        )
        bt0_dirty = bool(
            bt0_base_url is not None or bt0_api_key is not None
            or bt0_enabled is not None
        )
        if not forum_dirty and not bt0_dirty:
            return jsonify({'success': False, 'message': '没有需要保存的配置'})
        if forum_dirty and not username and not has_manual and not (
                baidu_forum.load_config().get('manual_cookie') and not clear_cookie):
            return jsonify({'success': False, 'message': '请输入账号，或填写手动Cookie'})

        def _update(cfg):
            if username:
                cfg['username'] = username
            if password:
                cfg['password'] = password
                # 账号密码变更后清除旧的cookie缓存
                cfg.pop('cookies', None)
                cfg.pop('cookies_ts', None)
            if clear_cookie:
                cfg.pop('manual_cookie', None)
                cfg.pop('manual_ua', None)
            else:
                if (manual_cookie or '').strip():
                    cfg['manual_cookie'] = manual_cookie.strip()
                    # 手动Cookie优先，旧的账号密码登录缓存不再需要
                    cfg.pop('cookies', None)
                    cfg.pop('cookies_ts', None)
                if manual_ua is not None:
                    cfg['manual_ua'] = manual_ua.strip()
        if forum_dirty:
            baidu_forum.update_config(_update)
            # 立即生效：丢弃旧会话，下次调用按新配置重建
            baidu_forum._reset_session()

        if bt0_dirty:
            def _update_bt0(cfg):
                if bt0_base_url is not None and bt0_base_url.strip():
                    cfg['base_url'] = bt0_base_url.strip()
                if bt0_api_key is not None and bt0_api_key.strip():
                    cfg['api_key'] = bt0_api_key.strip()
                if bt0_enabled is not None:
                    cfg['enabled'] = bool(bt0_enabled)
            bt0_library.update_config(_update_bt0)
        return jsonify({'success': True, 'message': '配置已保存'})
    except Exception as e:
        logger.error(f'[百度] 保存配置失败: {e}')
        return jsonify({'success': False, 'message': f'操作失败: {str(e)}'}), 500


@bp.route('/baidu/test', methods=['POST'])
def baidu_test():
    try:
        s = baidu_forum._get_session()
        if baidu_forum._is_logged_in(s):
            return jsonify({'success': True, 'message': '登录成功'})
        return jsonify({'success': False, 'message': '登录态验证失败（cookies可能已失效），请稍后重试或在网页退出后重新登录'})
    except Exception as e:
        return jsonify({'success': False, 'message': str(e)})


@bp.route('/baidu/search_all', methods=['POST'])
def baidu_search_all():
    """一次性并行查询三个来源，供前端分 tab 展示（不分页）

    返回:
        {success, local: {...}, bt0: {...}, remote: {...}}
    每个来源结构与 /baidu/search 相同（results/total_count/source）。
    """
    keyword = (request.form.get('keyword') or '').strip()
    if not keyword:
        return jsonify({'success': False, 'message': '请输入搜索关键词'})

    # 只查询前端勾选的来源；未传时默认全部（兼容旧调用）
    all_sources = ('local', 'bt0', 'remote')
    raw_sources = (request.form.get('sources') or '').strip()
    selected = [s for s in all_sources if s in raw_sources.split(',')] if raw_sources else list(all_sources)
    if not selected:
        return jsonify({'success': False, 'message': '请至少选择一个搜索来源'})

    def _search_local():
        return forum_monitor.search_local_magnets(keyword, page=1, page_size=60)

    def _search_bt0():
        if not bt0_library.is_configured():
            return {'results': [], 'total_count': 0, 'source': 'bt0', 'disabled': True}
        first = bt0_library.search(keyword, page=1)
        results = list(first.get('results') or [])
        total_pages = first.get('total_pages') or 0
        page = 2
        # 页面不再翻页，多抓两页让用户在 tab 内滚动查看
        while results and page <= min(3, total_pages) and len(results) < 60:
            try:
                more = bt0_library.search(keyword, page=page)
            except Exception:
                break
            batch = more.get('results') or []
            if not batch:
                break
            results.extend(batch)
            page += 1
        return {'results': results[:60], 'total_count': first.get('total_count') or len(results),
                'source': 'bt0'}

    def _search_remote():
        result = baidu_forum.search(keyword, page=1)
        result.setdefault('source', 'remote')
        results = list(result.get('results') or [])
        # 论坛单页结果较少，再补一页，仍不做前端分页
        if results and (result.get('total_pages') or 0) > 1:
            try:
                more = baidu_forum.search(keyword, page=2)
                seen = {str(r.get('tid')) for r in results}
                results.extend([r for r in more.get('results') or [] if str(r.get('tid')) not in seen])
            except Exception:
                pass
        result['results'] = results[:40]
        return result

    out = {'success': True, 'keyword': keyword, 'sources': selected}
    for key in all_sources:
        if key not in selected:
            out[key] = {'results': [], 'total_count': 0, 'source': key, 'skipped': True}
    with concurrent.futures.ThreadPoolExecutor(max_workers=len(selected)) as pool:
        futures = {}
        if 'local' in selected:
            futures['local'] = pool.submit(_search_local)
        if 'bt0' in selected:
            futures['bt0'] = pool.submit(_search_bt0)
        if 'remote' in selected:
            futures['remote'] = pool.submit(_search_remote)
        for key, fut in futures.items():
            try:
                out[key] = fut.result(timeout=60)
            except Exception as e:
                logger.warning(f'[搜索] {key} 来源失败: {e}')
                out[key] = {'results': [], 'total_count': 0, 'source': key, 'error': str(e)}
    logger.info(
        f"[搜索] 关键词:{keyword} 来源:{','.join(selected)} 本地:{out['local'].get('total_count', 0)} "
        f"2bt0:{out['bt0'].get('total_count', 0)} 论坛:{out['remote'].get('total_count', 0)}")
    return jsonify(out)


@bp.route('/baidu/search', methods=['POST'])
def baidu_search():
    keyword = (request.form.get('keyword') or '').strip()
    page = request.form.get('page', '1').strip()
    page = int(page) if page.isdigit() else 1
    # source 参数：'local'（仅本地）/ 'remote'（仅论坛）/ 默认本地优先回退论坛
    source = (request.form.get('source') or '').strip()
    if not keyword:
        return jsonify({'success': False, 'message': '请输入搜索关键词'})
    try:
        if source == 'remote':
            # 强制论坛实时搜索
            result = baidu_forum.search(keyword, page=page)
            result.setdefault('source', 'remote')
            logger.info(f'[搜索] 关键词:{keyword}, 页:{page}, 强制论坛:{result.get("total_count", 0)}个')
            return jsonify({'success': True, **result})
        elif source == 'local':
            # 强制本地数据库搜索
            local_result = forum_monitor.search_local_magnets(keyword, page=page)
            logger.info(f'[搜索] 关键词:{keyword}, 页:{page}, 强制本地:{local_result.get("total_count", 0)}个')
            return jsonify({'success': True, **local_result})
        else:
            # 默认：本地优先 → 2bt0 局域网资源库 → 论坛实时搜索
            local_result = forum_monitor.search_local_magnets(keyword, page=page)
            if local_result.get('total_count', 0) > 0:
                logger.info(f'[搜索] 关键词:{keyword}, 页:{page}, 本地命中:{local_result.get("total_count", 0)}个')
                return jsonify({'success': True, **local_result})

            # 本地无磁力链接 → 回退 2bt0 资源库（局域网磁力库，结果自带 magnet）
            if bt0_library.is_configured():
                try:
                    bt0_result = bt0_library.search(keyword, page=page)
                    if bt0_result.get('total_count', 0) > 0:
                        logger.info(f'[搜索] 关键词:{keyword}, 页:{page}, 本地无结果，'
                                    f'回退2bt0资源库:{bt0_result.get("total_count", 0)}个')
                        return jsonify({'success': True, **bt0_result})
                    logger.info(f'[搜索] 关键词:{keyword}, 2bt0资源库无结果，继续回退论坛')
                except Exception as bt0_err:
                    # 资源库故障不应阻断论坛回退
                    logger.warning(f'[搜索] 2bt0资源库搜索失败: {bt0_err}')

            result = baidu_forum.search(keyword, page=page)
            result.setdefault('source', 'remote')
            logger.info(f'[搜索] 关键词:{keyword}, 页:{page}, 本地与资源库均无结果，回退论坛:{result.get("total_count", 0)}个')
            return jsonify({'success': True, **result})
    except Exception as e:
        logger.error(f'[搜索] 失败: {keyword} - {str(e)}')
        return jsonify({'success': False, 'message': str(e)})


@bp.route('/baidu/bt0/test', methods=['POST'])
def baidu_bt0_test():
    """测试 2bt0 资源库连通性"""
    try:
        ok, msg = bt0_library.test_connection()
        return jsonify({'success': ok, 'message': msg})
    except Exception as e:
        return jsonify({'success': False, 'message': str(e)})


def _magnet_from_bt0(title: str) -> Optional[Dict[str, Any]]:
    """按标题在 2bt0 资源库找一条磁力链接，未配置或未命中返回 None"""
    if not title or not bt0_library.is_configured():
        return None
    try:
        res = bt0_library.search(title, page=1)
    except Exception as e:
        logger.warning(f'[磁力] 2bt0 资源库查询失败: {e}')
        return None
    for item in res.get('results') or []:
        if item.get('magnet'):
            return {
                'magnet': item['magnet'],
                'magnets': item.get('magnets') or [{'magnet': item['magnet'], 'name': item.get('title', '')}],
                'name': item.get('title', ''),
                'source': 'bt0',
            }
    return None


# ===== PT 站点独立搜索 =====

_PT_CACHE: Dict[str, Any] = {}
_PT_CACHE_LOCK = threading.Lock()
_PT_CACHE_TTL = 1800
_PT_CACHE_MAX = 1200


def _pt_cache_put(candidate: Dict[str, Any]) -> str:
    cid = uuid.uuid4().hex[:24]
    now = time.time()
    with _PT_CACHE_LOCK:
        expired = [k for k, v in _PT_CACHE.items() if now - v[0] > _PT_CACHE_TTL]
        for k in expired:
            _PT_CACHE.pop(k, None)
        if len(_PT_CACHE) >= _PT_CACHE_MAX:
            oldest = sorted(_PT_CACHE.items(), key=lambda kv: kv[1][0])[:200]
            for k, _ in oldest:
                _PT_CACHE.pop(k, None)
        _PT_CACHE[cid] = (now, candidate)
    return cid


def _pt_cache_get(cid: str) -> Optional[Dict[str, Any]]:
    if not cid:
        return None
    with _PT_CACHE_LOCK:
        item = _PT_CACHE.get(cid)
        if not item:
            return None
        if time.time() - item[0] > _PT_CACHE_TTL:
            _PT_CACHE.pop(cid, None)
            return None
        return item[1]


def _fmt_size(num: Any) -> str:
    try:
        n = float(num)
    except (TypeError, ValueError):
        return ''
    if n <= 0:
        return ''
    for unit in ('B', 'KB', 'MB', 'GB', 'TB'):
        if n < 1024:
            return f'{n:.0f} {unit}' if unit == 'B' else f'{n:.2f} {unit}'
        n /= 1024
    return f'{n:.2f} PB'


def _pt_candidate_free(c: Dict[str, Any]) -> bool:
    try:
        dv = c.get('downloadvolumefactor')
        if dv is not None and float(dv) == 0:
            return True
    except (TypeError, ValueError):
        pass
    vf = str(c.get('volume_factor') or '')
    return '免费' in vf or 'free' in vf.lower()


@bp.route('/baidu/pt_search', methods=['POST'])
def baidu_pt_search():
    keyword = (request.form.get('keyword') or '').strip()
    if not keyword:
        return jsonify({'success': False, 'message': '请输入搜索关键词'})
    if len(keyword) > 100:
        keyword = keyword[:100]
    if not moviepilot.is_configured():
        return jsonify({'success': False, 'message': '未启用或未配置 MoviePilot PT 搜索，请先到「订阅 → 设置」中配置'})
    try:
        raw = moviepilot.search_title(keyword, mtype='movie', page=1)
    except Exception as e:
        logger.error(f'[PT搜索] MoviePilot 搜索失败: {e}')
        return jsonify({'success': False, 'message': f'PT 搜索失败: {e}'})

    sites: Dict[str, List[Dict[str, Any]]] = {}
    total = 0
    for cand in (raw or []):
        if not isinstance(cand, dict):
            continue
        title = str(cand.get('title') or '').strip()
        if not title:
            continue
        site_name = str(cand.get('site_name') or cand.get('site') or '未知站点').strip() or '未知站点'
        try:
            seeders = int(cand.get('seeders') or 0)
        except (TypeError, ValueError):
            seeders = 0
        size = str(cand.get('size') or '').strip() or _fmt_size(cand.get('size_bytes'))
        page_url = str(cand.get('page_url') or '').strip()
        cid = _pt_cache_put(cand)
        item = {
            'cid': cid,
            'title': title,
            'site_name': site_name,
            'size': size,
            'seeders': seeders,
            'category': str(cand.get('category') or ''),
            'description': str(cand.get('description') or '')[:260],
            'page_url': page_url,
            'free': _pt_candidate_free(cand),
        }
        sites.setdefault(site_name, []).append(item)
        total += 1

    site_list = [
        {'site_name': name, 'count': len(items), 'results': items}
        for name, items in sites.items()
    ]
    site_list.sort(key=lambda x: (-x['count'], x['site_name']))
    logger.info(f'[PT搜索] 关键词「{keyword}」命中 {total} 条，站点 {len(site_list)} 个')
    return jsonify({
        'success': True,
        'keyword': keyword,
        'total': total,
        'sites': site_list,
        'qb_configured': qbittorrent.is_configured(),
    })


@bp.route('/baidu/pt_download', methods=['POST'])
def baidu_pt_download():
    cid = (request.form.get('cid') or '').strip()
    candidate = _pt_cache_get(cid)
    if not candidate:
        return jsonify({'success': False, 'message': '搜索结果已过期，请重新搜索后再试'})
    if not qbittorrent.is_configured():
        return jsonify({'success': False, 'message': '未配置 qBittorrent，请先到「订阅 → 设置」中配置'})
    try:
        prepared = moviepilot.prepare_torrent(candidate)
    except Exception as e:
        logger.error(f'[PT搜索] 拉取种子失败: {e}')
        return jsonify({'success': False, 'message': f'拉取 PT 种子失败: {e}'})
    if not prepared or not prepared.get('bytes'):
        return jsonify({'success': False, 'message': '拉取 PT 种子失败，请检查站点 Cookie、代理或稍后重试'})
    ok, msg = qbittorrent.add_torrent_bytes(
        prepared.get('bytes') or b'',
        infohash=str(prepared.get('infohash') or ''),
        filename=(str(prepared.get('infohash') or 'pt') + '.torrent'),
    )
    if ok:
        logger.info(f'[PT搜索] 已提交 qBittorrent: {candidate.get("title")} '
                    f'({candidate.get("site_name") or ""})')
    return jsonify({'success': ok, 'message': msg})


def _resolve_magnet(tid: str, title: str = '') -> Dict[str, Any]:
    """统一取链顺序：本地数据库 → 2bt0 资源库 → 论坛实时"""
    magnets = forum_monitor.get_local_thread_magnets(tid)
    if magnets:
        logger.info(f'[磁力] 帖子:{tid}, 本地缓存命中 {len(magnets)} 条')
        return {
            'magnet': magnets[0].get('magnet', ''),
            'magnets': magnets,
            'name': magnets[0].get('name', ''),
            'source': 'local',
        }
    bt0_hit = _magnet_from_bt0(title)
    if bt0_hit:
        logger.info(f'[磁力] 帖子:{tid}, 本地无缓存, 2bt0 资源库命中: {bt0_hit["name"][:40]}')
        return bt0_hit
    logger.info(f'[磁力] 帖子:{tid}, 本地与资源库均未命中, 回退论坛')
    result = baidu_forum.get_magnet_from_thread(tid)
    result.setdefault('source', 'remote')
    return result


@bp.route('/baidu/magnet', methods=['POST'])
def baidu_magnet():
    tid = (request.form.get('tid') or '').strip()
    title = (request.form.get('title') or '').strip()
    if not tid:
        return jsonify({'success': False, 'message': '缺少帖子ID'})
    # 2bt0 资源库条目用的是合成 tid，不存在于论坛，直接给出明确提示
    if tid.isdigit() and int(tid) >= 900000000:
        return jsonify({'success': False, 'message': '该条目来自 2bt0 资源库，磁力链接已在搜索结果的条目中展示'})
    try:
        result = _resolve_magnet(tid, title)
        logger.info(f'[磁力] 帖子:{tid}, 获取成功, 来源:{result.get("source")}')
        return jsonify({'success': True, **result})
    except Exception as e:
        logger.error(f'[磁力] 帖子:{tid}, 失败: {str(e)}')
        return jsonify({'success': False, 'message': str(e)})


@bp.route('/baidu/batch_magnets', methods=['POST'])
def baidu_batch_magnets():
    """批量取链：逐条按 本地数据库 → 2bt0 资源库 → 论坛 的顺序解析"""
    items_raw = (request.form.get('items') or '').strip()
    if not items_raw:
        return jsonify({'success': False, 'message': '缺少待获取列表'})
    try:
        items = json.loads(items_raw)
    except (ValueError, TypeError):
        return jsonify({'success': False, 'message': '参数格式错误'})
    if not isinstance(items, list) or not items:
        return jsonify({'success': False, 'message': '待获取列表为空'})
    if len(items) > 30:
        return jsonify({'success': False, 'message': '单次最多30个'})

    start = time.time()
    success: List[Dict[str, Any]] = []
    failed: List[Dict[str, Any]] = []
    pending: List[Tuple[str, str]] = []
    for it in items:
        tid = str(it.get('tid') or '').strip()
        title = str(it.get('title') or '').strip()
        if not tid:
            continue
        # 资源库条目使用合成 tid，本身已带磁力，无需再取
        if tid.isdigit() and int(tid) >= 900000000:
            failed.append({'tid': tid, 'error': '资源库条目，磁力已在结果中展示'})
            continue
        magnets = forum_monitor.get_local_thread_magnets(tid)
        if magnets:
            success.append({
                'tid': tid,
                'magnet': magnets[0].get('magnet', ''),
                'name': magnets[0].get('name', ''),
                'source': 'local',
            })
        else:
            pending.append((tid, title))

    still: List[str] = []
    for tid, title in pending:
        hit = _magnet_from_bt0(title)
        if hit:
            success.append({'tid': tid, 'magnet': hit['magnet'], 'name': hit.get('name', ''), 'source': 'bt0'})
        else:
            still.append(tid)

    if still:
        try:
            remote = baidu_forum.batch_get_magnets(still, max_workers=6)
            success.extend(remote.get('success') or [])
            failed.extend(remote.get('failed') or [])
        except Exception as e:
            for tid in still:
                failed.append({'tid': tid, 'error': str(e)})

    cost = round(time.time() - start, 1)
    logger.info(
        f'[批量磁力] 共:{len(items)}, 成功:{len(success)}, 失败:{len(failed)}, '
        f'本地/资源库命中:{sum(1 for m in success if m.get("source") in ("local", "bt0"))}, 耗时:{cost}s'
    )
    return jsonify({
        'success': True,
        'magnets': success,
        'failed': failed,
        'total': len(items),
        'cost': cost,
    })


@bp.route('/baidu/save', methods=['POST'])
def baidu_save():
    """获取磁力链接并添加到115离线下载"""
    tid = (request.form.get('tid') or '').strip()
    magnet = (request.form.get('magnet') or '').strip()
    title = (request.form.get('title') or '').strip()
    try:
        if not magnet:
            # 没有直接传磁力链接，按 本地 → 2bt0 → 论坛 的顺序取链
            if not tid:
                return jsonify({'success': False, 'message': '缺少帖子ID或磁力链接'})
            result = _resolve_magnet(tid, title)
            magnet = result['magnet']
        success, msg = cloud115.add_offline_task(magnet)
        if success:
            _schedule_auto_clean(None)
        # 记录转存历史
        try:
            transfer_history.add_record(
                movie_id='', page='', movie_name='', magnet=magnet,
                success=success, message=msg, source='baidu'
            )
        except Exception:
            pass
        return jsonify({'success': success, 'message': msg, 'magnet': magnet})
    except Exception as e:
        return jsonify({'success': False, 'message': str(e)})


# ===== 论坛全论坛监控 =====

import forum_monitor


def _reschedule_forum_monitor() -> None:
    """根据配置重新调度论坛增量监控任务"""
    global scheduler
    if scheduler is None:
        return
    try:
        scheduler.remove_job('forum_monitor_auto')
    except Exception:
        pass
    try:
        cfg = forum_monitor.get_monitor_config()
        if not cfg['enabled']:
            logger.info('[论坛监控] 自动监控未启用')
            return
        trigger = _parse_cron_expr(cfg['cron'])
        if trigger is None:
            logger.warning(f'[论坛监控] cron表达式无效: {cfg["cron"]}')
            return
        scheduler.add_job(
            _do_forum_monitor_auto,
            trigger=trigger,
            id='forum_monitor_auto',
            replace_existing=True,
            max_instances=1,
            coalesce=True,
        )
        logger.info(f'[论坛监控] 已启用，调度表达式: {cfg["cron"]}')
    except Exception as e:
        logger.error(f'[论坛监控] 调度失败: {e}')


def _do_forum_monitor_auto() -> None:
    """定时增量监控执行函数（由 APScheduler 调用）"""
    try:
        logger.info('[论坛监控] 定时增量任务开始')
        result = forum_monitor.run_incremental()
        if result.get('success'):
            logger.info(f'[论坛监控] 定时增量完成: 新增{result.get("total_new", 0)}帖，'
                        f'下载{result.get("total_seeds", 0)}种子')
        else:
            logger.warning(f'[论坛监控] 定时增量失败: {result.get("message", "")}')
    except Exception as e:
        logger.error(f'[论坛监控] 定时增量异常: {e}')


def _do_forum_monitor_progress_push() -> None:
    """定时推送论坛监控进度到微信（每2小时触发）

    只在有任务运行时推送，避免无意义的空消息。
    """
    try:
        text = forum_monitor.build_progress_report()
        if not text:
            # 没有任务运行，不推送
            return
        ok, msg = wechat_work.send_wechat_message(text)
        if ok:
            logger.info('[论坛监控] 微信进度推送成功')
        else:
            logger.warning(f'[论坛监控] 微信进度推送失败: {msg}')
    except Exception as e:
        logger.error(f'[论坛监控] 微信进度推送异常: {e}')


def _reschedule_forum_monitor_progress_push() -> None:
    """注册/刷新"每2小时推送监控进度到微信"的定时任务

    固定 cron: 0 */2 * * *（每2小时整点触发）
    """
    global scheduler
    if scheduler is None:
        return
    try:
        scheduler.remove_job('forum_monitor_progress_push')
    except Exception:
        pass
    try:
        trigger = CronTrigger(hour='*/2', minute=0, timezone='Asia/Shanghai')
        scheduler.add_job(
            _do_forum_monitor_progress_push,
            trigger=trigger,
            id='forum_monitor_progress_push',
            replace_existing=True,
            max_instances=1,
            coalesce=True,
        )
        logger.info('[论坛监控] 已启用每2小时微信进度推送')
    except Exception as e:
        logger.error(f'[论坛监控] 微信进度推送调度失败: {e}')


@bp.route('/baidu/monitor_config', methods=['GET', 'POST'])
def baidu_monitor_config() -> Union[Response, Tuple[Response, int]]:
    """读取/配置论坛监控"""
    if request.method == 'GET':
        try:
            cfg = forum_monitor.get_monitor_config()
            return jsonify({
                'success': True,
                'config': {
                    'enabled': cfg['enabled'],
                    'cron': cfg['cron'],
                    'page_delay': cfg['page_delay'],
                    'thread_delay': cfg['thread_delay'],
                    'max_pages_per_run': cfg['max_pages_per_run'],
                    'concurrent_threads': cfg['concurrent_threads'],
                    'last_full_crawl_at': cfg['last_full_crawl_at'],
                    'last_incremental_at': cfg['last_incremental_at'],
                    'running': forum_monitor.get_status()['running'],
                }
            })
        except Exception as e:
            logger.error(f'[论坛监控] 读取配置失败: {e}')
            return jsonify({'success': False, 'message': str(e)}), 500

    # POST: 更新配置
    try:
        cfg = forum_monitor.get_monitor_config()
        cfg['enabled'] = request.form.get('enabled', '').lower() == 'true'
        cron_expr = (request.form.get('cron', '')).strip()
        if cfg['enabled']:
            if not cron_expr:
                return jsonify({'success': False, 'message': '请填写cron表达式'}), 400
            if _parse_cron_expr(cron_expr) is None:
                return jsonify({'success': False, 'message': 'cron表达式格式错误（应为5段：分 时 日 月 周）'}), 400
        cfg['cron'] = cron_expr
        # 限流参数（带范围校验）
        try:
            cfg['page_delay'] = max(0.5, float(request.form.get('page_delay', cfg['page_delay'])))
            cfg['thread_delay'] = max(0.0, float(request.form.get('thread_delay', cfg['thread_delay'])))
            cfg['max_pages_per_run'] = max(1, int(request.form.get('max_pages_per_run', cfg['max_pages_per_run'])))
            cfg['concurrent_threads'] = max(1, int(request.form.get('concurrent_threads', cfg['concurrent_threads'])))
        except (ValueError, TypeError) as ve:
            return jsonify({'success': False, 'message': f'限流参数错误: {ve}'}), 400

        forum_monitor.save_monitor_config(cfg)
        _reschedule_forum_monitor()
        status = '已启用' if cfg['enabled'] else '已关闭'
        logger.info(f'[论坛监控] 配置更新: {status}, cron={cron_expr}')
        return jsonify({'success': True, 'message': f'监控{status}'})
    except Exception as e:
        logger.error(f'[论坛监控] 配置失败: {e}')
        return jsonify({'success': False, 'message': str(e)}), 500


@bp.route('/baidu/monitor_status')
def baidu_monitor_status() -> Response:
    """查询监控运行状态"""
    try:
        status = forum_monitor.get_status()
        stats = forum_monitor.get_statistics()
        cfg = forum_monitor.get_monitor_config()
        return jsonify({
            'success': True,
            'status': status,
            'statistics': stats,
            'config': {
                'enabled': cfg['enabled'],
                'cron': cfg['cron'],
                'last_full_crawl_at': cfg['last_full_crawl_at'],
                'last_incremental_at': cfg['last_incremental_at'],
            }
        })
    except Exception as e:
        logger.error(f'[论坛监控] 状态查询失败: {e}')
        return jsonify({'success': False, 'message': str(e)}), 500


@bp.route('/baidu/monitor_full', methods=['POST'])
def baidu_monitor_full() -> Response:
    """手动触发全量拉取（后台异步执行）"""
    try:
        # 仅检查主任务锁（全量/二次拉取互斥），不阻止增量监控
        if forum_monitor.get_status()['running']:
            return jsonify({'success': False, 'message': '主任务已在运行（全量/二次拉取），请先取消'})
        import threading as _threading
        t = _threading.Thread(target=forum_monitor.run_full_crawl, daemon=True)
        t.start()
        return jsonify({'success': True, 'message': '全量拉取已启动，请在状态页查看进度'})
    except Exception as e:
        logger.error(f'[论坛监控] 启动全量失败: {e}')
        return jsonify({'success': False, 'message': str(e)}), 500


@bp.route('/baidu/monitor_incremental', methods=['POST'])
def baidu_monitor_incremental() -> Response:
    """手动触发增量监控（后台异步执行，与主任务独立）"""
    try:
        # 增量监控独立锁，不检查主任务状态：全量拉取中也可启动增量
        if forum_monitor.get_status().get('incremental', {}).get('running'):
            return jsonify({'success': False, 'message': '增量监控已在运行'})
        import threading as _threading
        t = _threading.Thread(target=forum_monitor.run_incremental, daemon=True)
        t.start()
        return jsonify({'success': True, 'message': '增量监控已启动，请在状态页查看进度'})
    except Exception as e:
        logger.error(f'[论坛监控] 启动增量失败: {e}')
        return jsonify({'success': False, 'message': str(e)}), 500


@bp.route('/baidu/monitor_cancel', methods=['POST'])
def baidu_monitor_cancel() -> Response:
    """取消正在运行的监控任务

    支持参数 target: 'main'(默认) / 'incremental' / 'all'
    """
    try:
        target = (request.form.get('target') or 'main').strip()
        if target not in ('main', 'incremental', 'all'):
            target = 'main'
        cancelled = forum_monitor.cancel(target)
        if cancelled:
            logger.info(f'[论坛监控] 用户请求取消任务: {target}')
            return jsonify({'success': True, 'message': '已请求取消，任务将在下一次循环检查时停止'})
        return jsonify({'success': False, 'message': '当前没有运行中的监控任务'})
    except Exception as e:
        logger.error(f'[论坛监控] 取消失败: {e}')
        return jsonify({'success': False, 'message': str(e)}), 500


@bp.route('/baidu/monitor_recheck_all', methods=['POST'])
def baidu_monitor_recheck_all() -> Response:
    """全量二次拉取所有无种子帖子（后台异步执行）

    请求体（JSON）: {'delay': 3}  可选帖间延迟，默认3秒
    """
    try:
        if forum_monitor.get_status()['running']:
            return jsonify({'success': False, 'message': '已有监控任务在运行，请先取消'})
        delay = 3.0
        if request.is_json:
            data = request.get_json() or {}
            try:
                delay = float(data.get('delay') or 3)
            except (ValueError, TypeError):
                delay = 3.0
        delay = max(0.5, min(delay, 30))
        import threading as _threading
        t = _threading.Thread(target=forum_monitor.run_recheck_all_no_seeds, args=(delay,), daemon=True)
        t.start()
        return jsonify({'success': True, 'message': '全量二次拉取已启动，请在状态页查看进度'})
    except Exception as e:
        logger.error(f'[论坛监控] 启动全量二次拉取失败: {e}')
        return jsonify({'success': False, 'message': str(e)}), 500


@bp.route('/baidu/monitor_backfill_magnets', methods=['POST'])
def baidu_monitor_backfill_magnets() -> Response:
    """补齐历史帖子的磁力链接（后台异步执行，纯本地操作不访问论坛）"""
    try:
        if forum_monitor.get_status()['running']:
            return jsonify({'success': False, 'message': '已有监控任务在运行，请先取消'})
        import threading as _threading
        t = _threading.Thread(target=forum_monitor.run_backfill_magnets, daemon=True)
        t.start()
        return jsonify({'success': True, 'message': '磁力链接补齐已启动，请在状态页查看进度'})
    except Exception as e:
        logger.error(f'[论坛监控] 启动磁力链接补齐失败: {e}')
        return jsonify({'success': False, 'message': str(e)}), 500


@bp.route('/baidu/monitor_threads')
def baidu_monitor_threads() -> Response:
    """查询已爬取的帖子/种子列表"""
    try:
        fid = request.args.get('fid') or None
        keyword = (request.args.get('keyword') or '').strip()
        seed_filter = (request.args.get('seed_filter') or '').strip()
        try:
            page = max(1, int(request.args.get('page', 1)))
            page_size = max(1, min(200, int(request.args.get('page_size', 50))))
        except (ValueError, TypeError):
            page, page_size = 1, 50
        offset = (page - 1) * page_size
        rows, total = forum_monitor.list_threads(fid=fid, keyword=keyword,
                                                  limit=page_size, offset=offset,
                                                  seed_filter=seed_filter)
        return jsonify({
            'success': True,
            'threads': rows,
            'total': total,
            'page': page,
            'page_size': page_size,
        })
    except Exception as e:
        logger.error(f'[论坛监控] 列表查询失败: {e}')
        return jsonify({'success': False, 'message': str(e)}), 500


@bp.route('/baidu/monitor_forums')
def baidu_monitor_forums() -> Response:
    """查询所有板块的爬取进度"""
    try:
        forums = forum_monitor.list_forums_with_progress()
        return jsonify({'success': True, 'forums': forums})
    except Exception as e:
        logger.error(f'[论坛监控] 板块进度查询失败: {e}')
        return jsonify({'success': False, 'message': str(e)}), 500


@bp.route('/baidu/monitor_logs')
def baidu_monitor_logs() -> Response:
    """查询监控日志"""
    try:
        try:
            limit = max(1, min(200, int(request.args.get('limit', 20))))
        except (ValueError, TypeError):
            limit = 20
        logs = forum_monitor.list_recent_logs(limit=limit)
        return jsonify({'success': True, 'logs': logs})
    except Exception as e:
        logger.error(f'[论坛监控] 日志查询失败: {e}')
        return jsonify({'success': False, 'message': str(e)}), 500


@bp.route('/baidu/monitor_dashboard')
def baidu_monitor_dashboard() -> Response:
    """获取监控统计仪表盘数据"""
    try:
        data = forum_monitor.get_dashboard()
        return jsonify({'success': True, 'dashboard': data})
    except Exception as e:
        logger.error(f'[论坛监控] 仪表盘查询失败: {e}')
        return jsonify({'success': False, 'message': str(e)}), 500


@bp.route('/baidu/monitor_recheck_seeds', methods=['POST'])
def baidu_monitor_recheck_seeds() -> Response:
    """二次拉取无种子帖子的种子

    支持单个 tid 或批量 tids（JSON 数组）。对每个帖子重新访问页面下载种子，
    发现种子则更新数据库记录。批量操作内部串行 + 限流，避免压垮论坛。

    请求体（JSON）: {'tids': ['123', '456'], 'delay': 3}
    或表单: tid=123 （单个）
    """
    try:
        # 解析 tids：优先 JSON，兼容表单单 tid
        tids: List[str] = []
        delay = 3.0
        if request.is_json:
            data = request.get_json() or {}
            tids = [str(t) for t in (data.get('tids') or []) if str(t).strip()]
            if data.get('tid'):
                tids.insert(0, str(data['tid']))
            delay = float(data.get('delay') or 3)
        else:
            tid = (request.form.get('tid') or '').strip()
            if tid:
                tids = [tid]
            tids_str = (request.form.get('tids') or '').strip()
            if tids_str:
                tids.extend([t.strip() for t in tids_str.split(',') if t.strip()])
            try:
                delay = float(request.form.get('delay') or 3)
            except (ValueError, TypeError):
                delay = 3.0

        # 去重 + 限制批量大小（防止滥用）
        seen = set()
        tids = [t for t in tids if not (t in seen or seen.add(t))]
        if not tids:
            return jsonify({'success': False, 'message': '缺少 tid 参数'}), 400
        if len(tids) > 50:
            return jsonify({'success': False, 'message': '单次最多50个帖子'}), 400
        delay = max(0.5, min(delay, 30))

        # 监控运行中时禁止二次拉取（避免并发请求压垮论坛）
        if forum_monitor.get_status().get('running'):
            return jsonify({'success': False, 'message': '监控任务运行中，请稍后再试'}), 409

        results = []
        found_count = 0
        for i, tid in enumerate(tids):
            r = forum_monitor.recheck_thread_seeds(tid)
            results.append(r)
            if r.get('has_seeds'):
                found_count += 1
            # 帖间限流（最后一个不等）
            if i < len(tids) - 1 and delay > 0:
                time.sleep(delay)

        return jsonify({
            'success': True,
            'total': len(tids),
            'found_seeds': found_count,
            'still_empty': len(tids) - found_count,
            'results': results,
        })
    except Exception as e:
        logger.error(f'[论坛监控] 二次拉取失败: {e}')
        return jsonify({'success': False, 'message': str(e)}), 500


@bp.route('/baidu/monitor_seed_download')
def baidu_monitor_seed_download() -> Union[Response, Tuple[Response, int]]:
    """下载已保存的种子文件"""
    try:
        rel_path = (request.args.get('path') or '').strip()
        if not rel_path:
            return jsonify({'success': False, 'message': '缺少path参数'}), 400
        # 防止路径穿越：只允许 forum_seeds 目录下的文件
        seed_root = forum_monitor._SEED_DIR
        abs_path = os.path.normpath(os.path.join(seed_root, rel_path))
        if not abs_path.startswith(os.path.normpath(seed_root) + os.sep):
            return jsonify({'success': False, 'message': '非法路径'}), 400
        if not os.path.isfile(abs_path):
            return jsonify({'success': False, 'message': '文件不存在'}), 404
        import mimetypes
        mime = mimetypes.guess_type(abs_path)[0] or 'application/octet-stream'
        with open(abs_path, 'rb') as f:
            content = f.read()
        filename = os.path.basename(abs_path)
        return Response(
            content,
            mimetype=mime,
            headers={'Content-Disposition': f'attachment; filename="{filename}"'}
        )
    except Exception as e:
        logger.error(f'[论坛监控] 种子下载失败: {e}')
        return jsonify({'success': False, 'message': str(e)}), 500

