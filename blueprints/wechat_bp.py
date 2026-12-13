"""企业微信域：配置、回调、代理、菜单，以及会话内的电影列表/转存指令。"""
import os
import secrets
import threading
import time
from typing import Any, Dict

from flask import Blueprint, request, jsonify, Response

import cloud115
import forum_monitor
import transfer_history
import wechat_work
from blueprints.cloud115_bp import _schedule_auto_clean, get_or_create_page_dir
from core import *

bp = Blueprint('wechat', __name__)


user_states: Dict[str, Dict[str, Any]] = {}
user_states_lock: threading.Lock = threading.Lock()

@bp.route('/wechat/config', methods=['GET'])
def wechat_get_config():
    try:
        config = wechat_work.load_config()
        return jsonify({
            'success': True,
            'corpid': config.get('corpid', ''),
            'agentid': config.get('agentid', ''),
            'token': config.get('token', ''),
            'encoding_aes_key': config.get('encoding_aes_key', ''),
            'callback_url': config.get('callback_url', ''),
            'proxy_url': config.get('proxy_url', ''),
            'configured': bool(config.get('corpid') and config.get('corpsecret'))
        })
    except Exception as e:
        logger.error(f'[微信] 加载配置失败: {e}')
        return jsonify({'success': False, 'message': f'操作失败: {str(e)}'}), 500


@bp.route('/wechat/config', methods=['POST'])
def wechat_set_config():
    try:
        corpid = request.form.get('corpid', '').strip()
        corpsecret = request.form.get('corpsecret', '').strip()
        agentid = request.form.get('agentid', '').strip()
        token = request.form.get('token', '').strip()
        encoding_aes_key = request.form.get('encoding_aes_key', '').strip()
        callback_url = request.form.get('callback_url', '').strip()
        proxy_url = request.form.get('proxy_url', '').strip()
        if not corpid or not corpsecret:
            return jsonify({'success': False, 'message': '企业ID和应用Secret不能为空'})

        def _update(cfg):
            cfg['corpid'] = corpid
            cfg['corpsecret'] = encrypt(corpsecret)
            if agentid:
                cfg['agentid'] = agentid
            if token:
                cfg['token'] = token
            if encoding_aes_key:
                cfg['encoding_aes_key'] = encoding_aes_key
            if callback_url:
                cfg['callback_url'] = callback_url
            if proxy_url:
                cfg['proxy_url'] = proxy_url
            cfg.pop('access_token', None)
        wechat_work.update_config(_update)
        return jsonify({'success': True, 'message': '企业微信配置保存成功'})
    except Exception as e:
        logger.error(f'[微信] 保存配置失败: {e}')
        return jsonify({'success': False, 'message': f'操作失败: {str(e)}'}), 500


@bp.route('/wechat/callback', methods=['GET', 'POST'])
def wechat_callback():
    config = wechat_work.load_config()
    token = config.get('token', '')
    encoding_aes_key = config.get('encoding_aes_key', '')
    corpid = config.get('corpid', '')

    msg_signature = request.args.get('msg_signature', request.args.get('signature', ''))
    timestamp = request.args.get('timestamp', '')
    nonce = request.args.get('nonce', '')
    echostr = request.args.get('echostr', '')

    logger.info(f'[WeChat Callback] token_configured={bool(token)}, has_signature={bool(msg_signature)}, method={request.method}')

    if not token:
        return '未配置企业微信', 500

    crypto = wechat_work.WeChatCrypto(token, encoding_aes_key, corpid) if encoding_aes_key else None

    if request.method == 'GET':
        if not msg_signature or not timestamp or not nonce:
            return 'success'
        if crypto:
            is_valid = crypto.verify_signature(msg_signature, timestamp, nonce, echostr)
            logger.info(f'[WeChat Callback] Signature valid: {is_valid}')
            if is_valid:
                try:
                    decrypted, _ = crypto.decrypt_message(echostr)
                    logger.info(f'[WeChat Callback] Decrypted echostr')
                    return decrypted
                except Exception as e:
                    logger.error(f'[WeChat Callback] Decrypt error: {e}')
                    return echostr
        return '签名验证失败', 403

    try:
        if crypto:
            import xml.etree.ElementTree as ET
            root = ET.fromstring(request.data)
            encrypt_elem = root.find('Encrypt')
            encrypt_content = encrypt_elem.text if encrypt_elem is not None else ''
            logger.info(f'[WeChat Callback] Encrypt content received')
            if not crypto.verify_signature(msg_signature, timestamp, nonce, encrypt_content):
                logger.warning('[WeChat Callback] POST signature verification failed')
                return '签名验证失败', 403
            if encrypt_elem is not None:
                decrypted, from_user = crypto.decrypt_message(encrypt_elem.text)
                msg = wechat_work.parse_message(decrypted)
            else:
                msg = wechat_work.parse_message(request.data)
        else:
            msg = wechat_work.parse_message(request.data)

        if not msg:
            return 'success'

        msg_type = msg.get('MsgType', '')
        from_user = msg.get('FromUserName', '')
        to_user = msg.get('ToUserName', '')

        if msg_type == 'text':
            content = msg.get('Content', '').strip()
            state = user_states.get(from_user)  # 读取操作，Dict 读取在 CPython 中线程安全（GIL）

            if content.lower().startswith('magnet:'):
                cookie = cloud115.get_cookie_string()
                if not cookie:
                    reply = '未配置115 Cookie，请先在网页端配置'
                    wechat_work.send_wechat_message('[115Transfer] 转存失败: 未配置115 Cookie，请及时处理')
                else:
                    success, msg_text = cloud115.add_offline_task(content)
                    reply = f'转存结果: {msg_text}'
                    if success:
                        _schedule_auto_clean(None)
                    if not success:
                        wechat_work.send_wechat_message(f'[115Transfer] 转存失败: {msg_text}\n磁力链接: {content[:50]}...')
                    # 记录转存历史
                    try:
                        transfer_history.add_record(
                            movie_id='', page='', movie_name='', magnet=content,
                            success=success, message=msg_text, source='wechat'
                        )
                    except Exception:
                        pass
            elif content.lower() in ['帮助', 'help', '?']:
                if state:
                    if state['action'] == 'batch_transfer':
                        reply = '当前状态: 批量转存\n\n回复页码 - 将该页所有磁力链接转存到115\n回复"取消" - 退出批量转存'
                    elif state['action'] == 'browse_dir':
                        reply = '当前状态: 目录浏览\n\n回复序号 - 进入子目录\n回复"确认" - 设置为转存目录\n回复"新建" - 创建新目录\n回复"返回" - 回到上级目录\n回复"取消" - 退出目录浏览'
                    elif state['action'] == 'create_dir_name':
                        reply = '当前状态: 创建目录\n\n输入新目录名 - 创建目录\n回复"取消" - 取消创建'
                    else:
                        reply = '回复"帮助"查看使用说明'
                else:
                    reply = ('使用方法:\n'
                             '页码 - 查看该页电影\n'
                             '搜索 电影名 - 搜索本地电影记录\n'
                             '磁力链接 - 转存到115网盘\n'
                             '取消 - 退出当前操作\n\n'
                             '论坛监控:\n'
                             '增量 - 启动增量监控（爬新帖）\n'
                             '全量 - 启动全量拉取（耗时较长）\n'
                             '进度 - 查看监控进度\n'
                             '取消增量 / 取消全量 - 停止对应任务\n\n'
                             '菜单功能:\n'
                             '查看电影 - 浏览电影列表\n'
                             '批量转存 - 批量转存到115\n'
                             '论坛进度 - 查看监控状态\n'
                             '增量拉取 - 一键启动增量监控\n'
                             '目录 - 管理115网盘目录\n\n'
                             '电影列表由豆瓣同步管理，\n'
                             '请到网页端"豆瓣"页面同步观影记录')
            elif content == '取消':
                if state:
                    with user_states_lock:
                        user_states.pop(from_user, None)
                    reply = '已取消操作'
                else:
                    reply = '没有正在进行的操作'
            elif state and state['action'] == 'batch_transfer':
                if content.isdigit():
                    page_num = int(content)
                    with data_lock:
                        df = load_movies()
                    page_df = df[df['页码'] == page_num]
                    if page_df.empty:
                        reply = f'第 {page_num} 页没有电影'
                    else:
                        magnets = []
                        for _, row in page_df.iterrows():
                            magnet = row.get('磁力链接', '')
                            if not pd.isna(magnet) and str(magnet).strip():
                                magnets.append(str(magnet))
                        if not magnets:
                            reply = f'第 {page_num} 页没有有效的磁力链接'
                        else:
                            save_path = get_or_create_page_dir(page_num)
                            results = cloud115.batch_add_offline_tasks(magnets, save_path_id=save_path)
                            success_count = sum(1 for r in results if r['success'])
                            fail_count = len(results) - success_count
                            dir_info = f'（保存到: 第{page_num}页）' if save_path else ''
                            reply = f'批量转存完成{dir_info}\n页码: {page_num}\n成功: {success_count}\n失败: {fail_count}'
                            if success_count:
                                _schedule_auto_clean(save_path)
                            if fail_count > 0:
                                wechat_work.send_wechat_message(f'[115Transfer] 批量转存部分失败\n页码: {page_num}\n成功: {success_count}\n失败: {fail_count}')
                            # 记录转存历史
                            try:
                                transfer_history.add_batch_records(results, page=page_num, movie_map=None, source='wechat')
                            except Exception:
                                pass
                    with user_states_lock:
                        user_states.pop(from_user, None)
                else:
                    reply = '请输入页码数字'
            elif state and state['action'] == 'browse_dir':
                if content == '确认':
                    cloud115.set_default_save_path(state['cid'], state['path'])
                    reply = f'已设置转存目录: {state["path"]}'
                    with user_states_lock:
                        user_states.pop(from_user, None)
                elif content == '新建':
                    with user_states_lock:
                        if from_user in user_states:
                            user_states[from_user]['action'] = 'create_dir_name'
                    reply = f'在 {state["path"]} 下创建目录\n请输入新目录名:'
                elif content == '返回':
                    if len(state.get('stack', [])) > 1:
                        with user_states_lock:
                            cur = user_states.get(from_user)
                            if cur and cur.get('action') == 'browse_dir':
                                cur['stack'].pop()
                                parent = cur['stack'][-1]
                                cur['cid'] = parent['cid']
                                cur['path'] = parent['path']
                                state = cur
                        success, msg_text, dirs = cloud115.get_dir_list(state['cid'])
                        if success and dirs:
                            reply = f'目录: {state["path"]}\n\n'
                            for i, d in enumerate(dirs, 1):
                                reply += f'{i}. {d["name"]}\n'
                            reply += f'\n回复序号进入子目录\n回复"确认"设置为转存目录\n回复"新建"创建新目录\n回复"返回"回到上级目录'
                        else:
                            reply = f'目录: {state["path"]}\n\n此目录为空\n回复"确认"设置为转存目录\n回复"新建"创建新目录'
                    else:
                        reply = '已经在根目录，无法返回'
                elif content.isdigit():
                    idx = int(content) - 1
                    success, msg_text, dirs = cloud115.get_dir_list(state['cid'])
                    if success and 0 <= idx < len(dirs):
                        d = dirs[idx]
                        with user_states_lock:
                            cur = user_states.get(from_user)
                            if cur and cur.get('action') == 'browse_dir':
                                cur['cid'] = d['cid']
                                cur['path'] = cur['path'] + ' / ' + d['name']
                                cur['stack'].append({'cid': d['cid'], 'path': cur['path']})
                                state = cur
                        success2, msg2, subdirs = cloud115.get_dir_list(d['cid'])
                        if success2 and subdirs:
                            reply = f'目录: {state["path"]}\n\n'
                            for i, sd in enumerate(subdirs, 1):
                                reply += f'{i}. {sd["name"]}\n'
                            reply += f'\n回复序号进入子目录\n回复"确认"设置为转存目录\n回复"新建"创建新目录\n回复"返回"回到上级目录'
                        else:
                            reply = f'目录: {state["path"]}\n\n此目录为空\n回复"确认"设置为转存目录\n回复"新建"创建新目录\n回复"返回"回到上级目录'
                    else:
                        reply = '序号无效，请重新输入'
                else:
                    reply = '请输入序号、"确认"、"新建"或"返回"'
            elif state and state['action'] == 'create_dir_name':
                dir_name = content
                success, msg_text = cloud115.create_dir(state['cid'], dir_name)
                if success:
                    reply = f'目录创建成功: {state["path"]} / {dir_name}'
                else:
                    reply = f'创建失败: {msg_text}'
                with user_states_lock:
                    user_states.pop(from_user, None)
            elif content in ('论坛进度', '监控进度', '进度', 'forum', 'monitor'):
                # 主动查询论坛监控进度
                try:
                    text = forum_monitor.build_progress_report()
                    if text:
                        reply = text
                    else:
                        # 没有任务运行时，返回最近的统计快照
                        dash = forum_monitor.get_dashboard()
                        total = dash.get('total_threads', 0)
                        with_seeds = dash.get('threads_with_seeds', 0)
                        without_seeds = dash.get('threads_without_seeds', 0)
                        total_seeds = dash.get('total_seeds', 0)
                        seed_rate = dash.get('seed_rate', 0)
                        reply = (f'【论坛监控·当前状态】\n'
                                 f'状态: 空闲\n'
                                 f'总帖子: {total} | 有种: {with_seeds} | 无种: {without_seeds}\n'
                                 f'种子文件: {total_seeds} | 覆盖率: {seed_rate}%')
                except Exception as e:
                    reply = f'查询进度失败: {e}'
            elif content in ('增量', '增量拉取', '增量监控', '开始增量', 'incremental'):
                # 触发增量监控（后台异步执行，与主任务独立）
                try:
                    if forum_monitor.get_status().get('incremental', {}).get('running'):
                        reply = '增量监控已在运行，回复"进度"查看详情'
                    else:
                        import threading as _threading
                        t = _threading.Thread(target=forum_monitor.run_incremental, daemon=True)
                        t.start()
                        reply = '增量监控已启动，将爬取各板块最新帖子\n回复"进度"查看实时进度\n回复"取消增量"可停止'
                except Exception as e:
                    reply = f'启动增量监控失败: {e}'
            elif content in ('全量', '全量拉取', '开始全量', 'full'):
                # 触发全量拉取（后台异步执行，与二次拉取互斥）
                try:
                    if forum_monitor.get_status()['running']:
                        reply = '主任务已在运行（全量/二次拉取），回复"进度"查看详情'
                    else:
                        import threading as _threading
                        t = _threading.Thread(target=forum_monitor.run_full_crawl, daemon=True)
                        t.start()
                        reply = '全量拉取已启动，将遍历所有板块所有页面\n耗时较长，回复"进度"查看实时进度\n回复"取消全量"可停止'
                except Exception as e:
                    reply = f'启动全量拉取失败: {e}'
            elif content in ('取消增量', '停止增量'):
                # 仅取消增量监控任务
                try:
                    cancelled = forum_monitor.cancel('incremental')
                    reply = '已请求取消增量监控，任务将在下一次循环检查时停止' if cancelled else '增量监控未在运行'
                except Exception as e:
                    reply = f'取消增量监控失败: {e}'
            elif content in ('取消全量', '停止全量'):
                # 仅取消主任务（全量/二次拉取）
                try:
                    cancelled = forum_monitor.cancel('main')
                    reply = '已请求取消主任务，任务将在下一次循环检查时停止' if cancelled else '当前没有运行中的主任务'
                except Exception as e:
                    reply = f'取消主任务失败: {e}'
            elif content.startswith('搜索') or content.startswith('search'):
                keyword = content[2:].strip() if content.startswith('搜索') else content[6:].strip()
                if not keyword:
                    reply = '请输入搜索关键词\n格式: 搜索 电影名'
                else:
                    with data_lock:
                        df = load_movies()
                    mask = df['电影名'].str.contains(keyword, case=False, na=False, regex=False)
                    results = df[mask]
                    if results.empty:
                        reply = f'未找到包含"{keyword}"的电影'
                    else:
                        reply = f'搜索"{keyword}"找到 {len(results)} 部电影:\n\n'
                        for _, row in results.head(20).iterrows():
                            page = row.get('页码', '?')
                            name = row.get('电影名', '未知')
                            magnet = row.get('磁力链接', '无')
                            reply += f'[{page}页] {name}\n{magnet}\n\n'
                        if len(results) > 20:
                            reply += f'... 还有 {len(results) - 20} 部电影，请访问网页查看'
            elif content.isdigit():
                page_num = int(content)
                with data_lock:
                    df = load_movies()
                page_df = df[df['页码'] == page_num]
                if page_df.empty:
                    reply = f'第 {page_num} 页没有电影'
                else:
                    reply = f'第 {page_num} 页 ({len(page_df)} 部电影):\n\n'
                    for _, row in page_df.iterrows():
                        name = row.get('电影名', '未知')
                        magnet = row.get('磁力链接', '无')
                        reply += f'{name}\n{magnet}\n\n'
            else:
                reply = wechat_work.handle_text_message(content)

            reply = wechat_work.truncate_reply(reply)
            logger.info(f'[WeChat Reply] To: {from_user}, Content: {reply[:50]}')
            if crypto:
                reply_xml = wechat_work.build_reply_xml(from_user, to_user, reply, crypto)
                logger.debug(f'[WeChat Reply] XML generated')
                return reply_xml, 200, {'Content-Type': 'application/xml'}
            else:
                reply_xml = wechat_work.build_reply_xml(from_user, to_user, reply)
                return reply_xml, 200, {'Content-Type': 'application/xml'}

        elif msg_type == 'event':
            event = msg.get('Event', '')
            event_key = msg.get('EventKey', '')
            logger.info(f'[WeChat Event] Type: {event}, Key: {event_key}')

            if event == 'click':
                with user_states_lock:
                    user_states.pop(from_user, None)
                if event_key == 'view_movies':
                    with data_lock:
                        df = load_movies()
                    if df.empty:
                        reply = '暂无电影数据'
                    else:
                        total = len(df)
                        page_list = sorted(df['页码'].unique().tolist())
                        reply = f'共 {total} 部电影，请回复页码查看:\n\n'
                        reply += ' | '.join([str(p) for p in page_list])
                        reply += '\n\n直接回复页码即可查看该页所有电影'
                elif event_key == 'batch_transfer':
                    with data_lock:
                        df = load_movies()
                    if df.empty:
                        reply = '暂无电影数据'
                    else:
                        page_list = sorted(df['页码'].unique().tolist())
                        reply = '批量转存 - 请选择页码:\n\n'
                        reply += ' | '.join([str(p) for p in page_list])
                        reply += '\n\n回复页码，该页所有磁力链接将转存到115网盘'
                        with user_states_lock:
                            user_states[from_user] = {'action': 'batch_transfer'}
                elif event_key == '115_dir':
                    with user_states_lock:
                        user_states[from_user] = {'action': 'browse_dir', 'cid': '0', 'path': '根目录', 'stack': [{'cid': '0', 'path': '根目录'}]}
                    success, msg_text, dirs = cloud115.get_dir_list('0')
                    if success and dirs:
                        reply = '115网盘目录:\n\n'
                        for i, d in enumerate(dirs, 1):
                            reply += f'{i}. {d["name"]}\n'
                        reply += f'\n回复序号进入子目录\n回复"确认"设置为转存目录\n回复"新建"创建新目录'
                    else:
                        reply = f'获取目录失败: {msg_text}'
                elif event_key == 'forum_progress':
                    # 主动查询论坛监控进度
                    try:
                        text = forum_monitor.build_progress_report()
                        if text:
                            reply = text
                        else:
                            dash = forum_monitor.get_dashboard()
                            total = dash.get('total_threads', 0)
                            with_seeds = dash.get('threads_with_seeds', 0)
                            without_seeds = dash.get('threads_without_seeds', 0)
                            total_seeds = dash.get('total_seeds', 0)
                            seed_rate = dash.get('seed_rate', 0)
                            reply = (f'【论坛监控·当前状态】\n'
                                     f'状态: 空闲\n'
                                     f'总帖子: {total} | 有种: {with_seeds} | 无种: {without_seeds}\n'
                                     f'种子文件: {total_seeds} | 覆盖率: {seed_rate}%')
                    except Exception as e:
                        reply = f'查询进度失败: {e}'
                elif event_key == 'forum_incremental':
                    # 菜单按钮：触发增量监控
                    try:
                        if forum_monitor.get_status().get('incremental', {}).get('running'):
                            reply = '增量监控已在运行，回复"进度"查看详情'
                        else:
                            import threading as _threading
                            t = _threading.Thread(target=forum_monitor.run_incremental, daemon=True)
                            t.start()
                            reply = '增量监控已启动，将爬取各板块最新帖子\n回复"进度"查看实时进度\n回复"取消增量"可停止'
                    except Exception as e:
                        reply = f'启动增量监控失败: {e}'
                else:
                    reply = '未知操作'
            elif event == 'subscribe':
                reply = '欢迎使用115Transfer！\n发送"帮助"查看使用方法'
            else:
                return 'success'

            if crypto:
                reply_xml = wechat_work.build_reply_xml(from_user, to_user, reply, crypto)
                return reply_xml, 200, {'Content-Type': 'application/xml'}
            else:
                reply_xml = wechat_work.build_reply_xml(from_user, to_user, reply)
                return reply_xml, 200, {'Content-Type': 'application/xml'}

        return 'success'
    except Exception as e:
        logger.error(f'[WeChat Callback] 处理异常: {type(e).__name__}: {e}', exc_info=True)
        return 'success'


@bp.route('/wechat/proxy', methods=['POST'])
def wechat_proxy():
    try:
        # 安全检查：要求共享密钥验证，防止未授权调用消息处理
        proxy_token = os.environ.get('WECHAT_PROXY_TOKEN', '')
        if proxy_token:
            provided = request.headers.get('X-Proxy-Token') or request.form.get('proxy_token') or request.args.get('proxy_token', '')
            if not secrets.compare_digest(provided, proxy_token):
                return jsonify({'success': False, 'message': '未授权访问'}), 403

        content_type = request.content_type or ''

        if 'json' in content_type:
            data = request.get_json(force=True, silent=True) or {}
            content = data.get('content', data.get('text', data.get('msg', '')))
            from_user = data.get('from_user', data.get('user', data.get('from', '')))
        else:
            content = request.form.get('content', request.form.get('text', request.form.get('msg', '')))
            from_user = request.form.get('from_user', request.form.get('user', request.form.get('from', '')))

        if not content:
            content = request.args.get('content', request.args.get('text', ''))
            from_user = from_user or request.args.get('from_user', request.args.get('user', ''))

        if not content:
            return jsonify({'success': False, 'message': '未收到消息内容'}), 400

        result = wechat_work.handle_text_message(content)
        return jsonify({'success': True, 'message': result})
    except Exception as e:
        return jsonify({'success': False, 'message': str(e)}), 500


@bp.route('/wechat/test', methods=['POST'])
def wechat_test():
    content = request.form.get('content', '').strip()
    if not content:
        return jsonify({'success': False, 'message': '请输入测试消息'})
    try:
        logger.info(f'[WeChat Test] Received: {content}')
        result = wechat_work.handle_text_message(content)
        return jsonify({'success': True, 'message': result})
    except Exception as e:
        logger.error(f'[微信] 测试消息处理失败: {e}')
        return jsonify({'success': False, 'message': f'操作失败: {str(e)}'}), 500


@bp.route('/wechat/menu', methods=['POST'])
def wechat_menu():
    try:
        config = wechat_work.load_config()
        agentid = config.get('agentid', '')
        if not agentid:
            return jsonify({'success': False, 'message': '未配置AgentId'})
        success, msg = wechat_work.create_menu(agentid)
        return jsonify({'success': success, 'message': msg})
    except Exception as e:
        logger.error(f'[微信] 创建菜单失败: {e}')
        return jsonify({'success': False, 'message': f'操作失败: {str(e)}'}), 500


