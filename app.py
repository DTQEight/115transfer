"""应用入口：Flask 实例、安全钩子、登录/健康检查/记事本/日志，以及蓝图注册。

业务路由已按域拆分到 blueprints/，共享状态与持久化在 core.py。
"""
from flask import Flask, render_template, request, redirect, url_for, jsonify, Response, stream_with_context, session, send_file
from flask_cors import CORS
import pandas as pd
import os
import json
import re
import secrets
import hmac
import hashlib
import shutil
import glob as glob_mod
from datetime import datetime, timedelta
import zoneinfo
import threading
import logging
import time
import queue
import concurrent.futures
from typing import List, Dict, Any, Optional, Tuple, Callable, Union
from logging.handlers import RotatingFileHandler

# 加密工具统一入口：避免在多个模块重复实现加密逻辑
from crypto_utils import encrypt, decrypt

import cloud115
import wechat_work
import douban
import transfer_history
import jellyfin
import emby
import guest_access
from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger

from core import *
from blueprints.movies_bp import bp as movies_bp
from blueprints.douban_bp import bp as douban_bp, _reschedule_auto_sync
from blueprints.forum_bp import bp as forum_bp, _reschedule_forum_monitor, _reschedule_forum_monitor_progress_push
from blueprints.media_bp import bp as media_bp
from blueprints.cloud115_bp import bp as cloud115_bp
from blueprints.wechat_bp import bp as wechat_bp
from blueprints.jellyfin_bp import bp as jellyfin_bp
from blueprints.subscription_bp import bp as subscription_bp, _reschedule_subscription_jobs


app = Flask(__name__)

# Flask secret_key：从环境变量读取，生产环境必须设置强随机值
# 开发环境下若未设置，会生成临时随机值（每次重启会话失效）
app.secret_key = os.environ.get('FLASK_SECRET_KEY') or secrets.token_hex(32)
app.permanent_session_lifetime = timedelta(days=7)

# Session cookie 安全标志：HTTPS 环境下启用 Secure，Always HttpOnly + SameSite=Lax
_is_https: bool = os.environ.get('HTTPS_ENABLED', '').lower() == 'true' or os.environ.get('FORCE_HTTPS', '').lower() == 'true'
app.config.update(
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE='Lax',
    SESSION_COOKIE_SECURE=_is_https,
)

# ==================== CORS 配置 ====================
allowed_origins: str = os.environ.get('ALLOWED_ORIGINS', '').strip()
if allowed_origins:
    origins: List[str] = [o.strip() for o in allowed_origins.split(',') if o.strip()]
else:
    origins = ['http://localhost:3698', 'http://127.0.0.1:3698']

CORS(app, origins=origins, supports_credentials=True)

# ==================== 登录 & CSRF 配置 ====================

# 登录密码：必须从环境变量设置，未设置时使用默认值并记录警告
APP_PASSWORD: str = os.environ.get('APP_PASSWORD') or 'admin123'
# 是否强制要求设置密码（生产环境建议设为 True）
STRICT_PASSWORD: bool = bool(os.environ.get('APP_PASSWORD'))
if not STRICT_PASSWORD:
    logger.warning('[安全] 未设置 APP_PASSWORD 环境变量，使用默认密码 admin123，生产环境请务必修改！')

# 加密密钥安全检查由 crypto_utils._get_key() 负责，首次调用时记录警告

# 公开接口白名单（无需登录、无需 CSRF 验证）
PUBLIC_PATHS: List[str] = [
    '/login',
    '/logout',
    '/share/login',      # 好友分享访客登录
    '/share/logout',     # 好友分享访客退出
    '/health',
    '/static/',
    '/wechat/callback',  # 企业微信回调
    '/wechat/proxy',     # 代理转发
    '/jellyfin/webhook', # Jellyfin Webhook 回调（用 token 鉴权）
]

# 访客（好友分享）仅允许访问订阅海报墙相关的最小接口集合
_GUEST_GET_EXACT = {
    '/share/subscriptions',
    '/subscriptions/overview',
    '/subscriptions/catalog',
    '/subscriptions/catalog/list',
    '/subscriptions/tmdb/search',
    '/poster',
}
_GUEST_GET_PREFIXES = (
    '/subscriptions/discovery/poster/',
    '/subscriptions/catalog/poster',
    '/static/',
)
_GUEST_POST_EXACT = {
    '/subscriptions/wall/subscribe',
    '/subscriptions/manual/add',
    '/subscriptions/catalog/subscribe',
}

# 不需要 CSRF 验证的接口（如企业微信回调）
CSRF_EXEMPT_PATHS: List[str] = [
    '/wechat/callback',
    '/wechat/proxy',
    '/jellyfin/webhook',
    '/health',
]


def _get_csrf_token() -> str:
    """获取当前会话的 CSRF token，不存在则生成"""
    if 'csrf_token' not in session:
        session['csrf_token'] = secrets.token_urlsafe(32)
    return session['csrf_token']


def _check_csrf() -> Optional[Tuple[Response, int]]:
    """验证 CSRF token，仅对受保护接口生效"""
    if request.method != 'POST':
        return None
    if any(request.path.startswith(p) for p in CSRF_EXEMPT_PATHS):
        return None
    # 登录接口放行（用户还未登录，没有 csrf_token）
    if request.path in ('/login', '/share/login'):
        return None

    token: Optional[str] = request.form.get('csrf_token') or request.headers.get('X-CSRFToken')
    if not token:
        return jsonify({'success': False, 'message': '缺少CSRF令牌'}), 403
    if token != session.get('csrf_token'):
        return jsonify({'success': False, 'message': 'CSRF令牌无效'}), 403
    return None


def _guest_session_valid() -> bool:
    """校验访客会话：分享必须启用，且密码/配置未变更"""
    if session.get('guest_access') != 'share_subscriptions':
        return False
    try:
        enabled, _ = guest_access.is_enabled()
        if not enabled:
            return False
        sig = str(session.get('guest_pw_sig') or '')
        return bool(sig) and hmac.compare_digest(sig, guest_access.session_signature())
    except Exception:
        return False


def _require_login() -> Optional[Union[Response, Tuple[Response, int]]]:
    """检查登录状态，未登录返回重定向或 401；访客仅可访问订阅页最小接口"""
    path = request.path
    if any(path.startswith(p) for p in PUBLIC_PATHS):
        return None
    if session.get('logged_in'):
        return None

    if session.get('guest_access'):
        if not _guest_session_valid():
            session.pop('guest_access', None)
            session.pop('guest_pw_sig', None)
        else:
            if request.method == 'GET' and (
                path in _GUEST_GET_EXACT or
                any(path.startswith(p) for p in _GUEST_GET_PREFIXES)
            ):
                return None
            if request.method == 'POST' and path in _GUEST_POST_EXACT:
                return None
            # 访客越权访问：接口返回 403，页面跳回分享订阅页
            if request.method == 'POST' or path.startswith('/api/') or \
               path.startswith('/subscriptions/') or request.is_json or \
               request.headers.get('X-Requested-With') == 'XMLHttpRequest' or \
               request.headers.get('Accept') == 'application/json':
                return jsonify({'success': False, 'message': '无权访问该功能'}), 403
            return redirect('/share/subscriptions')

    # 未登录（普通访客或分享未启用）
    if not session.get('logged_in'):
        if request.method == 'POST' or path.startswith('/api/') or request.is_json or \
           request.headers.get('X-Requested-With') == 'XMLHttpRequest' or \
           request.headers.get('Accept') == 'application/json':
            return jsonify({'success': False, 'message': '请先登录'}), 401
        if path.startswith('/share'):
            return redirect(url_for('share_login', next=path))
        return redirect(url_for('login', next=path))
    return None


@app.before_request
def _security_check() -> Optional[Union[Response, Tuple[Response, int]]]:
    """请求前的安全检查：登录验证 + CSRF 验证"""
    login_resp = _require_login()
    if login_resp is not None:
        return login_resp
    csrf_resp = _check_csrf()
    if csrf_resp is not None:
        return csrf_resp


@app.after_request
def _no_cache_html(resp: Response) -> Response:
    """HTML 页面禁用浏览器缓存

    页面内联了大量业务 JS，若浏览器沿用旧的 HTML 缓存，升级后会出现
    「新界面有入口但旧逻辑仍在跑」的错乱（例如 2bt0 结果仍去论坛取磁链）。
    """
    if resp.mimetype == 'text/html':
        resp.headers['Cache-Control'] = 'no-store, max-age=0'
        resp.headers['Pragma'] = 'no-cache'
    return resp


@app.context_processor
def _inject_csrf_token() -> Dict[str, Callable[[], str]]:
    """向所有模板注入 csrf_token 函数"""
    return {'csrf_token': _get_csrf_token}


# ==================== 登录限速 ====================
# 简单的内存限速：每个IP在5分钟窗口内最多5次失败，成功登录不计数
_login_attempts: Dict[str, List[float]] = {}
_login_attempts_lock: threading.Lock = threading.Lock()
_LOGIN_WINDOW: int = 300  # 5分钟
_LOGIN_MAX_FAILS: int = 5


def _check_login_rate_limit(client_ip: str) -> Tuple[bool, int]:
    """检查登录限速，返回 (是否允许, 剩余尝试次数)"""
    now: float = time.time()
    with _login_attempts_lock:
        attempts = _login_attempts.get(client_ip, [])
        # 清理窗口外的记录
        attempts = [t for t in attempts if now - t < _LOGIN_WINDOW]
        if len(attempts) >= _LOGIN_MAX_FAILS:
            remaining_lock: int = int(_LOGIN_WINDOW - (now - attempts[0]))
            _login_attempts[client_ip] = attempts
            return False, max(remaining_lock, 0)
        _login_attempts[client_ip] = attempts
        return True, _LOGIN_MAX_FAILS - len(attempts)


def _record_login_failure(client_ip: str) -> None:
    """记录一次登录失败"""
    now: float = time.time()
    with _login_attempts_lock:
        attempts = _login_attempts.get(client_ip, [])
        attempts = [t for t in attempts if now - t < _LOGIN_WINDOW]
        attempts.append(now)
        _login_attempts[client_ip] = attempts


def _clear_login_attempts(client_ip: str) -> None:
    """登录成功后清除该IP的失败记录"""
    with _login_attempts_lock:
        _login_attempts.pop(client_ip, None)


def _get_client_ip() -> str:
    """获取客户端真实IP（支持反向代理）"""
    xff = request.headers.get('X-Forwarded-For', '')
    if xff:
        return xff.split(',')[0].strip()
    return request.remote_addr or 'unknown'




# ==================== 登录路由 ====================

@app.route('/login', methods=['GET', 'POST'])
def login() -> Union[str, Response]:
    error: Optional[str] = None
    if request.method == 'POST':
        client_ip: str = _get_client_ip()
        allowed, remaining = _check_login_rate_limit(client_ip)
        if not allowed:
            error = f'登录尝试过多，请 {remaining} 秒后重试'
            logger.warning(f'[登录] IP {client_ip} 触发限速')
            return render_template('login.html', error=error, version=VERSION,
                                  strict_password=STRICT_PASSWORD), 429
        password: str = request.form.get('password', '')
        if secrets.compare_digest(password, APP_PASSWORD):
            _clear_login_attempts(client_ip)
            session.clear()  # 清除旧 session 防止固定会话攻击
            session['logged_in'] = True
            session.permanent = True
            _get_csrf_token()  # 立即生成 CSRF token
            logger.info(f'[登录] 用户登录成功 IP={client_ip}')
            next_url: str = request.args.get('next') or url_for('movies.index')
            # 防止开放重定向：只允许相对路径，阻止 //evil.com
            if not next_url.startswith('/') or next_url.startswith('//'):
                next_url = url_for('movies.index')
            return redirect(next_url)
        _record_login_failure(client_ip)
        error = '密码错误'
        logger.warning(f'[登录] 密码错误 IP={client_ip} 剩余尝试={remaining - 1}')
    return render_template('login.html', error=error, version=VERSION,
                          strict_password=STRICT_PASSWORD)


@app.route('/logout', methods=['POST'])
def logout() -> Response:
    session.clear()
    return redirect(url_for('login'))


@app.route('/share/login', methods=['GET', 'POST'])
def share_login() -> Union[str, Response]:
    """好友分享访客登录：独立访客密码，只授予订阅海报墙访客权限"""
    enabled, stored = guest_access.is_enabled()
    if not enabled:
        return render_template('share_login.html', error='好友分享访问未开启',
                               version=VERSION, disabled=True), 403
    if _guest_session_valid():
        return redirect('/share/subscriptions')

    error: Optional[str] = None
    if request.method == 'POST':
        client_ip: str = _get_client_ip()
        allowed, remaining = _check_login_rate_limit(client_ip)
        if not allowed:
            return render_template('share_login.html', error=f'登录尝试过多，请 {remaining} 秒后重试',
                                   version=VERSION), 429
        password: str = request.form.get('password', '')
        if guest_access.verify_password(password, stored):
            _clear_login_attempts(client_ip)
            session.clear()
            session['guest_access'] = 'share_subscriptions'
            session['guest_pw_sig'] = guest_access.session_signature()
            session.permanent = True
            _get_csrf_token()
            next_url = request.args.get('next') or '/share/subscriptions'
            if not next_url.startswith('/share'):
                next_url = '/share/subscriptions'
            return redirect(next_url)
        _record_login_failure(client_ip)
        error = '访客密码错误'
        logger.warning(f'[分享登录] 访客密码错误 IP={client_ip} 剩余尝试={remaining - 1}')
    return render_template('share_login.html', error=error, version=VERSION)


@app.route('/share/logout', methods=['POST'])
def share_logout() -> Response:
    session.pop('guest_access', None)
    session.pop('guest_pw_sig', None)
    if not session.get('logged_in'):
        session.clear()
    return redirect(url_for('share_login'))


@app.route('/health')
def health() -> Response:
    return jsonify({'status': 'ok', 'version': VERSION})


# ==================== 待办记事本 ====================
# 服务端存储：跟随账号而非浏览器，换设备待办也在
NOTES_FILE: str = os.path.join(DATA_DIR, 'notes.json')
_notes_lock: threading.Lock = threading.Lock()


def _load_notes() -> List[Dict[str, Any]]:
    """读取待办列表（损坏时重置为空，不影响主流程）"""
    with _notes_lock:
        if os.path.exists(NOTES_FILE):
            try:
                with open(NOTES_FILE, 'r', encoding='utf-8') as f:
                    data = json.load(f)
                if isinstance(data, list):
                    return data
            except (json.JSONDecodeError, OSError) as e:
                logger.warning(f'[待办] 文件读取失败，重置为空: {e}')
    return []


def _save_notes(notes: List[Dict[str, Any]]) -> None:
    with _notes_lock:
        try:
            with open(NOTES_FILE, 'w', encoding='utf-8') as f:
                json.dump(notes, f, ensure_ascii=False, indent=2)
        except OSError as e:
            logger.error(f'[待办] 保存失败: {e}')
            raise


def _normalize_note(note: Any) -> Optional[Dict[str, Any]]:
    """校验单条待办：text 必须是非空字符串且长度合理，done 必须是布尔"""
    if not isinstance(note, dict):
        return None
    text = note.get('text')
    if not isinstance(text, str) or not text.strip() or len(text) > 500:
        return None
    done = note.get('done', False)
    if not isinstance(done, bool):
        done = bool(done)
    return {'text': text.strip(), 'done': done}


@app.route('/api/notes', methods=['GET'])
def notes_get() -> Response:
    return jsonify({'success': True, 'notes': _load_notes()})


@app.route('/api/notes', methods=['POST'])
def notes_save() -> Response:
    """整体保存待办列表（前端本地编辑，失焦/变更时整体提交）"""
    data = request.get_json(silent=True)
    if not isinstance(data, dict) or not isinstance(data.get('notes'), list):
        return jsonify({'success': False, 'message': '数据格式错误'}), 400
    if len(data['notes']) > 200:
        return jsonify({'success': False, 'message': '待办数量超过上限200条'}), 400
    notes: List[Dict[str, Any]] = []
    for note in data['notes']:
        normalized = _normalize_note(note)
        if normalized is not None:
            notes.append(normalized)
    try:
        _save_notes(notes)
        return jsonify({'success': True, 'count': len(notes)})
    except OSError as e:
        return jsonify({'success': False, 'message': f'保存失败: {e}'}), 500

# ===== 日志查看 =====

@app.route('/logs')
def logs_page():
    return render_template('logs.html', version=VERSION)


@app.route('/logs/api')
def logs_api():
    """读取日志文件，支持按关键词/级别筛选，返回最近N条"""
    keyword = request.args.get('keyword', '').strip()
    level = request.args.get('level', '').strip().upper()
    try:
        limit = int(request.args.get('limit', 200))
        limit = min(limit, 1000)
    except Exception:
        limit = 200

    if not os.path.exists(LOG_FILE):
        return jsonify({'success': True, 'lines': [], 'total': 0})

    try:
        with open(LOG_FILE, 'r', encoding='utf-8', errors='replace') as f:
            all_lines = f.readlines()

        # 按关键词和级别筛选
        filtered = []
        for line in all_lines:
            line_s = line.rstrip('\n\r')
            if keyword and keyword not in line_s:
                continue
            if level:
                if f'[{level}]' not in line_s:
                    continue
            filtered.append(line_s)

        total = len(filtered)
        # 返回最新的limit条
        lines = filtered[-limit:]

        return jsonify({'success': True, 'lines': lines, 'total': total})
    except Exception as e:
        return jsonify({'success': False, 'message': str(e)})


@app.route('/logs/stream')
def logs_stream():
    """SSE 实时日志流：先推送历史日志，再持续推送新日志"""
    keyword = request.args.get('keyword', '').strip()
    level = request.args.get('level', '').strip().upper()
    try:
        limit = int(request.args.get('limit', 200))
        limit = min(limit, 1000)
    except Exception:
        limit = 200

    def generate():
        # 1. 创建订阅队列
        q = queue.Queue(maxsize=500)
        with _log_subscribers_lock:
            _log_subscribers.append(q)

        # SSE 连接最大时长 30 分钟，超时后客户端会自动重连
        max_duration = 30 * 60
        start_time = time.time()

        try:
            # 0. 立即发送一个 SSE 注释，让浏览器立刻触发 onopen
            yield ': connected\n\n'

            # 2. 推送历史日志（最新的 limit 条）
            if os.path.exists(LOG_FILE):
                with open(LOG_FILE, 'r', encoding='utf-8', errors='replace') as f:
                    all_lines = f.readlines()
                history = []
                for line in all_lines:
                    line = line.rstrip('\n\r')
                    if keyword and keyword not in line:
                        continue
                    if level and f'[{level}]' not in line:
                        continue
                    history.append(line)
                history = history[-limit:]

                # 批量发送，每50行打包一次
                batch = []
                for i, line in enumerate(history):
                    batch.append(f'data: {line}\n\n')
                    if len(batch) >= 50 or i == len(history) - 1:
                        yield ''.join(batch)
                        batch = []

            # 3. 持续推送新日志
            while True:
                # 超过最大连接时长，主动断开让客户端重连
                if time.time() - start_time > max_duration:
                    yield ': reconnect\n\n'
                    break
                try:
                    msg = q.get(timeout=15)
                    # 应用筛选
                    if keyword and keyword not in msg:
                        continue
                    if level and f'[{level}]' not in msg:
                        continue
                    yield f'data: {msg}\n\n'
                except queue.Empty:
                    # 发送心跳保持连接
                    yield ': heartbeat\n\n'
        finally:
            with _log_subscribers_lock:
                if q in _log_subscribers:
                    _log_subscribers.remove(q)

    return Response(
        stream_with_context(generate()),
        mimetype='text/event-stream',
        headers={
            'Cache-Control': 'no-cache',
            'X-Accel-Buffering': 'no',
            'Connection': 'keep-alive'
        }
    )


@app.route('/logs/clear', methods=['POST'])
def logs_clear():
    """清空日志文件"""
    try:
        if os.path.exists(LOG_FILE):
            # 先刷新并关闭 RotatingFileHandler 的文件句柄，避免句柄继续写入旧缓冲
            for h in list(logger.handlers):
                if isinstance(h, RotatingFileHandler):
                    h.flush()
                    # 轮转：将当前文件移到 .1，并创建新的空文件
                    h.doRollover()
            logger.info('[日志] 日志已清空')
        return jsonify({'success': True, 'message': '日志已清空'})
    except Exception as e:
        logger.error(f'[日志] 清空失败: {e}')
        return jsonify({'success': False, 'message': '清空日志失败'}), 500


# ==================== 蓝图注册 ====================

for _bp in (movies_bp, douban_bp, forum_bp, media_bp, cloud115_bp, wechat_bp, jellyfin_bp, subscription_bp):
    app.register_blueprint(_bp)
logger.info('[启动] 蓝图已注册: movies/douban/forum/media/cloud115/wechat/jellyfin/subscription')


if __name__ == '__main__':
    debug = os.environ.get('FLASK_DEBUG', 'false').lower() == 'true'

    # 初始化调度器（debug 模式下 reloader 会起两次进程，只在主进程初始化）
    if not debug or os.environ.get('WERKZEUG_RUN_MAIN') == 'true':
        try:
            scheduler.start()
            _reschedule_auto_sync()
            _reschedule_forum_monitor()
            _reschedule_forum_monitor_progress_push()
            _reschedule_subscription_jobs()
            logger.info('[调度器] APScheduler 已启动')
        except Exception as e:
            logger.error(f'[调度器] 启动失败: {e}')

    # threaded=True: 多线程处理请求，避免 SSE 长连接阻塞其他请求
    app.run(host='0.0.0.0', port=3698, debug=debug, threaded=True)
