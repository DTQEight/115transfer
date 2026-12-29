/* 115Transfer 公共前端逻辑（由 base.html 内联脚本抽出） */

        // 统一的 fetch 封装：自动注入 CSRF token 和 JSON 错误处理
        async function apiFetch(url, options = {}) {
            const method = (options.method || 'GET').toUpperCase();
            const isForm = method !== 'GET' && method !== 'HEAD';

            const headers = options.headers || {};
            headers['Accept'] = 'application/json';
            if (isForm) {
                headers['X-CSRFToken'] = CSRF_TOKEN;
                if (!headers['Content-Type'] && typeof options.body === 'string') {
                    headers['Content-Type'] = 'application/x-www-form-urlencoded';
                }
            }
            options.headers = headers;
            options.credentials = 'same-origin';
            options.cache = 'no-cache';

            // GET 请求自动加时间戳防缓存
            if (method === 'GET') {
                const sep = url.includes('?') ? '&' : '?';
                url = url + sep + '_t=' + Date.now();
            }

            const resp = await fetch(url, options);
            // 401 未登录：跳转登录页
            if (resp.status === 401) {
                window.location.href = '/login?next=' + encodeURIComponent(window.location.pathname);
                throw new Error('未登录');
            }
            // 403/4xx/5xx 错误：统一处理
            if (resp.status >= 400) {
                const text = await resp.text();
                if (text.startsWith('<')) {
                    throw new Error('服务器错误(' + resp.status + ')，请查看日志');
                }
                let msg = '请求失败(' + resp.status + ')';
                try {
                    const result = JSON.parse(text);
                    if (result.message) msg = result.message;
                } catch (e) {}
                throw new Error(msg);
            }
            return resp;
        }

        // ==================== 待办记事本 ====================
        // 服务端存储（DATA_DIR/notes.json），换设备待办也跟着账号走
        var _notes = [];        // [{text: '...', done: false}, ...]
        var _notesLoaded = false;
        var _notesSaving = false;

        async function loadNotes() {
            try {
                const resp = await apiFetch('/api/notes');
                const result = await resp.json();
                if (result.success) {
                    _notes = result.notes || [];
                    _notesLoaded = true;
                    renderNotes();
                }
            } catch (e) {
                document.getElementById('notesList').innerHTML =
                    '<p class="text-danger text-center small">加载失败: ' + escapeHtml(e.message) + '</p>';
            }
        }

        async function saveNotes(silent) {
            if (_notesSaving) return;
            _notesSaving = true;
            try {
                const resp = await apiFetch('/api/notes', {
                    method: 'POST',
                    headers: {'Content-Type': 'application/json'},
                    body: JSON.stringify({notes: _notes})
                });
                const result = await resp.json();
                if (!result.success && !silent) {
                    showToast(result.message || '保存失败', 'danger');
                }
            } catch (e) {
                if (!silent) showToast('待办保存失败: ' + e.message, 'danger');
            } finally {
                _notesSaving = false;
                renderNotes();
            }
        }

        function addNote() {
            const input = document.getElementById('noteInput');
            const text = input.value.trim();
            if (!text) return;
            if (_notes.length >= 200) {
                showToast('待办数量已达上限200条', 'warning');
                return;
            }
            _notes.unshift({text: text, done: false});
            input.value = '';
            saveNotes();
        }

        function toggleNote(idx) {
            if (idx < 0 || idx >= _notes.length) return;
            _notes[idx].done = !_notes[idx].done;
            saveNotes(true);
        }

        function deleteNote(idx) {
            if (idx < 0 || idx >= _notes.length) return;
            _notes.splice(idx, 1);
            saveNotes(true);
        }

        function clearDoneNotes() {
            const doneCount = _notes.filter(n => n.done).length;
            if (doneCount === 0) {
                showToast('没有已完成的待办', 'info');
                return;
            }
            _notes = _notes.filter(n => !n.done);
            saveNotes();
        }

        function renderNotes() {
            const listEl = document.getElementById('notesList');
            const statsEl = document.getElementById('noteStats');
            const badgeEl = document.getElementById('notesFabBadge');
            if (!listEl) return;

            const total = _notes.length;
            const undone = _notes.filter(n => !n.done).length;
            statsEl.textContent = total ? `共 ${total} 条 / 待办 ${undone} 条` : '';

            // 悬浮球徽标：仅显示未完成数量
            if (undone > 0) {
                badgeEl.textContent = undone > 99 ? '99+' : undone;
                badgeEl.classList.remove('d-none');
            } else {
                badgeEl.classList.add('d-none');
            }

            if (total === 0) {
                listEl.innerHTML = '<p class="text-muted text-center small">还没有待办，记点什么吧</p>';
                return;
            }

            let html = '';
            _notes.forEach(function(n, i) {
                html += '<div class="note-item' + (n.done ? ' done' : '') + '">';
                html += '<input type="checkbox" class="form-check-input mt-1" ' + (n.done ? 'checked' : '') + ' onchange="toggleNote(' + i + ')">';
                html += '<span class="note-text">' + escapeHtml(n.text) + '</span>';
                html += '<button class="btn-del-note" onclick="deleteNote(' + i + ')" title="删除"><i class="bi bi-x-lg"></i></button>';
                html += '</div>';
            });
            listEl.innerHTML = html;
        }

        // 首次打开面板时加载；Enter 快速添加
        document.getElementById('notesOffcanvas').addEventListener('show.bs.offcanvas', function() {
            if (!_notesLoaded) loadNotes();
        });
        document.getElementById('noteInput').addEventListener('keydown', function(e) {
            if (e.key === 'Enter') {
                e.preventDefault();
                addNote();
            }
        });

        async function doLogout() {
            const form = document.createElement('form');
            form.method = 'POST';
            form.action = '/logout';
            const csrf = document.createElement('input');
            csrf.type = 'hidden';
            csrf.name = 'csrf_token';
            csrf.value = CSRF_TOKEN;
            form.appendChild(csrf);
            document.body.appendChild(form);
            form.submit();
        }

        function showToast(message, type = 'success') {
            const icons = { success: 'check-circle-fill', danger: 'exclamation-triangle-fill', info: 'info-circle-fill', warning: 'exclamation-triangle-fill' };
            const bgClass = { success: 'bg-success', danger: 'bg-danger', info: 'bg-info', warning: 'bg-warning' };
            const toastEl = document.createElement('div');
            toastEl.className = `toast align-items-center text-white ${bgClass[type] || 'bg-info'} border-0`;
            toastEl.setAttribute('role', 'alert');
            // 使用 textContent 避免 XSS，图标用 innerHTML 单独设置
            toastEl.innerHTML = `
                <div class="d-flex">
                    <div class="toast-body"><i class="bi bi-${icons[type] || 'info-circle-fill'} me-2"></i><span class="toast-msg"></span></div>
                    <button type="button" class="btn-close btn-close-white me-2 m-auto" data-bs-dismiss="toast"></button>
                </div>
            `;
            // message 用 textContent 设置，防止 XSS
            toastEl.querySelector('.toast-msg').textContent = message;
            document.getElementById('toastContainer').appendChild(toastEl);
            const toast = new bootstrap.Toast(toastEl, { delay: 3000 });
            toast.show();
            toastEl.addEventListener('hidden.bs.toast', () => toastEl.remove());
        }

        // 全局 HTML 转义函数，供所有模板使用
        function escapeHtml(str) {
            if (str === null || str === undefined) return '';
            return String(str)
                .replace(/&/g, '&amp;')
                .replace(/</g, '&lt;')
                .replace(/>/g, '&gt;')
                .replace(/"/g, '&quot;')
                .replace(/'/g, '&#39;');
        }

        function showLoading() {
            document.getElementById('loadingOverlay').style.display = 'flex';
        }
        
        function hideLoading() {
            document.getElementById('loadingOverlay').style.display = 'none';
        }

        const themeToggle = document.getElementById('themeToggle');
        const html = document.documentElement;

        // 主题已在 <head> 的早脚本里同步应用（防止首屏白闪），这里只同步图标
        updateThemeIcon(html.getAttribute('data-bs-theme') || 'light');

        themeToggle.addEventListener('click', () => {
            const currentTheme = html.getAttribute('data-bs-theme');
            const newTheme = currentTheme === 'light' ? 'dark' : 'light';
            html.setAttribute('data-bs-theme', newTheme);
            html.style.backgroundColor = newTheme === 'dark' ? '#1a1a2e' : '#f0f2f5';
            localStorage.setItem('theme', newTheme);
            updateThemeIcon(newTheme);
        });
        
        function updateThemeIcon(theme) {
            themeToggle.innerHTML = theme === 'light' ? '<i class="bi bi-moon"></i>' : '<i class="bi bi-sun"></i>';
        }

        async function deleteMovie(id, page, doubanUrl) {
            if (confirm('确定要删除这部电影吗？')) {
                showLoading();
                try {
                    let url = page ? `/delete/${id}?page=${page}` : `/delete/${id}`;
                    if (doubanUrl) url += `&url=${encodeURIComponent(doubanUrl)}`;
                    const response = await apiFetch(url, { method: 'POST' });
                    const result = await response.json();
                    showToast(result.message, result.success ? 'success' : 'danger');
                    if (result.success) {
                        location.reload();
                    }
                } catch (e) {
                    showToast(e.message, 'danger');
                } finally {
                    hideLoading();
                }
            }
        }

        function showEditModal(id, page, name, magnet, doubanUrl) {
            document.getElementById('editId').value = id;
            document.getElementById('editPage').value = page;
            document.getElementById('editName').value = name;
            document.getElementById('editMagnet').value = magnet;
            document.getElementById('editUrl').value = doubanUrl || '';
            new bootstrap.Modal(document.getElementById('editModal')).show();
        }

        const tbodyEl = document.querySelector('tbody');
        if (tbodyEl) {
            tbodyEl.addEventListener('click', (e) => {
                const btn = e.target.closest('.edit-btn');
                if (btn) {
                    const { id, page, name, magnet, url } = btn.dataset;
                    showEditModal(id, page, name, magnet, url);
                }
            });
        }

        async function updateMovie() {
            const id = document.getElementById('editId').value;
            const page = document.getElementById('editPage').value;
            const name = document.getElementById('editName').value;
            const magnet = document.getElementById('editMagnet').value;
            const doubanUrl = document.getElementById('editUrl').value;

            showLoading();
            try {
                const body = `page=${page}&name=${encodeURIComponent(name)}&magnet=${encodeURIComponent(magnet)}` +
                    (doubanUrl ? `&url=${encodeURIComponent(doubanUrl)}` : '');
                const response = await apiFetch(`/update/${id}`, {
                    method: 'POST',
                    headers: {'Content-Type': 'application/x-www-form-urlencoded'},
                    body: body
                });
                const result = await response.json();
                showToast(result.message, result.success ? 'success' : 'danger');
                if (result.success) {
                    location.reload();
                }
            } catch (e) {
                showToast(e.message, 'danger');
            } finally {
                hideLoading();
            }
        }

        async function copyMagnet(id, page) {
            showLoading();
            try {
                const response = await apiFetch(`/copy_magnet/${id}/${page}`);
                const result = await response.json();
                if (result.success) {
                    copyToClipboard(result.magnet);
                } else {
                    showToast('磁力链接为空，无法复制', 'danger');
                }
            } catch (e) {
                showToast(e.message, 'danger');
            } finally {
                hideLoading();
            }
        }
        
        function copyToClipboard(text) {
            if (navigator.clipboard && window.isSecureContext) {
                navigator.clipboard.writeText(text).then(() => {
                    showToast('已复制到剪贴板');
                }).catch(() => {
                    fallbackCopy(text);
                });
            } else {
                fallbackCopy(text);
            }
        }
        
        function fallbackCopy(text) {
            const textarea = document.createElement('textarea');
            textarea.value = text;
            textarea.style.position = 'fixed';
            textarea.style.left = '-9999px';
            document.body.appendChild(textarea);
            textarea.select();
            
            try {
                document.execCommand('copy');
                showToast('已复制到剪贴板');
            } catch (err) {
                showToast('复制失败，请手动复制', 'danger');
            }
            
            document.body.removeChild(textarea);
        }

        async function open115Settings() {
            document.getElementById('cookie115Status').innerHTML = '';
            try {
                const resp = await apiFetch('/cloud115/config');
                const result = await resp.json();
                if (result.has_cookie) {
                    document.getElementById('cookie115Status').innerHTML = `<span class="text-success"><i class="bi bi-check-circle me-1"></i>当前Cookie: ${result.cookie_masked}</span>`;
                } else {
                    document.getElementById('cookie115Status').innerHTML = '<span class="text-warning"><i class="bi bi-exclamation-circle me-1"></i>未配置Cookie</span>';
                }
            } catch (e) {}
            try {
                const pathResp = await apiFetch('/cloud115/save_path');
                const pathResult = await pathResp.json();
                document.getElementById('savedDirPath').textContent = pathResult.path_name || '根目录';
            } catch (e) {
                document.getElementById('savedDirPath').textContent = '根目录';
            }
            currentDirId = '0';
            dirPathStack = [{id: '0', name: '根目录'}];
            document.getElementById('currentDirId').value = '0';
            await loadDirs('0');
            new bootstrap.Modal(document.getElementById('settings115Modal')).show();
        }

        async function save115Cookie() {
            const cookie = document.getElementById('cookie115').value.trim();
            if (!cookie) {
                showToast('请输入Cookie', 'danger');
                return;
            }
            showLoading();
            try {
                const resp = await apiFetch('/cloud115/config', {
                    method: 'POST',
                    headers: {'Content-Type': 'application/x-www-form-urlencoded'},
                    body: `cookie=${encodeURIComponent(cookie)}`
                });
                const result = await resp.json();
                showToast(result.message, result.success ? 'success' : 'danger');
                if (result.success) {
                    bootstrap.Modal.getInstance(document.getElementById('settings115Modal')).hide();
                }
            } catch (e) {
                showToast('保存失败', 'danger');
            }
            hideLoading();
        }

        async function verify115Cookie() {
            const statusEl = document.getElementById('cookie115Status');
            statusEl.innerHTML = '<span class="text-info"><i class="bi bi-arrow-repeat me-1"></i>验证中...</span>';
            try {
                const resp = await apiFetch('/cloud115/verify', { method: 'POST' });
                const result = await resp.json();
                if (result.success) {
                    statusEl.innerHTML = `<span class="text-success"><i class="bi bi-check-circle me-1"></i>${result.message}</span>`;
                } else {
                    statusEl.innerHTML = `<span class="text-danger"><i class="bi bi-x-circle me-1"></i>${result.message}</span>`;
                }
            } catch (e) {
                statusEl.innerHTML = '<span class="text-danger"><i class="bi bi-x-circle me-1"></i>验证请求失败</span>';
            }
        }

        async function openWechatSettings() {
            try {
                const resp = await apiFetch('/wechat/config');
                const result = await resp.json();
                if (result.corpid) document.getElementById('wechatCorpid').value = result.corpid;
                if (result.agentid) document.getElementById('wechatAgentid').value = result.agentid;
                if (result.token) document.getElementById('wechatToken').value = result.token;
                if (result.encoding_aes_key) document.getElementById('wechatEncodingAesKey').value = result.encoding_aes_key;
                const callbackUrl = result.callback_url || (window.location.origin + '/wechat/callback');
                document.getElementById('wechatCallbackUrl').value = callbackUrl;
                const proxyUrl = result.proxy_url || (window.location.origin + '/wechat/proxy');
                document.getElementById('wechatProxyUrl').value = proxyUrl;
                document.getElementById('wechatStatus').innerHTML = result.configured ?
                    '<span class="text-success"><i class="bi bi-check-circle me-1"></i>已配置</span>' :
                    '<span class="text-warning"><i class="bi bi-exclamation-circle me-1"></i>未配置</span>';
            } catch (e) {}
            new bootstrap.Modal(document.getElementById('wechatSettingsModal')).show();
        }

        async function saveWechatConfig() {
            const corpid = document.getElementById('wechatCorpid').value.trim();
            const corpsecret = document.getElementById('wechatCorpsecret').value.trim();
            const agentid = document.getElementById('wechatAgentid').value.trim();
            const token = document.getElementById('wechatToken').value.trim();
            const encoding_aes_key = document.getElementById('wechatEncodingAesKey').value.trim();
            const callback_url = document.getElementById('wechatCallbackUrl').value.trim();
            const proxy_url = document.getElementById('wechatProxyUrl').value.trim();
            if (!corpid || !corpsecret) {
                showToast('企业ID和应用Secret不能为空', 'danger');
                return;
            }
            showLoading();
            try {
                const resp = await apiFetch('/wechat/config', {
                    method: 'POST',
                    headers: {'Content-Type': 'application/x-www-form-urlencoded'},
                    body: `corpid=${encodeURIComponent(corpid)}&corpsecret=${encodeURIComponent(corpsecret)}&agentid=${encodeURIComponent(agentid)}&token=${encodeURIComponent(token)}&encoding_aes_key=${encodeURIComponent(encoding_aes_key)}&callback_url=${encodeURIComponent(callback_url)}&proxy_url=${encodeURIComponent(proxy_url)}`
                });
                const result = await resp.json();
                showToast(result.message, result.success ? 'success' : 'danger');
                if (result.success) {
                    bootstrap.Modal.getInstance(document.getElementById('wechatSettingsModal')).hide();
                }
            } catch (e) {
                showToast('保存失败', 'danger');
            }
            hideLoading();
        }

        function copyWechatCallbackUrl() {
            const url = document.getElementById('wechatCallbackUrl').value;
            copyToClipboard(url);
        }

        function copyWechatProxyUrl() {
            const url = document.getElementById('wechatProxyUrl').value;
            copyToClipboard(url);
        }

        async function createWechatMenu() {
            const statusEl = document.getElementById('wechatMenuStatus');
            statusEl.innerHTML = '<span class="text-info"><i class="bi bi-arrow-repeat me-1"></i>创建中...</span>';
            try {
                const resp = await apiFetch('/wechat/menu', { method: 'POST' });
                const result = await resp.json();
                if (result.success) {
                    statusEl.innerHTML = '<span class="text-success"><i class="bi bi-check-circle me-1"></i>创建成功</span>';
                } else {
                    statusEl.innerHTML = `<span class="text-danger"><i class="bi bi-x-circle me-1"></i>${result.message}</span>`;
                }
            } catch (e) {
                statusEl.innerHTML = '<span class="text-danger"><i class="bi bi-x-circle me-1"></i>请求失败</span>';
            }
        }

        // ===== Jellyfin 入库状态 =====
        let _jellyfinSelectedIds = [];

        async function openJellyfinSettings() {
            document.getElementById('jellyfinStatus').innerHTML = '';
            document.getElementById('jellyfinLibStatus').innerHTML = '';
            document.getElementById('jellyfinLibList').innerHTML = '<div class="text-muted small">加载中...</div>';
            _jellyfinSelectedIds = [];
            try {
                const resp = await apiFetch('/jellyfin/config');
                const result = await resp.json();
                document.getElementById('jellyfinBaseUrl').value = result.base_url || '';
                document.getElementById('jellyfinApiKey').value = result.api_key_masked || '';
                document.getElementById('jellyfinWebhookToken').value = result.webhook_token || '';
                document.getElementById('jellyfinWebhookUrl').textContent = result.webhook_url || '';
                _jellyfinSelectedIds = result.library_ids || [];
                document.getElementById('jellyfinStatus').innerHTML = result.configured ?
                    '<span class="text-success"><i class="bi bi-check-circle me-1"></i>已配置</span>' :
                    '<span class="text-warning"><i class="bi bi-exclamation-circle me-1"></i>未配置</span>';
                // 已配置时拉取媒体库列表预填
                if (result.configured) {
                    await testJellyfinLibraries();
                } else {
                    document.getElementById('jellyfinLibList').innerHTML = '<div class="text-muted small">填写地址和API Key后点击上方按钮获取媒体库列表</div>';
                }
            } catch (e) {
                document.getElementById('jellyfinStatus').innerHTML = '<span class="text-danger"><i class="bi bi-x-circle me-1"></i>配置读取失败</span>';
            }
            new bootstrap.Modal(document.getElementById('jellyfinSettingsModal')).show();
        }

        function renderJellyfinLibraries(libs, selectedIds) {
            const listEl = document.getElementById('jellyfinLibList');
            if (!libs || libs.length === 0) {
                listEl.innerHTML = '<div class="text-muted small">未获取到媒体库</div>';
                return;
            }
            const sel = new Set(selectedIds || []);
            listEl.innerHTML = libs.map(lib => `
                <div class="form-check">
                    <input class="form-check-input jellyfin-lib-cb" type="checkbox" value="${escapeHtml(lib.id)}" id="jfLib-${escapeHtml(lib.id)}" ${sel.has(lib.id) ? 'checked' : ''}>
                    <label class="form-check-label" for="jfLib-${escapeHtml(lib.id)}">${escapeHtml(lib.name || lib.id)}</label>
                </div>
            `).join('');
        }

        async function testJellyfinLibraries() {
            const baseUrl = document.getElementById('jellyfinBaseUrl').value.trim();
            const apiKey = document.getElementById('jellyfinApiKey').value.trim();
            const statusEl = document.getElementById('jellyfinLibStatus');
            const listEl = document.getElementById('jellyfinLibList');
            statusEl.innerHTML = '<span class="text-info">获取中...</span>';
            try {
                // 有未掩码的临时输入则带参数测试；否则后端用已保存配置
                let url = '/jellyfin/libraries';
                if (baseUrl && apiKey && !apiKey.startsWith('****')) {
                    url += `?base_url=${encodeURIComponent(baseUrl)}&api_key=${encodeURIComponent(apiKey)}`;
                }
                const resp = await apiFetch(url);
                const result = await resp.json();
                if (!result.success) {
                    statusEl.innerHTML = `<span class="text-danger">${escapeHtml(result.message)}</span>`;
                    listEl.innerHTML = '<div class="text-muted small">获取失败</div>';
                    return;
                }
                statusEl.innerHTML = `<span class="text-success">共 ${result.libraries.length} 个媒体库</span>`;
                renderJellyfinLibraries(result.libraries, _jellyfinSelectedIds);
            } catch (e) {
                statusEl.innerHTML = '<span class="text-danger">请求失败</span>';
                listEl.innerHTML = '<div class="text-muted small">获取失败</div>';
            }
        }

        function genJellyfinWebhookToken() {
            const buf = new Uint8Array(16);
            crypto.getRandomValues(buf);
            document.getElementById('jellyfinWebhookToken').value =
                Array.from(buf, b => b.toString(16).padStart(2, '0')).join('');
        }

        async function saveJellyfinConfig() {
            const baseUrl = document.getElementById('jellyfinBaseUrl').value.trim().replace(/\/+$/, '');
            const apiKey = document.getElementById('jellyfinApiKey').value.trim();
            const libIds = Array.from(document.querySelectorAll('.jellyfin-lib-cb:checked')).map(cb => cb.value);
            if (!baseUrl || !apiKey) {
                showToast('地址和API Key不能为空', 'danger');
                return;
            }
            showLoading();
            try {
                // key 为掩码(未改)时发 '****' 哨兵，后端保留原值；否则发新 key
                const submitKey = apiKey.startsWith('****') ? '****' : apiKey;
                const webhookToken = document.getElementById('jellyfinWebhookToken').value.trim();
                const resp = await apiFetch('/jellyfin/config', {
                    method: 'POST',
                    headers: {'Content-Type': 'application/x-www-form-urlencoded'},
                    body: `base_url=${encodeURIComponent(baseUrl)}&api_key=${encodeURIComponent(submitKey)}&library_ids=${encodeURIComponent(libIds.join(','))}&webhook_token=${encodeURIComponent(webhookToken)}`
                });
                const result = await resp.json();
                showToast(result.message, result.success ? 'success' : 'danger');
                if (result.success) {
                    _jellyfinSelectedIds = libIds;
                    bootstrap.Modal.getInstance(document.getElementById('jellyfinSettingsModal')).hide();
                }
            } catch (e) {
                showToast('保存失败', 'danger');
            }
            hideLoading();
        }

        async function refreshJellyfinStatus() {
            showLoading();
            try {
                const resp = await apiFetch('/jellyfin/refresh', { method: 'POST' });
                const result = await resp.json();
                showToast(result.message, result.success ? 'success' : 'danger');
                if (result.success) {
                    // 纯本地IMDb比对，同步完成，刷新页面看 ✓ 标记
                    setTimeout(() => window.location.reload(), 800);
                }
            } catch (e) {
                showToast('刷新失败', 'danger');
            }
            hideLoading();
        }

        let currentDirId = '0';
        let dirPathStack = [{id: '0', name: '根目录'}];

        function openDirSelector() {
            open115Settings();
        }

        async function loadDirs(cid) {
            const dirListEl = document.getElementById('dirList');
            dirListEl.innerHTML = '<p class="text-muted text-center"><i class="bi bi-arrow-repeat me-1"></i>加载中...</p>';

            try {
                const resp = await apiFetch(`/cloud115/dirs?cid=${cid}`);
                const result = await resp.json();
                
                if (result.success && result.dirs.length > 0) {
                    let html = '<div class="list-group">';
                    result.dirs.forEach(dir => {
                        const safeName = escapeHtml(dir.name);
                        html += `<button type="button" class="list-group-item list-group-item-action rounded-2 mb-1" onclick="navigateToDir('${dir.cid}', this.dataset.name)" data-name="${safeName}">
                            <i class="bi bi-folder2 me-2 text-warning"></i>${safeName}
                        </button>`;
                    });
                    html += '</div>';
                    dirListEl.innerHTML = html;
                } else {
                    dirListEl.innerHTML = '<p class="text-muted text-center"><i class="bi bi-folder2-open me-1"></i>此目录为空</p>';
                }
            } catch (e) {
                dirListEl.innerHTML = '<p class="text-danger text-center"><i class="bi bi-x-circle me-1"></i>加载失败</p>';
            }
        }

        async function navigateToDir(cid, name) {
            currentDirId = cid;
            dirPathStack.push({id: cid, name: name});
            document.getElementById('currentDirId').value = cid;
            document.getElementById('currentDirPath').textContent = dirPathStack.map(d => d.name).join(' / ');
            await loadDirs(cid);
        }

        async function navigateToParent() {
            if (dirPathStack.length > 1) {
                dirPathStack.pop();
                const parent = dirPathStack[dirPathStack.length - 1];
                currentDirId = parent.id;
                document.getElementById('currentDirId').value = parent.id;
                document.getElementById('currentDirPath').textContent = dirPathStack.map(d => d.name).join(' / ');
                await loadDirs(parent.id);
            }
        }

        async function setAsDefaultDir() {
            showLoading();
            try {
                const pathName = dirPathStack.map(d => d.name).join('/');
                const resp = await apiFetch('/cloud115/save_path', {
                    method: 'POST',
                    headers: {'Content-Type': 'application/x-www-form-urlencoded'},
                    body: `path_id=${currentDirId}&path_name=${encodeURIComponent(pathName)}`
                });
                const result = await resp.json();
                showToast(result.message, result.success ? 'success' : 'danger');
                if (result.success) {
                    document.getElementById('savedDirPath').textContent = pathName;
                }
            } catch (e) {
                showToast('设置失败', 'danger');
            }
            hideLoading();
        }

        // ===== 论坛搜索磁力链接（全局共用：index / search 页按钮触发） =====
        var magnetSearchMovieId = 0;
        var magnetSearchMoviePage = 0;
        var magnetSearchKeyword = '';
        // 三个来源分开保存，各自一个 tab，不做前端分页
        var magnetTabResults = {local: [], bt0: [], remote: []};
        var magnetTabTotals = {local: 0, bt0: 0, remote: 0};
        var magnetActiveTab = 'local';
        // 每个 tab 独立的清晰度筛选状态（'' 表示全部）
        var magnetTabFilter = {local: '', bt0: '', remote: ''};

        function copyText(text) {
            if (navigator.clipboard && navigator.clipboard.writeText) {
                navigator.clipboard.writeText(text).then(function() {
                    showToast('已复制', 'success');
                }).catch(function() { fallbackCopy(text); });
            } else { fallbackCopy(text); }
        }
        function fallbackCopy(text) {
            var ta = document.createElement('textarea');
            ta.value = text;
            ta.style.cssText = 'position:fixed;left:-9999px;top:-9999px';
            document.body.appendChild(ta);
            ta.select();
            try { document.execCommand('copy'); showToast('已复制', 'success'); }
            catch (e) { showToast('复制失败，请手动复制', 'danger'); }
            document.body.removeChild(ta);
        }

        function detectFormat(title) {
            var t = title.toUpperCase();
            if (/DOLBY[\s.]?VISION|DV[\s.]|DoVi/i.test(t)) return '杜比视界';
            if (/\b(4K|2160P)\b/.test(t) && /\b(BLU[\s-]?RAY|REMUX)\b.*\b(原盘|DISC|ISO)\b|\b(原盘|DISC|ISO)\b.*\b(BLU[\s-]?RAY|REMUX)\b/i.test(t)) return '4K蓝光原盘';
            if (/\b3D\b/i.test(t)) return '3D';
            if (/\b(原盘|DISC|ISO)\b/i.test(t) && /\b(BLU[\s-]?RAY|BDREMUX)\b/i.test(t)) return '蓝光原盘';
            if (/\b(4K|2160P)\b/.test(t) && /\b(BLU[\s-]?RAY|BDREMUX|REMUX)\b/i.test(t)) return '4K蓝光';
            if (/\b1080P?\b/.test(t) && /\bREMUX\b/i.test(t)) return '1080P-Remux';
            if (/\b1080P?\b/.test(t) && /\b(BLU[\s-]?RAY|BDRIP|BDREMUX)\b/i.test(t)) return '1080P蓝光';
            if (/\b(4K|2160P)\b/.test(t) && /\b(WEB[\s-]?(DL|RIP)|WEBDL)\b/i.test(t)) return 'WEB-4K';
            if (/\b1080P?\b/.test(t) && /\b(WEB[\s-]?(DL|RIP)|WEBDL)\b/i.test(t)) return 'WEB-1080P';
            if (/\b(4K|2160P)\b/.test(t)) return '4K蓝光';
            if (/\b1080P?\b/.test(t)) return '1080P蓝光';
            return '其他';
        }

        function getFormatBadgeColor(fmt) {
            var colors = {'4K蓝光':'danger','4K蓝光原盘':'danger','杜比视界':'warning text-dark','1080P蓝光':'primary','1080P-Remux':'info text-dark','WEB-4K':'success','WEB-1080P':'success','蓝光原盘':'secondary','3D':'dark','其他':'light text-dark'};
            return colors[fmt] || 'light text-dark';
        }

        // 生成某个来源 tab 的清晰度分类按钮（只统计该 tab 自己的结果）
        function buildMagnetFormatFilterHtml(key) {
            var list = magnetTabResults[key] || [];
            var counts = {};
            var order = ['4K蓝光','4K蓝光原盘','1080P蓝光','1080P-Remux','WEB-4K','WEB-1080P','杜比视界','蓝光原盘','3D','其他'];
            list.forEach(function(r) {
                var fmt = r._format || '其他';
                counts[fmt] = (counts[fmt] || 0) + 1;
            });
            var active = magnetTabFilter[key] || '';
            var html = '<div class="d-flex flex-wrap gap-1 mb-2">';
            html += '<button type="button" class="btn btn-sm ' + (!active ? 'btn-dark' : 'btn-outline-dark') +
                '" onclick="filterMagnetFormatForTab(\'' + key + '\', \'\')">全部 (' + list.length + ')</button>';
            order.forEach(function(fmt) {
                if (!counts[fmt]) return;
                var color = getFormatBadgeColor(fmt);
                var cls = active === fmt ? 'btn-' + color : 'btn-outline-' + color;
                html += '<button type="button" class="btn btn-sm ' + cls +
                    '" onclick="filterMagnetFormatForTab(\'' + key + '\', \'' + fmt + '\')">' +
                    fmt + ' (' + counts[fmt] + ')</button>';
            });
            html += '</div>';
            return html;
        }

        // 按清晰度筛选指定 tab 的列表（只影响当前 tab，不重新发起搜索）
        function filterMagnetFormatForTab(key, fmt) {
            magnetTabFilter[key] = fmt || '';
            var box = document.getElementById('magnet-format-filter-' + key);
            if (box) box.innerHTML = buildMagnetFormatFilterHtml(key);
            var pane = document.querySelector('[data-magnet-tab-pane="' + key + '"]');
            if (!pane) return;
            var shown = 0;
            pane.querySelectorAll('.magnet-search-item').forEach(function(el) {
                var visible = !fmt || el.dataset.format === fmt;
                el.style.display = visible ? '' : 'none';
                if (visible) shown++;
            });
            var statusEl = document.getElementById('magnet-filter-status-' + key);
            if (statusEl) {
                statusEl.textContent = fmt ? ('已筛选 ' + fmt + '：' + shown + ' 条') : '';
            }
        }

        function showMagnetTab(key) {
            magnetActiveTab = key;
            document.querySelectorAll('[data-magnet-tab-btn]').forEach(function(btn) {
                var active = btn.dataset.magnetTabBtn === key;
                btn.classList.toggle('active', active);
                btn.classList.toggle('btn-dark', active);
                btn.classList.toggle('btn-outline-secondary', !active);
            });
            document.querySelectorAll('[data-magnet-tab-pane]').forEach(function(pane) {
                pane.style.display = pane.dataset.magnetTabPane === key ? '' : 'none';
            });
        }

        // 事件委托：点击搜索按钮
        document.addEventListener('click', function(e) {
            var btn = e.target.closest('.search-magnet-btn');
            if (!btn) return;
            var movieName = btn.dataset.name || '';
            var movieId = btn.dataset.id || '';
            var moviePage = btn.dataset.page || '';
            searchForumForMovie(movieName, movieId, moviePage);
        });

        function searchForumForMovie(movieName, movieId, moviePage) {
            magnetSearchMovieId = movieId;
            magnetSearchMoviePage = moviePage;
            magnetSearchKeyword = movieName;
            document.getElementById('magnetSearchQuery').value = movieName;
            document.getElementById('magnetSearchResults').innerHTML = '<p class="text-muted text-center"><i class="bi bi-arrow-repeat me-1"></i>搜索中...</p>';
            new bootstrap.Modal(document.getElementById('magnetSearchModal')).show();
            doSearchForumMagnet(movieName, 1);
        }

        async function searchForumMagnet() {
            var query = document.getElementById('magnetSearchQuery').value.trim();
            if (!query) return;
            magnetSearchKeyword = query;
            await doSearchForumMagnet(query, 1);
        }

        function magnetItemId(key, tid) {
            return 'magnet-' + key + '-' + String(tid).replace(/[^a-zA-Z0-9_-]/g, '_');
        }

        // 渲染单个来源 tab 的内容（列表可滚动，无分页）
        function renderMagnetTabPane(key, meta) {
            var list = magnetTabResults[key] || [];
            var html = '<div data-magnet-tab-pane="' + key + '" style="display:' + (key === magnetActiveTab ? '' : 'none') + ';">';
            if (list.length === 0) {
                var tip = key === 'bt0' ? '2bt0 资源库未配置或无结果' : '无结果';
                html += '<p class="text-muted text-center py-3 mb-0">' + tip + '</p></div>';
                return html;
            }
            html += '<div class="d-flex gap-2 align-items-center flex-wrap mb-1">';
            html += '<span class="badge bg-' + meta.badge + '">来源：' + meta.label + '</span>';
            html += '<button class="btn btn-sm btn-warning" onclick="batchFetchMagnets(\'' + key + '\')">' +
                '<i class="bi bi-lightning-charge me-1"></i>批量获取本 tab 磁力</button>';
            html += '<span class="text-muted small" id="magnet-batch-status-' + key + '"></span>';
            html += '</div>';
            // 清晰度分类：按本 tab 结果统计，点击只筛选当前 tab
            html += '<div id="magnet-format-filter-' + key + '">' + buildMagnetFormatFilterHtml(key) + '</div>';
            html += '<div class="text-muted small mb-1" id="magnet-filter-status-' + key + '"></div>';
            html += '<div class="list-group" style="max-height:340px;overflow-y:auto;">';
            list.forEach(function(r) {
                var title = escapeHtml(r.title || '');
                var fmt = r._format || '其他';
                var badgeColor = getFormatBadgeColor(fmt);
                var isBt0 = (key === 'bt0');
                var isCached = (key === 'bt0');
                var metaParts = [r.forum || ''];
                if (r.size) metaParts.push(r.size);
                if (!isCached) metaParts.push((r.replies || '0') + '回复', (r.views || '0') + '查看');
                if (r.date) metaParts.push(r.date);
                var sizeBadge = r.size ? '<span class="badge bg-secondary ms-1">' + escapeHtml(r.size) + '</span>' : '';
                var directMagnet = r.magnet || '';
                var sourceLabel = isBt0 ? '2bt0 资源库'
                    : (key === 'local' ? '本地数据库' : '论坛实时');
                var magnetBtnTitle = directMagnet
                    ? (isBt0 ? '磁力来自 2bt0 资源库（本地缓存）' : '磁力来自本地数据库缓存')
                    : '本地无缓存，需访问论坛获取';
                var mid = magnetItemId(key, r.tid);
                var did = mid + '-detail';
                var tidEsc = escapeHtml(String(r.tid));
                html += '<div class="list-group-item list-group-item-action magnet-search-item" data-format="' + fmt +
                    '" data-tid="' + tidEsc + '" data-title="' + title + '" data-magnet="' + escapeHtml(directMagnet) +
                    '" data-detail-id="' + did + '" id="' + mid + '" style="cursor:pointer;" ' +
                    'onclick="fetchMagnetFromItem(\'' + tidEsc + '\', this)">' +
                    '<div class="d-flex justify-content-between align-items-center">' +
                        '<div class="me-2">' +
                            '<div class="fw-bold small"><span class="badge bg-' + badgeColor + ' me-1">' + fmt + '</span>' + title + sizeBadge + '</div>' +
                            '<small class="text-muted"><span class="badge bg-' + meta.badge + ' me-1">来源：' + sourceLabel + '</span>' + escapeHtml(metaParts.join(' · ')) + '</small>' +
                        '</div>' +
                        '<span class="badge ' + (directMagnet ? 'bg-success' : 'bg-info') + ' fetch-magnet-badge" title="' + magnetBtnTitle + '">' + (directMagnet ? '本地' : '获取') + '</span>' +
                    '</div>' +
                    '<div class="mt-1" id="' + did + '"></div>' +
                '</div>';
            });
            html += '</div></div>';
            return html;
        }

        var _magnetSearchTimer = null;

        // 读取弹窗中勾选的搜索来源（多选）
        function getSelectedMagnetSources() {
            var sel = [];
            document.querySelectorAll('#magnetSourceSelector input[type=checkbox]').forEach(function(b) {
                if (b.checked) sel.push(b.value);
            });
            return sel;
        }

        async function doSearchForumMagnet(query, page) {
            var el = document.getElementById('magnetSearchResults');
            var t0 = Date.now();
            // 只查询勾选的来源
            var sources = getSelectedMagnetSources();
            if (sources.length === 0) {
                el.innerHTML = '<p class="text-danger text-center">请至少勾选一个搜索来源</p>';
                return;
            }
            el.innerHTML = '<p class="text-muted text-center"><i class="bi bi-arrow-repeat me-1"></i>正在查询勾选的搜索来源…</p>';
            if (_magnetSearchTimer) clearInterval(_magnetSearchTimer);
            _magnetSearchTimer = setInterval(function() {
                var s = ((Date.now() - t0) / 1000).toFixed(1);
                var tip = parseFloat(s) < 0.8
                    ? '正在查询勾选的搜索来源…'
                    : '多个来源并行查询中…';
                el.innerHTML = '<p class="text-muted text-center"><i class="bi bi-arrow-repeat me-1"></i>' +
                    tip + ' <span class="text-secondary">已用时 ' + s + 's</span></p>';
            }, 200);
            try {
                var resp = await apiFetch('/baidu/search_all', {
                    method: 'POST',
                    headers: {'Content-Type': 'application/x-www-form-urlencoded'},
                    body: 'keyword=' + encodeURIComponent(query) + '&sources=' + encodeURIComponent(sources.join(','))
                });
                var result = await resp.json();
                if (!result.success) {
                    el.innerHTML = '<p class="text-danger text-center">' + (result.message || '搜索失败') + '</p>';
                    return;
                }
                var totalAll = ((result.local && result.local.total_count) || 0) +
                               ((result.bt0 && result.bt0.total_count) || 0) +
                               ((result.remote && result.remote.total_count) || 0);
                if (totalAll === 0) {
                    if (sources.length === 1 && sources[0] === 'local') {
                        el.innerHTML = '<p class="text-muted text-center">本地数据库没有找到结果。' +
                            '如需扩大范围，请勾选上方其他来源（2bt0 / 论坛实时）后再搜索。</p>';
                    } else {
                        el.innerHTML = '<p class="text-muted text-center">未找到结果（已搜索勾选的来源）</p>';
                    }
                    return;
                }
                var cost = ((Date.now() - t0) / 1000).toFixed(2);
                var srcMeta = {
                    local: {label: '本地数据库', icon: 'bi-hdd-network', badge: 'success'},
                    bt0: {label: '2bt0 资源库', icon: 'bi-database', badge: 'info'},
                    remote: {label: '论坛实时', icon: 'bi-globe2', badge: 'warning'}
                };
                magnetTabTotals = {
                    local: (result.local && result.local.total_count) || 0,
                    bt0: (result.bt0 && result.bt0.total_count) || 0,
                    remote: (result.remote && result.remote.total_count) || 0
                };
                magnetTabResults = {
                    local: (result.local && result.local.results) || [],
                    bt0: (result.bt0 && result.bt0.results) || [],
                    remote: (result.remote && result.remote.results) || []
                };
                // 每行标记自己真实的来源，避免统一显示成"本地数据库"
                ['local', 'bt0', 'remote'].forEach(function(k) {
                    magnetTabResults[k].forEach(function(r) {
                        r.source = k;
                        r._format = detectFormat(r.title || '');
                    });
                });
                // 新一次搜索重置各 tab 的清晰度筛选
                magnetTabFilter = {local: '', bt0: '', remote: ''};
                // 只展示勾选来源的 tab
                var order = ['local', 'bt0', 'remote'].filter(function(k) { return sources.indexOf(k) >= 0; });
                magnetActiveTab = order[0] || 'local';
                for (var oi = 0; oi < order.length; oi++) {
                    if (magnetTabResults[order[oi]].length > 0) { magnetActiveTab = order[oi]; break; }
                }
                var summaryParts = order.map(function(k) { return srcMeta[k].label + ' ' + magnetTabTotals[k] + ' 条'; });
                var html = '<p class="text-muted small mb-2">耗时 ' + cost + 's · ' + summaryParts.join(' / ') +
                    ' <span class="text-secondary">（点 tab 切换来源，列表内滚动查看）</span></p>';
                html += '<div class="d-flex gap-1 mb-2 flex-wrap">';
                order.forEach(function(k) {
                    var active = (k === magnetActiveTab);
                    html += '<button type="button" class="btn btn-sm ' + (active ? 'btn-dark' : 'btn-outline-secondary') +
                        '" data-magnet-tab-btn="' + k + '" onclick="showMagnetTab(\'' + k + '\')">' +
                        '<i class="bi ' + srcMeta[k].icon + ' me-1"></i>' + srcMeta[k].label +
                        ' (' + magnetTabResults[k].length + ')</button>';
                });
                html += '</div>';
                order.forEach(function(k) {
                    html += renderMagnetTabPane(k, srcMeta[k]);
                });
                el.innerHTML = html;
                showMagnetTab(magnetActiveTab);
            } catch (e) {
                el.innerHTML = '<p class="text-danger text-center">搜索失败: ' + escapeHtml(e.message) + '</p>';
            } finally {
                if (_magnetSearchTimer) { clearInterval(_magnetSearchTimer); _magnetSearchTimer = null; }
            }
        }

        async function batchFetchMagnets(tabKey) {
            var list = magnetTabResults[tabKey] || [];
            if (list.length === 0) {
                showToast('当前 tab 没有搜索结果', 'danger');
                return;
            }
            var items = [];
            var statusEl = document.getElementById('magnet-batch-status-' + tabKey);
            list.forEach(function(r) {
                var el = document.getElementById(magnetItemId(tabKey, r.tid) + '-detail');
                if (r.magnet) {
                    // 本地库 / 资源库已缓存磁力，直接展示，无需远端请求
                    var srcLabel = r.source === 'bt0' ? '资源库磁力' : '本地缓存磁力';
                    if (el) el.innerHTML = '<small class="text-success text-break">' + srcLabel + '：' + escapeHtml(r.magnet) + '</small>';
                    return;
                }
                items.push({tid: r.tid, title: r.title || ''});
                if (el) el.innerHTML = '<small class="text-muted">排队中...</small>';
            });
            if (items.length === 0) {
                if (statusEl) statusEl.textContent = '本 tab 结果均已缓存磁力，点击条目即可直接保存';
                return;
            }
            if (statusEl) statusEl.textContent = '正在按 本地库 → 2bt0 资源库 → 论坛 获取 ' + items.length + ' 个...';
            try {
                var resp = await apiFetch('/baidu/batch_magnets', {
                    method: 'POST',
                    headers: {'Content-Type': 'application/x-www-form-urlencoded'},
                    body: 'items=' + encodeURIComponent(JSON.stringify(items))
                });
                var result = await resp.json();
                if (!result.success) {
                    showToast(result.message || '批量获取失败', 'danger');
                    if (statusEl) statusEl.textContent = '批量获取失败';
                    return;
                }
                var ok = 0;
                (result.magnets || []).forEach(function(m) {
                    ok++;
                    var el = document.getElementById(magnetItemId(tabKey, m.tid) + '-detail');
                    // 回写缓存，避免再次点击条目时重复请求
                    var itemEl = document.getElementById(magnetItemId(tabKey, m.tid));
                    if (itemEl) {
                        itemEl.setAttribute('data-magnet', m.magnet);
                        var badge = itemEl.querySelector('.fetch-magnet-badge');
                        if (badge) {
                            badge.className = 'badge bg-success fetch-magnet-badge';
                            badge.textContent = m.source === 'bt0' ? '资源库' : '本地';
                        }
                    }
                    if (!el) return;
                    var magnet = m.magnet;
                    var srcLabel = m.source === 'bt0' ? '2bt0 资源库磁力'
                        : (m.source === 'local' ? '本地缓存磁力' : '论坛磁力');
                    el.innerHTML = '<small class="text-success text-break d-block">' + srcLabel + '：' + escapeHtml(magnet) + '</small>' + '<div class="input-group input-group-sm">' +
                        '<input type="text" class="form-control" value="' + escapeHtml(magnet) + '" readonly onclick="event.stopPropagation();this.select()">' +
                        '<button class="btn btn-outline-secondary" data-magnet="' + escapeHtml(magnet) + '" onclick="event.stopPropagation();copyText(this.dataset.magnet)">复制</button>' +
                        '<button class="btn btn-success" data-magnet="' + escapeHtml(magnet) + '" onclick="event.stopPropagation();applyMagnetToMovie(this.dataset.magnet)">应用</button>' +
                    '</div>';
                });
                (result.failed || []).forEach(function(f) {
                    var el = document.getElementById(magnetItemId(tabKey, f.tid) + '-detail');
                    if (el) el.innerHTML = '<small class="text-danger">失败: ' + escapeHtml(f.error) + '</small>';
                });
                var fail = (result.failed || []).length;
                if (statusEl) statusEl.textContent = '完成: 成功' + ok + ' / 失败' + fail + ' / 耗时' + (result.cost || 0) + 's';
                showToast('批量获取完成，成功' + ok + '个', ok > 0 ? 'success' : 'warning');
            } catch (e) {
                showToast('批量获取失败: ' + e.message, 'danger');
                if (statusEl) statusEl.textContent = '批量获取失败';
            }
        }

        async function applyMagnetToMovie(magnet) {
            // 优先：index 页有 magnet-input 直接写并调用内联保存
            var magnetInput = document.querySelector('.magnet-input[data-id="' + magnetSearchMovieId + '"]');
            if (magnetInput && typeof saveMagnetInlineDirect === 'function') {
                magnetInput.value = magnet;
                await saveMagnetInlineDirect(magnetInput, magnet);
            } else {
                // search 页：走全局 /update API 保存，成功后刷页
                var row = document.querySelector('.movie-row[data-id="' + magnetSearchMovieId + '"]');
                var name = row ? row.querySelector('.fw-medium').textContent.trim() : '';
                try {
                    var resp = await apiFetch('/update/' + magnetSearchMovieId, {
                        method: 'POST',
                        headers: {'Content-Type': 'application/x-www-form-urlencoded'},
                        body: 'page=' + (magnetSearchMoviePage || '') + '&name=' + encodeURIComponent(name) + '&magnet=' + encodeURIComponent(magnet)
                    });
                    var result = await resp.json();
                    if (!result.success) {
                        showToast(result.message || '保存失败', 'danger');
                        return;
                    }
                } catch (e) {
                    showToast('保存失败: ' + e.message, 'danger');
                    return;
                }
            }
            bootstrap.Modal.getInstance(document.getElementById('magnetSearchModal')).hide();
            showToast('磁力链接已保存', 'success');
            // search 页保存成功后刷页显示最新磁链；index 页不刷（保留原位 inline 显示）
            if (!document.querySelector('.magnet-input[data-id="' + magnetSearchMovieId + '"]')) {
                setTimeout(function() { window.location.reload(); }, 600);
            }
        }

        async function fetchMagnetFromItem(tid, el) {
            // 已缓存磁力（本地库 / 2bt0 资源库）直接用，不再发起请求
            var magnet = el.getAttribute('data-magnet');
            var title = el.getAttribute('data-title') || '';
            if (!magnet) {
                return fetchMagnetAndApply(tid, el, title);
            }
            var badge = el.querySelector('.fetch-magnet-badge');
            if (badge) {
                badge.className = 'badge bg-warning fetch-magnet-badge';
                badge.textContent = '保存中...';
            }
            el.style.pointerEvents = 'none';
            try {
                await applyMagnetToMovie(magnet);
            } finally {
                el.style.pointerEvents = '';
                if (badge) {
                    badge.className = 'badge bg-success fetch-magnet-badge';
                    badge.textContent = '本地';
                }
            }
        }

        async function fetchMagnetAndApply(tid, btn, title) {
            var badge = btn.querySelector('.fetch-magnet-badge');
            if (badge) {
                badge.className = 'badge bg-warning fetch-magnet-badge';
                badge.textContent = '获取中...';
            }
            var detailEl = document.getElementById(btn.dataset.detailId || ('magnet-detail-' + tid));
            if (detailEl) {
                detailEl.innerHTML = '<small class="text-muted"><i class="bi bi-arrow-repeat me-1"></i>按 本地库 → 资源库 → 论坛 获取中...</small>';
            }
            try {
                var resp = await apiFetch('/baidu/magnet', {
                    method: 'POST',
                    headers: {'Content-Type': 'application/x-www-form-urlencoded'},
                    body: 'tid=' + tid + '&title=' + encodeURIComponent(title || '')
                });
                var result = await resp.json();
                if (!result.success) {
                    if (badge) {
                        badge.className = 'badge bg-danger fetch-magnet-badge';
                        badge.textContent = '失败';
                    }
                    showToast(result.message || '获取失败', 'danger');
                    btn.disabled = false;
                    return;
                }
                var magnet = result.magnet;
                // 先填对应电影的磁力链接输入框/走全局保存API
                var magnetInput = document.querySelector('.magnet-input[data-id="' + magnetSearchMovieId + '"]');
                if (magnetInput && typeof saveMagnetInlineDirect === 'function') {
                    magnetInput.value = magnet;
                    await saveMagnetInlineDirect(magnetInput, magnet);
                } else {
                    var row = document.querySelector('.movie-row[data-id="' + magnetSearchMovieId + '"]');
                    var name = row ? row.querySelector('.fw-medium').textContent.trim() : '';
                    var saveResp = await apiFetch('/update/' + magnetSearchMovieId, {
                        method: 'POST',
                        headers: {'Content-Type': 'application/x-www-form-urlencoded'},
                        body: 'page=' + (magnetSearchMoviePage || '') + '&name=' + encodeURIComponent(name) + '&magnet=' + encodeURIComponent(magnet)
                    });
                    var saveResult = await saveResp.json();
                    if (!saveResult.success) {
                        showToast(saveResult.message || '保存失败', 'danger');
                        btn.disabled = false;
                        return;
                    }
                }
                bootstrap.Modal.getInstance(document.getElementById('magnetSearchModal')).hide();
                showToast('磁力链接已保存', 'success');
                if (!document.querySelector('.magnet-input[data-id="' + magnetSearchMovieId + '"]')) {
                    setTimeout(function() { window.location.reload(); }, 600);
                }
            } catch (e) {
                if (badge) {
                    badge.className = 'badge bg-danger fetch-magnet-badge';
                    badge.textContent = '失败';
                }
                showToast('获取失败: ' + e.message, 'danger');
                btn.disabled = false;
            }
        }

        // ==================== 电影详情侧滑面板（全局共用） ====================
        var _detailOffcanvas = null;

        // 通用：单条转存115（index/search 均可用；子页若有更复杂版可覆盖）
        async function transferTo115(movieId, page) {
            showLoading();
            try {
                const response = await apiFetch('/cloud115/transfer/' + movieId + '/' + page, { method: 'POST' });
                const result = await response.json();
                showToast(result.message, result.success ? 'success' : 'danger');
            } catch (e) {
                showToast('转存请求失败', 'danger');
            }
            hideLoading();
        }

        var _currentDetailCtx = null;  // {id, page, url, name}

        // ==================== 详情预取（鼠标悬停即开始加载，点开秒显示） ====================
        var _detailPrefetch = {};      // key -> {promise, data}
        var _DETAIL_PREFETCH_MAX = 30;

        function _detailKey(movieId, page, doubanUrl) {
            return movieId + '|' + (page === undefined || page === null ? '' : page) + '|' + (doubanUrl || '');
        }

        function prefetchMovieDetail(movieId, page, doubanUrl) {
            var key = _detailKey(movieId, page, doubanUrl);
            if (_detailPrefetch[key]) return _detailPrefetch[key];
            var qs = 'page=' + encodeURIComponent(page);
            if (doubanUrl) qs += '&url=' + encodeURIComponent(doubanUrl);
            var item = { promise: null, data: null };
            _detailPrefetch[key] = item;
            var keys = Object.keys(_detailPrefetch);
            if (keys.length > _DETAIL_PREFETCH_MAX) {
                for (var i = 0; i < keys.length - _DETAIL_PREFETCH_MAX; i++) {
                    if (keys[i] !== key) delete _detailPrefetch[keys[i]];
                }
            }
            item.promise = apiFetch('/movies/detail/' + movieId + '?' + qs)
                .then(function (resp) { return resp.json(); })
                .then(function (result) {
                    if (result && result.success) {
                        item.data = result;
                        // 顺手把海报图下载到浏览器缓存，点开时不再白屏等图
                        if (result.tmdb && result.tmdb.url) {
                            var img = new Image();
                            img.src = result.tmdb.url;
                        }
                    }
                    return result;
                })
                .catch(function () {
                    delete _detailPrefetch[key];
                    return null;
                });
            return item;
        }

        async function showMovieDetail(movieId, page, doubanUrl) {
            var content = document.getElementById('detailContent');
            if (!content) return;

            // 先把当前电影上下文存下（TMDB手动识别模态要用）
            _currentDetailCtx = { id: movieId, page: page, url: doubanUrl || '', name: '' };

            var prefetched = _detailPrefetch[_detailKey(movieId, page, doubanUrl)] || null;
            var preData = prefetched && prefetched.data ? prefetched.data : null;

            // 已经预取到数据时不显示加载中，直接渲染
            if (!preData) {
                content.className = 'd-flex justify-content-center align-items-center';
                content.style.minHeight = '200px';
                content.innerHTML = '<div class="spinner-border spinner-border-sm text-primary me-2"></div>加载中...';
            }

            if (!_detailOffcanvas) {
                _detailOffcanvas = new bootstrap.Offcanvas(document.getElementById('movieDetailOffcanvas'));
            }
            _detailOffcanvas.show();

            try {
                var result = preData;
                if (!result) {
                    if (prefetched) {
                        result = await prefetched.promise;
                    } else {
                        var qs = 'page=' + encodeURIComponent(page);
                        if (doubanUrl) qs += '&url=' + encodeURIComponent(doubanUrl);
                        var resp = await apiFetch('/movies/detail/' + movieId + '?' + qs);
                        result = await resp.json();
                    }
                }
                if (!result || !result.success) {
                    content.className = '';
                    content.style.minHeight = '';
                    content.innerHTML = '<div class="alert alert-danger m-3">' + escapeHtml((result && result.message) || '加载失败') + '</div>';
                    return;
                }
                if (result.movie && result.movie.name) {
                    _currentDetailCtx.name = result.movie.name;
                }
                renderMovieDetail(result);
            } catch (e) {
                content.className = '';
                content.style.minHeight = '';
                content.innerHTML = '<div class="alert alert-danger m-3">加载失败: ' + escapeHtml(e.message) + '</div>';
            }
        }

        function renderMovieDetail(data) {
            var content = document.getElementById('detailContent');
            content.className = '';
            content.style.minHeight = '';
            var m = data.movie || {};
            var tmdb = data.tmdb || null;
            var ids = data.ids || { imdb_id: '', tmdb_id: '' };
            var history = data.history || [];

            var html = '';
            var posterUrl = (tmdb && tmdb.url) ? tmdb.url : '';

            html += '<div class="detail-hero">';
            if (posterUrl) {
                html += '<div class="hero-poster-bg" style="background-image:url(\'' + escapeHtml(posterUrl) + '\')"></div>';
            }
            html += '<div class="hero-content">';
            if (posterUrl) {
                html += '<img class="hero-poster" src="' + escapeHtml(posterUrl) + '" alt="' + escapeHtml(m.name) + '" onerror="posterFail(this)">';
            } else {
                html += '<div class="hero-poster-fallback">' + escapeHtml(m.name) + '</div>';
            }
            html += '<div class="flex-grow-1" style="min-width:0">';
            html += '<div class="hero-title">' + escapeHtml(m.name) + '</div>';
            if (tmdb && tmdb.rating && tmdb.rating !== '0' && tmdb.rating !== '0.0') {
                html += '<div class="hero-rating mb-2"><i class="bi bi-star-fill"></i>' + escapeHtml(tmdb.rating) + '</div>';
            }
            html += '<div class="hero-meta">';
            if (tmdb && tmdb.year) html += '<span class="meta-chip">' + escapeHtml(tmdb.year) + '</span>';
            html += '<span class="meta-chip">第' + escapeHtml(m.page) + '页 #' + escapeHtml(m.id) + '</span>';
            html += '</div>';

            // ID 显示区：IMDb / TMDB 已填显示编号；TMDB 缺失时始终提供"手动识别TMDB"按钮
            // （即使已有 IMDb 也可手动补/改 TMDB，不再要求两个编号都为空）
            html += '<div style="margin-top:8px;display:flex;flex-wrap:wrap;gap:6px;align-items:center">';
            if (ids.imdb_id) {
                html += '<span class="meta-chip" style="background:#e0f2fe;color:#075985" title="IMDb编号（豆瓣自动回填）">IMDb ' + escapeHtml(ids.imdb_id) + '</span>';
            }
            if (ids.tmdb_id) {
                var tmdbTypeLabel = '';
                if (ids.tmdb_media_type === 'tv') tmdbTypeLabel = '（剧集）';
                else if (ids.tmdb_media_type === 'movie') tmdbTypeLabel = '（电影）';
                html += '<span class="meta-chip" style="background:#ede9fe;color:#5b21b6" title="TMDB编号（手动识别）">TMDB ' + escapeHtml(ids.tmdb_id) + tmdbTypeLabel + '</span>';
                html += '<button class="btn btn-sm btn-outline-warning" style="padding:2px 8px;font-size:11px" onclick="openTmdbPicker(true)">重识别</button>';
            } else {
                html += '<button class="btn btn-sm btn-info text-white" style="padding:4px 10px;font-size:12px" onclick="openTmdbPicker(false)">' +
                        '<i class="bi bi-search me-1"></i>手动识别 TMDB</button>';
                if (!ids.imdb_id) {
                    html += '<span class="badge bg-warning-subtle text-warning-emphasis" style="font-weight:500">无IMDb，手动识别后可匹配 Jellyfin</span>';
                }
            }
            html += '</div>';

            if (m.douban_url) {
                html += '<a href="' + escapeHtml(m.douban_url) + '" target="_blank" rel="noopener" class="hero-douban-link"><i class="bi bi-box-arrow-up-right"></i>豆瓣页面</a>';
            }
            html += '</div>';
            html += '</div>';
            html += '</div>';

            html += '<div class="detail-actions">';
            var urlArg = m.douban_url ? ", '" + escapeHtml(m.douban_url).replace(/'/g, "\\'") + "'" : '';
            var nameArg = "'" + escapeHtml(m.name).replace(/'/g, "\\'") + "'";
            if (!m.is_empty) {
                html += '<button class="btn btn-sm btn-success" onclick="transferTo115(' + m.id + ', ' + m.page + ')"><i class="bi bi-cloud-upload me-1"></i>转存115</button>';
                html += '<button class="btn btn-sm btn-outline-success" onclick="copyDetailMagnet(' + m.id + ', ' + m.page + ')"><i class="bi bi-clipboard me-1"></i>复制磁链</button>';
            }
            html += '<button class="btn btn-sm btn-outline-primary" onclick="searchMagnetForDetail(' + m.id + ', ' + m.page + ', ' + nameArg + ')"><i class="bi bi-magnet me-1"></i>搜索磁链</button>';
            html += '<button class="btn btn-sm btn-outline-secondary" onclick="showEditModal(' + m.id + ', ' + m.page + ', ' + nameArg + ', \'' + escapeHtml(m.magnet).replace(/'/g, "\\'") + '\'' + urlArg + ')"><i class="bi bi-pencil me-1"></i>编辑</button>';
            html += '<button class="btn btn-sm btn-outline-danger" onclick="deleteMovie(' + m.id + ', ' + m.page + urlArg + ')"><i class="bi bi-trash me-1"></i>删除</button>';
            html += '</div>';

            html += '<div class="detail-section">';
            html += '<div class="detail-section-title"><i class="bi bi-link-45deg"></i>磁力链接</div>';
            html += '<div class="detail-magnet-status">';
            if (m.is_empty) {
                html += '<span class="badge bg-warning text-dark">未填</span>';
                html += '<span class="magnet-text">点击"搜索磁链"自动获取，或在列表中直接粘贴</span>';
            } else {
                html += '<span class="badge bg-success">已填</span>';
                html += '<span class="magnet-text">' + escapeHtml(m.magnet_display || m.magnet) + '</span>';
            }
            html += '</div>';
            html += '</div>';

            if (tmdb && tmdb.overview) {
                html += '<div class="detail-section">';
                html += '<div class="detail-section-title"><i class="bi bi-card-text"></i>剧情简介</div>';
                html += '<div class="detail-overview" id="detailOverview">' + escapeHtml(tmdb.overview) + '</div>';
                if (tmdb.overview.length > 100) {
                    html += '<button class="detail-overview-toggle" onclick="toggleDetailOverview(this)">展开全部 <i class="bi bi-chevron-down"></i></button>';
                }
                html += '</div>';
            }

            html += '<div class="detail-section">';
            html += '<div class="detail-section-title"><i class="bi bi-clock-history"></i>转存历史 <span class="badge bg-secondary-subtle text-secondary ms-1">' + history.length + '</span></div>';
            if (history.length === 0) {
                html += '<div class="text-muted small">暂无转存记录</div>';
            } else {
                html += '<div class="detail-timeline">';
                history.forEach(function(r) {
                    var time = r.time ? r.time.substring(0, 19).replace('T', ' ') : '';
                    var cls = r.success ? 'success' : 'fail';
                    html += '<div class="detail-timeline-item ' + cls + '">';
                    html += '<div class="tl-time">' + escapeHtml(time) + ' · ' + (r.success ? '成功' : '失败') + (r.source ? ' · ' + escapeHtml(r.source) : '') + '</div>';
                    if (r.message) {
                        html += '<div class="tl-msg text-muted">' + escapeHtml(r.message) + '</div>';
                    }
                    html += '</div>';
                });
                html += '</div>';
            }
            html += '</div>';

            content.innerHTML = html;
        }

        // ===== TMDB 手动识别 =====
        var _tmdbPickerModalInst = null;
        function openTmdbPicker(isRewrite) {
            if (!_currentDetailCtx) {
                showToast('请先打开电影详情卡', 'warning');
                return;
            }
            if (!_tmdbPickerModalInst) {
                _tmdbPickerModalInst = new bootstrap.Modal(document.getElementById('tmdbPickerModal'));
            }
            var nameInput = document.getElementById('tmdbSearchName');
            var yearInput = document.getElementById('tmdbSearchYear');
            var clearBtn = document.getElementById('tmdbClearBtn');
            if (nameInput) {
                nameInput.value = _currentDetailCtx.name || '';
            }
            if (yearInput) {
                yearInput.value = '';
            }
            // 清除按钮仅在"重识别"模式（即已有TMDB或IMDb没但想主动清）可用
            if (clearBtn) clearBtn.disabled = !isRewrite;
            document.getElementById('tmdbSearchStatus').textContent = '点击「搜索」或按回车搜索 TMDB 候选';
            document.getElementById('tmdbCandidateGrid').innerHTML = '';
            _tmdbPickerModalInst.show();
            // 回车触发搜索（只绑一次）
            if (!nameInput.dataset.tmdbBound) {
                nameInput.addEventListener('keydown', function(e) {
                    if (e.key === 'Enter') { e.preventDefault(); runTmdbSearch(); }
                });
                nameInput.dataset.tmdbBound = '1';
                yearInput.addEventListener('keydown', function(e) {
                    if (e.key === 'Enter') { e.preventDefault(); runTmdbSearch(); }
                });
            }
            setTimeout(function() { if (nameInput) nameInput.focus(); }, 200);
        }

        async function runTmdbSearch() {
            var q = (document.getElementById('tmdbSearchName').value || '').trim();
            var y = (document.getElementById('tmdbSearchYear').value || '').trim();
            var status = document.getElementById('tmdbSearchStatus');
            var grid = document.getElementById('tmdbCandidateGrid');
            if (!q) {
                showToast('请输入电影名', 'warning');
                return;
            }
            var btn = document.getElementById('tmdbSearchBtn');
            var original = btn.innerHTML;
            btn.disabled = true;
            btn.innerHTML = '<span class="spinner-border spinner-border-sm me-1"></span>搜索中...';
            status.textContent = '正在 TMDB 搜索「' + q + '」...';
            grid.innerHTML = '';
            try {
                var resp = await apiFetch('/tmdb/search?q=' + encodeURIComponent(q) +
                    (y ? '&year=' + encodeURIComponent(y) : '') + '&limit=12');
                var result = await resp.json();
                if (!result.success) {
                    status.textContent = '搜索失败：' + (result.message || '未知错误');
                    status.className = 'text-danger small mb-2';
                    showToast('TMDB搜索失败：' + (result.message || ''), 'danger');
                    return;
                }
                var candidates = result.candidates || [];
                status.className = 'text-muted small mb-2';
                if (!candidates.length) {
                    status.textContent = '没有搜索到结果，请换关键词或手动去 TMDB 查。';
                    return;
                }
                status.textContent = '共找到 ' + candidates.length + ' 条候选，点击卡片下方的「选择此项」写入 TMDB ID。';
                var html = '';
                candidates.forEach(function(c) {
                    var vote = c.vote_average && c.vote_average !== 0 ?
                        ('<span class="badge bg-warning text-dark ms-1"><i class="bi bi-star-fill"></i>' + escapeHtml(String(c.vote_average)) + '</span>') : '';
                    var year = c.year ? escapeHtml(String(c.year)) : '—';
                    var media = c.media_type === 'tv' ?
                        '<span class="badge bg-secondary-subtle text-secondary-emphasis">剧集</span>' :
                        '<span class="badge bg-primary-subtle text-primary-emphasis">电影</span>';
                    var poster = c.poster_url ?
                        '<img src="' + escapeHtml(c.poster_url) + '" alt="' + escapeHtml(c.title) + '" style="width:100%;height:270px;object-fit:cover;border-radius:6px">' :
                        '<div style="width:100%;height:270px;background:linear-gradient(135deg,#e5e7eb,#9ca3af);border-radius:6px;display:flex;align-items:center;justify-content:center;color:white;font-weight:600;padding:8px;text-align:center">' + escapeHtml(c.title) + '</div>';
                    var ov = c.overview || '（无简介）';
                    if (ov.length > 120) ov = ov.substring(0, 120) + '…';
                    html += '<div class="card tmdb-cand-card" style="cursor:default">';
                    html += '<div style="padding:6px">' + poster + '</div>';
                    html += '<div class="card-body" style="padding:10px">';
                    html += '<div style="display:flex;justify-content:space-between;align-items:center;gap:6px">';
                    html += '<div style="font-weight:600;font-size:14px;line-height:1.2">' + escapeHtml(c.title || '（无标题）') + '</div>';
                    html += vote;
                    html += '</div>';
                    if (c.original_title && c.original_title !== c.title) {
                        html += '<div style="font-size:12px;color:#6b7280;margin-top:2px">' + escapeHtml(c.original_title) + '</div>';
                    }
                    html += '<div style="display:flex;gap:6px;margin-top:6px;align-items:center">';
                    html += media;
                    html += '<span style="font-size:12px;color:#6b7280">' + year + '</span>';
                    html += '<span style="font-size:11px;color:#9ca3af;margin-left:auto">TMDB ' + escapeHtml(String(c.tmdb_id)) + '</span>';
                    html += '</div>';
                    html += '<div style="font-size:12px;color:#4b5563;margin-top:8px;line-height:1.4;height:66px;overflow:hidden;text-overflow:ellipsis">' + escapeHtml(ov) + '</div>';
                    html += '<button class="btn btn-sm btn-primary w-100 mt-2" onclick="applyTmdbCandidate(' + c.tmdb_id + ', \'' + String(c.media_type || '').replace(/'/g, '&#39;') + '\')">' +
                            '<i class="bi bi-check-circle me-1"></i>选择此项</button>';
                    html += '</div></div>';
                });
                grid.innerHTML = html;
            } catch (e) {
                status.className = 'text-danger small mb-2';
                status.textContent = '请求错误：' + escapeHtml(e.message);
            } finally {
                btn.disabled = false;
                btn.innerHTML = original;
            }
        }

        async function applyTmdbCandidate(tmdbId, mediaType) {
            if (!_currentDetailCtx) return;
            var btn = event && event.currentTarget ? event.currentTarget : null;
            var original = btn ? btn.innerHTML : '';
            if (btn) { btn.disabled = true; btn.innerHTML = '<span class="spinner-border spinner-border-sm me-1"></span>写入中...'; }
            try {
                var body = {
                    page: _currentDetailCtx.page,
                    douban_url: _currentDetailCtx.url,
                    tmdb_id: String(tmdbId),
                };
                // 只有合法类型才上传，避免无类型旧接口回退时被覆盖
                if (mediaType === 'movie' || mediaType === 'tv') {
                    body.tmdb_type = mediaType;
                }
                var resp = await apiFetch('/movie/' + _currentDetailCtx.id + '/tmdb_id', {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify(body),
                });
                var result = await resp.json();
                if (!result.success) throw new Error(result.message || '写入失败');
                showToast(result.message || '已写入 TMDB ID', 'success');
                if (_tmdbPickerModalInst) _tmdbPickerModalInst.hide();
                // 重刷当前详情卡（海报/年份/评分会立刻变成手动选择的那张）
                await showMovieDetail(_currentDetailCtx.id, _currentDetailCtx.page, _currentDetailCtx.url);
            } catch (e) {
                showToast('写入TMDB失败：' + e.message, 'danger');
            } finally {
                if (btn) { btn.disabled = false; btn.innerHTML = original; }
            }
        }

        async function clearCurrentTmdbId() {
            if (!_currentDetailCtx) return;
            var ok = confirm('确定清除这部电影的手动 TMDB ID？');
            if (!ok) return;
            try {
                var resp = await apiFetch('/movie/' + _currentDetailCtx.id + '/tmdb_id', {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({
                        page: _currentDetailCtx.page,
                        douban_url: _currentDetailCtx.url,
                        tmdb_id: '',
                    }),
                });
                var result = await resp.json();
                if (!result.success) throw new Error(result.message || '清除失败');
                showToast(result.message || '已清除手动 TMDB ID', 'success');
                if (_tmdbPickerModalInst) _tmdbPickerModalInst.hide();
                await showMovieDetail(_currentDetailCtx.id, _currentDetailCtx.page, _currentDetailCtx.url);
            } catch (e) {
                showToast('清除失败：' + e.message, 'danger');
            }
        }

        function toggleDetailOverview(btn) {
            var el = document.getElementById('detailOverview');
            var expanded = el.classList.toggle('expanded');
            btn.innerHTML = expanded ? '收起 <i class="bi bi-chevron-up"></i>' : '展开全部 <i class="bi bi-chevron-down"></i>';
        }

        function posterFail(img) {
            var fb = document.createElement('div');
            fb.className = 'hero-poster-fallback';
            fb.textContent = img.alt || '无海报';
            img.replaceWith(fb);
        }

        async function copyDetailMagnet(id, page) {
            try {
                var resp = await apiFetch('/copy_magnet/' + id + '/' + page);
                var result = await resp.json();
                if (result.success) {
                    showToast('已复制磁链到剪贴板', 'success');
                } else {
                    showToast(result.message || '复制失败', 'danger');
                }
            } catch (e) {
                showToast('复制失败: ' + e.message, 'danger');
            }
        }

        function searchMagnetForDetail(id, page, name) {
            if (_detailOffcanvas) _detailOffcanvas.hide();
            var btn = document.querySelector('.search-magnet-btn[data-id="' + id + '"]');
            if (btn) btn.click();
        }


        // ==================== PT 站点独立搜索（搜索页 / 订阅页共用） ====================
        var ptSiteResults = [];
        var ptActiveSite = 0;

        function _ptDetectFormat(title) {
            var t = String(title || '').toUpperCase();
            if (/DOLBY[\s.]?VISION|DV[\s.]|DoVi/i.test(t)) return '杜比视界';
            if (/\b(4K|2160P)\b/.test(t) && /\b(BLU[\s-]?RAY|REMUX)\b.*\b(原盘|DISC|ISO)\b|\b(原盘|DISC|ISO)\b.*\b(BLU[\s-]?RAY|REMUX)\b/i.test(t)) return '4K蓝光原盘';
            if (/\b3D\b/i.test(t)) return '3D';
            if (/\b(原盘|DISC|ISO)\b/i.test(t) && /\b(BLU[\s-]?RAY|BDREMUX)\b/i.test(t)) return '蓝光原盘';
            if (/\b(4K|2160P)\b/.test(t) && /\b(BLU[\s-]?RAY|BDREMUX|REMUX)\b/i.test(t)) return '4K蓝光';
            if (/\b1080P?\b/.test(t) && /\bREMUX\b/i.test(t)) return '1080P-Remux';
            if (/\b1080P?\b/.test(t) && /\b(BLU[\s-]?RAY|BDRIP|BDREMUX)\b/i.test(t)) return '1080P蓝光';
            if (/\b(4K|2160P)\b/.test(t) && /\b(WEB[\s-]?(DL|RIP)|WEBDL)\b/i.test(t)) return 'WEB-4K';
            if (/\b1080P?\b/.test(t) && /\b(WEB[\s-]?(DL|RIP)|WEBDL)\b/i.test(t)) return 'WEB-1080P';
            if (/\b(4K|2160P)\b/.test(t)) return '4K蓝光';
            if (/\b1080P?\b/.test(t)) return '1080P蓝光';
            return '其他';
        }

        function _ptFormatBadgeColor(fmt) {
            var colors = {
                '4K蓝光': 'danger', '4K蓝光原盘': 'danger', '杜比视界': 'warning text-dark',
                '1080P蓝光': 'primary', '1080P-Remux': 'info text-dark',
                'WEB-4K': 'success', 'WEB-1080P': 'success', '蓝光原盘': 'secondary',
                '3D': 'dark', '其他': 'light text-dark'
            };
            return colors[fmt] || 'light text-dark';
        }

        function showPtSiteTab(idx) {
            ptActiveSite = idx;
            document.querySelectorAll('[data-pt-site-btn]').forEach(function(btn) {
                var active = Number(btn.dataset.ptSiteBtn) === idx;
                btn.classList.toggle('active', active);
                btn.classList.toggle('btn-dark', active);
                btn.classList.toggle('btn-outline-secondary', !active);
            });
            document.querySelectorAll('[data-pt-site-pane]').forEach(function(pane) {
                pane.style.display = Number(pane.dataset.ptSitePane) === idx ? '' : 'none';
            });
        }

        async function searchPtSites() {
            var el = document.getElementById('ptSearchResult');
            var keywordEl = document.getElementById('ptSearchKeyword');
            var btn = document.getElementById('btnPtSearch');
            if (!el || !keywordEl || !btn) return;
            var keyword = keywordEl.value.trim();
            if (!keyword) { showToast('请输入搜索关键词', 'danger'); return; }
            btn.disabled = true;
            var t0 = Date.now();
            el.innerHTML = '<p class="text-muted text-center"><i class="bi bi-arrow-repeat me-1"></i>正在通过 MoviePilot 搜索 PT 站点… <span class="text-secondary">已用时 0.0s</span></p>';
            var timer = setInterval(function() {
                var s = ((Date.now() - t0) / 1000).toFixed(1);
                el.innerHTML = '<p class="text-muted text-center"><i class="bi bi-arrow-repeat me-1"></i>正在通过 MoviePilot 搜索 PT 站点… <span class="text-secondary">已用时 ' + s + 's</span></p>';
            }, 300);
            try {
                var resp = await apiFetch('/baidu/pt_search', {
                    method: 'POST',
                    headers: {'Content-Type': 'application/x-www-form-urlencoded'},
                    body: 'keyword=' + encodeURIComponent(keyword)
                });
                var result = await resp.json();
                if (!result.success) {
                    el.innerHTML = '<div class="alert alert-danger mb-0">' + escapeHtml(result.message || 'PT 搜索失败') + '</div>';
                    return;
                }
                ptSiteResults = result.sites || [];
                var cost = ((Date.now() - t0) / 1000).toFixed(2);
                if (!ptSiteResults.length) {
                    el.innerHTML = '<div class="alert alert-info mb-0">PT 站点未找到结果</div>';
                    return;
                }
                var html = '<p class="text-muted small mb-2">耗时 ' + cost + 's · 共 ' + ptSiteResults.length + ' 个站点 / ' + (result.total || 0) + ' 条结果';
                if (!result.qb_configured) {
                    html += ' <span class="badge bg-warning text-dark ms-1">未配置 qBittorrent，暂时只能查看结果</span>';
                }
                html += ' <span class="text-secondary">（按站点分类，点击站点 tab 切换）</span></p>';
                html += '<div class="d-flex gap-1 mb-2 flex-wrap">';
                ptSiteResults.forEach(function(site, idx) {
                    var active = idx === 0;
                    html += '<button type="button" class="btn btn-sm ' + (active ? 'btn-dark' : 'btn-outline-secondary') +
                        '" data-pt-site-btn="' + idx + '" onclick="showPtSiteTab(' + idx + ')">' +
                        '<i class="bi bi-hdd-stack me-1"></i>' + escapeHtml(site.site_name || '未知站点') +
                        ' (' + (site.count || 0) + ')</button>';
                });
                html += '</div>';
                ptSiteResults.forEach(function(site, idx) {
                    html += '<div data-pt-site-pane="' + idx + '" style="display:' + (idx === 0 ? '' : 'none') + ';">';
                    html += '<div class="list-group" style="max-height:520px;overflow-y:auto;">';
                    (site.results || []).forEach(function(r) {
                        var title = escapeHtml(r.title || '');
                        var fmt = _ptDetectFormat(r.title || '');
                        var badgeColor = _ptFormatBadgeColor(fmt);
                        var sizeBadge = r.size ? '<span class="badge bg-secondary ms-1">' + escapeHtml(r.size) + '</span>' : '';
                        var freeBadge = r.free ? '<span class="badge bg-success ms-1">免费</span>' : '';
                        var meta = [];
                        if (r.seeders !== undefined && r.seeders !== null) meta.push('做种 ' + escapeHtml(String(r.seeders)));
                        if (r.category) meta.push(escapeHtml(r.category));
                        if (r.page_url && /^https?:\/\//i.test(r.page_url)) {
                            meta.push('<a href="' + escapeHtml(r.page_url) + '" target="_blank" rel="noopener noreferrer">详情页 <i class="bi bi-box-arrow-up-right"></i></a>');
                        }
                        var desc = r.description ? '<div class="text-muted small mt-1">' + escapeHtml(r.description) + '</div>' : '';
                        html += '<div class="list-group-item">' +
                            '<div class="d-flex justify-content-between align-items-start gap-2">' +
                            '<div class="me-2 flex-grow-1">' +
                            '<h6 class="mb-1"><span class="badge bg-' + badgeColor + ' me-1">' + fmt + '</span>' + title + sizeBadge + freeBadge + '</h6>' +
                            '<small class="text-muted">' + meta.join(' · ') + '</small>' + desc +
                            '</div>' +
                            '<div class="d-flex gap-1 flex-shrink-0">' +
                            '<button class="btn btn-sm btn-outline-success" data-cid="' + escapeHtml(r.cid || '') + '" onclick="downloadPtCandidate(this)" title="提交到 qBittorrent 下载"><i class="bi bi-download me-1"></i>下载到 qB</button>' +
                            '</div></div></div>';
                    });
                    html += '</div></div>';
                });
                el.innerHTML = html;
                showPtSiteTab(0);
            } catch (e) {
                el.innerHTML = '<div class="alert alert-danger mb-0">PT 搜索失败: ' + escapeHtml(e.message) + '</div>';
            } finally {
                clearInterval(timer);
                btn.disabled = false;
            }
        }

        async function downloadPtCandidate(btn) {
            var cid = btn.dataset.cid || '';
            if (!cid) return;
            btn.disabled = true;
            var original = btn.innerHTML;
            btn.innerHTML = '<i class="bi bi-arrow-repeat me-1"></i>提交中';
            try {
                var resp = await apiFetch('/baidu/pt_download', {
                    method: 'POST',
                    headers: {'Content-Type': 'application/x-www-form-urlencoded'},
                    body: 'cid=' + encodeURIComponent(cid)
                });
                var result = await resp.json();
                showToast(result.message || (result.success ? '已提交到 qBittorrent' : '提交失败'), result.success ? 'success' : 'danger');
                if (result.success) {
                    btn.innerHTML = '<i class="bi bi-check-circle me-1"></i>已提交';
                    btn.classList.remove('btn-outline-success');
                    btn.classList.add('btn-success');
                    return;
                }
            } catch (e) {
                showToast('提交失败: ' + e.message, 'danger');
            }
            btn.disabled = false;
            btn.innerHTML = original;
        }
