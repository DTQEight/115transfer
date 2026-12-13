"""Jellyfin 域：配置、库列表、刷新、webhook 入库状态、IMDb ID 回填。"""
import hmac
import threading
import time

from flask import Blueprint, request, jsonify, Response

import jellyfin
from crypto_utils import encrypt, decrypt
from core import *
from core import _has_missing_ids

bp = Blueprint('jellyfin', __name__)


# ==================== Jellyfin 路由 ====================

@bp.route('/jellyfin/config', methods=['GET'])
def jellyfin_get_config() -> Response:
    config = jellyfin.load_config()
    # 掩码显示解密后的真 key 末4位（存的是加密串，直接取末位无意义）
    decrypted_key = decrypt(config.get('api_key', ''))
    return jsonify({
        'success': True,
        'base_url': config.get('base_url', ''),
        'api_key_masked': ('****' + decrypted_key[-4:]) if decrypted_key else '',
        'has_api_key': bool(decrypted_key),
        'library_ids': config.get('library_ids', []),
        'configured': bool(config.get('base_url') and decrypted_key),
        'webhook_token': config.get('webhook_token', ''),
        'webhook_url': request.host_url.rstrip('/') + '/jellyfin/webhook',
    })


@bp.route('/jellyfin/config', methods=['POST'])
def jellyfin_set_config() -> Response:
    base_url = request.form.get('base_url', '').strip().rstrip('/')
    api_key = request.form.get('api_key', '').strip()
    library_ids = [x.strip() for x in request.form.get('library_ids', '').split(',') if x.strip()]
    webhook_token = request.form.get('webhook_token', '').strip()

    if not base_url or not api_key:
        return jsonify({'success': False, 'message': '地址和API Key不能为空'})

    # 掩码哨兵(用户未重新输入)时用已保存的 key 测试且不覆盖；新 key 正常测试并覆盖
    key_unchanged = api_key == '****' or api_key.startswith('****')
    if key_unchanged:
        test_key = decrypt(jellyfin.load_config().get('api_key', ''))
        if not test_key:
            return jsonify({'success': False, 'message': '请重新输入API Key'})
    else:
        test_key = api_key

    # 先测试连接再保存，避免存入错误配置
    ok, msg = jellyfin.test_connection(base_url, test_key)
    if not ok:
        return jsonify({'success': False, 'message': f'连接测试失败: {msg}'})

    def _update(cfg):
        cfg['base_url'] = base_url
        if not key_unchanged:  # 掩码回传时不覆盖
            cfg['api_key'] = encrypt(api_key)
        cfg['library_ids'] = library_ids
        if webhook_token:
            cfg['webhook_token'] = webhook_token
    jellyfin.update_config(_update)
    # 保存成功后立即后台刷新入库状态
    import threading as _threading
    _threading.Thread(target=_refresh_jellyfin_status, daemon=True).start()
    return jsonify({'success': True, 'message': f'配置保存成功。{msg}，正在后台比对入库状态'})


@bp.route('/jellyfin/libraries', methods=['GET'])
def jellyfin_libraries() -> Response:
    """获取媒体库列表（配置时选择用，传入临时参数实时测试）"""
    base_url = request.args.get('base_url', '').strip().rstrip('/')
    api_key = request.args.get('api_key', '').strip()
    # 未传参或传入掩码(未改)时用已保存配置
    if not base_url or not api_key or api_key == '****' or api_key.startswith('****'):
        config = jellyfin.load_config()
        base_url = base_url or config.get('base_url', '')
        api_key = decrypt(config.get('api_key', ''))
    libs, err = jellyfin.get_libraries(base_url, api_key)
    if err:
        return jsonify({'success': False, 'message': err})
    return jsonify({'success': True, 'libraries': libs})


@bp.route('/jellyfin/refresh', methods=['POST'])
def jellyfin_refresh() -> Response:
    """手动刷新入库状态（纯本地IMDb编号比对，同步返回）。

    IMDB_ID 由豆瓣全量同步负责回填，本接口只做本地↔Jellyfin 比对。
    """
    ret = _refresh_jellyfin_status()
    if ret < 0:
        return jsonify({'success': False, 'message': '刷新失败或未配置Jellyfin，请检查配置和日志'})
    return jsonify({'success': True, 'message': f'刷新完成: {ret}部已入库', 'count': ret})

# ==================== Jellyfin 入库状态 ====================

_WEBHOOK_DELAY_SECONDS = 30
_webhook_state: Dict[str, Any] = {'pending': False}
_webhook_lock: threading.Lock = threading.Lock()


def _schedule_jellyfin_webhook_refresh(reason: str) -> bool:
    """Jellyfin 新增事件后延迟刷新一次入库状态

    延迟 30 秒等元数据/图片就绪；并发事件合并为一次刷新，避免一集一个请求。
    """
    with _webhook_lock:
        if _webhook_state['pending']:
            return False
        _webhook_state['pending'] = True

    def _worker():
        try:
            time.sleep(_WEBHOOK_DELAY_SECONDS)
            logger.info(f'[Jellyfin] Webhook 触发入库刷新: {reason}')
            _refresh_jellyfin_status()
        except Exception as e:
            logger.warning(f'[Jellyfin] Webhook 刷新失败: {e}')
        finally:
            with _webhook_lock:
                _webhook_state['pending'] = False

    threading.Thread(target=_worker, daemon=True).start()
    return True


@bp.route('/jellyfin/webhook', methods=['POST'])
def jellyfin_webhook() -> Response:
    """Jellyfin Webhook 插件回调：媒体库新增时自动刷新"已入库"列

    鉴权使用配置里的 webhook_token（请求头 X-Webhook-Token 或 ?token=），
    不走登录会话，便于 Jellyfin 容器直接调用。
    """
    config = jellyfin.load_config()
    expect = str(config.get('webhook_token') or '').strip()
    if not expect:
        return jsonify({'success': False, 'message': '未配置 webhook_token'}), 403
    given = (request.headers.get('X-Webhook-Token') or request.args.get('token') or '').strip()
    if not given or not hmac.compare_digest(given, expect):
        return jsonify({'success': False, 'message': 'token 校验失败'}), 401

    payload = request.get_json(silent=True) or {}
    ntype = str(payload.get('NotificationType') or payload.get('notification_type') or '').strip()
    if ntype and ntype not in ('ItemAdded', 'ItemUpdated'):
        return jsonify({'success': True, 'scheduled': False, 'message': f'忽略事件: {ntype}'})

    # 多实例同 token 时只处理本实例事件
    base_url = str(config.get('base_url') or '').rstrip('/')
    server_url = str(payload.get('ServerUrl') or '').rstrip('/')
    if base_url and server_url and server_url != base_url:
        return jsonify({'success': True, 'scheduled': False, 'message': '非本实例事件'})

    name = str(payload.get('Name') or payload.get('ItemId') or '').strip()
    scheduled = _schedule_jellyfin_webhook_refresh(f'{ntype or "ItemAdded"} {name}'.strip())
    return jsonify({
        'success': True,
        'scheduled': scheduled,
        'message': '已安排刷新' if scheduled else '已有刷新在排队',
    })

_jellyfin_refresh_lock: threading.Lock = threading.Lock()


def _refresh_jellyfin_status() -> int:
    """拉取Jellyfin库与本地电影比对，写回"已入库"列。返回已入库数量。

    纯本地比对：用 Excel 里已回填的 IMDB_ID 与 Jellyfin 条目 ProviderIds.Imdb 精确匹配。
    不在此抓豆瓣详情页——IMDB_ID 的回填由豆瓣全量同步负责（职责分离）。
    未配置Jellyfin时静默返回-1（不报错，不修改数据）。
    """
    config = jellyfin.load_config()
    if not config.get('base_url', '').strip() or not decrypt(config.get('api_key', '')):
        return -1
    if not _jellyfin_refresh_lock.acquire(blocking=False):
        logger.info('[Jellyfin] 刷新已在进行中，跳过')
        return -1
    try:
        return _jellyfin_match_and_write()
    finally:
        _jellyfin_refresh_lock.release()

def _jellyfin_match_and_write() -> int:
    """用 IMDB_ID + TMDB_ID 两个权威编号比对 Jellyfin 并写回"已入库"列。

    优先级：IMDb（豆瓣自动回填）→ TMDB（用户手动识别，国产片无IMDb时兜底）。
    两者都是 ID 精确匹配；剧集再按「剧名 + 季号」校验实际存在的季，
    避免豆瓣按季分条目时出现「第一季误标、第二季漏标」。
    """
    with data_lock:
        df = load_movies()
    if df.empty:
        return 0
    def _row_key(r, url: str, pos: int) -> str:
        """行唯一标识：豆瓣链接优先；手动条目无链接，用 电影名+保存时间 作为稳定键

        不能用「页码+序号」：同步重建后手动条目会被重新追加，页码/序号会变化，
        两次读取之间若发生同步就会出现 key 失配、入库状态写错行。
        """
        if url:
            return url
        try:
            name = str(r['电影名']) if pd.notna(r['电影名']) else ''
        except (KeyError, TypeError):
            name = ''
        try:
            save_time = str(r['保存时间']) if pd.notna(r['保存时间']) else ''
        except (KeyError, TypeError):
            save_time = ''
        if name:
            return f'__manual_{name}|{save_time}__'
        try:
            return f'__seq_{int(r["页码"])}_{int(r["序号"])}__'
        except (KeyError, ValueError, TypeError):
            return f'__row_{pos}__'

    movies = []
    for pos, (_, r) in enumerate(df.iterrows()):
        tmdb_tid, tmdb_mt = parse_tmdb_id(r['TMDB_ID']) if ('TMDB_ID' in r.index and pd.notna(r['TMDB_ID'])) else ('', None)
        imdb_raw = str(r['IMDB_ID']) if 'IMDB_ID' in r.index and pd.notna(r['IMDB_ID']) else ''
        url = str(r['豆瓣链接']) if pd.notna(r['豆瓣链接']) else ''
        movies.append({
            'title': str(r['电影名']) if pd.notna(r['电影名']) else '',
            'url': url,
            # 唯一命中标识：手动添加的电影没有豆瓣链接，用行位置兜底，避免全部折叠成 ''
            'key': _row_key(r, url, pos),
            'year': '',
            'imdb_id': imdb_raw.strip() if imdb_raw and imdb_raw != 'N/A' else '',
            # TMDB ID 纯数字 + 独立的类型字段 → jellyfin 可做同类型精准确认
            'tmdb_id': tmdb_tid,
            'tmdb_media_type': tmdb_mt or '',
        })
    in_lib = jellyfin.refresh_in_library_status(movies)
    count = 0
    added, removed = [], []
    with data_lock:
        df = load_movies()
        for pos, (idx, row) in enumerate(df.iterrows()):
            url = str(row['豆瓣链接']) if pd.notna(row['豆瓣链接']) else ''
            key = _row_key(row, url, pos)
            val = '是' if key in in_lib else '否'
            old_val = '是' if ('已入库' in row.index and pd.notna(row['已入库'])
                              and str(row['已入库']).strip() == '是') else '否'
            if val == '是':
                count += 1
            if old_val != val:
                title = str(row['电影名']) if pd.notna(row['电影名']) else ''
                tmdb = str(row['TMDB_ID']).strip() if ('TMDB_ID' in row.index and pd.notna(row['TMDB_ID'])) else ''
                imdb = str(row['IMDB_ID']).strip() if ('IMDB_ID' in row.index and pd.notna(row['IMDB_ID'])) else ''
                tag = f'{title} (TMDB {tmdb or "无"} / IMDb {imdb or "无"})'
                (added if val == '是' else removed).append(tag)
            df.at[idx, '已入库'] = val
        save_movies(df)

    def _fmt(items) -> str:
        head = '、'.join(items[:50])
        return head + (f' 等{len(items)}部' if len(items) > 50 else '')

    if added:
        logger.info(f'[Jellyfin] 本次新增入库({len(added)}): {_fmt(added)}')
    if removed:
        logger.info(f'[Jellyfin] 本次取消入库({len(removed)}): {_fmt(removed)}')
    logger.info(f'[Jellyfin] 入库状态刷新完成: {count}/{len(df)}部已入库')
    return count
