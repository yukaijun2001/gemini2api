/**
 * Gemini2API 管理面板 - 主应用入口
 */

import { initializeComponents } from './component-loader.js';
import { initThemeSwitcher } from './theme-switcher.js';
import { initAuth, apiCall, logout } from './auth.js';
import { showToast, formatNumber, getStatusBadge, maskString, copyToClipboard, showConfirm, formatDate, formatFileSize } from './utils.js';
import { initUsageStats, loadUsageStats } from './usage-chart.js';
import { initLogs } from './logs.js';
import { initSettings, loadSettings } from './settings.js';
import { initAccessKeys, loadAccessKeys } from './access-keys.js';
import { initI18n, t } from './i18n.js';
import { initLanguageSwitcher } from './language-switcher.js';

let isAppInitialized = false;
// Account cards' source data, used by the per-account test modal.
let accountsCache = [];

const elements = {
    navItems: null,
    sections: null
};

function initElements() {
    elements.navItems = document.querySelectorAll('.nav-item');
    elements.sections = document.querySelectorAll('.section');
}

function initNavigation() {
    if (!elements.navItems || !elements.sections) return;

    elements.navItems.forEach(item => {
        item.addEventListener('click', (e) => {
            e.preventDefault();
            const sectionId = item.dataset.section;
            activateSection(sectionId);
        });
    });

    window.addEventListener('hashchange', () => {
        const sectionId = window.location.hash.slice(1) || 'dashboard';
        activateSection(sectionId, false);
    });

    const initialSectionId = window.location.hash.slice(1) || 'dashboard';
    activateSection(initialSectionId, false);
}

function activateSection(sectionId, updateHash = true) {
    const known = Array.from(elements.sections || []).some(section => section.id === sectionId);
    if (!known) {
        sectionId = 'dashboard';
        updateHash = true;
    }
    elements.navItems.forEach(nav => {
        nav.classList.remove('active');
        if (nav.dataset.section === sectionId) {
            nav.classList.add('active');
        }
    });

    elements.sections.forEach(section => {
        section.classList.remove('active');
        if (section.id === sectionId) {
            section.classList.add('active');
        }
    });

    if (updateHash) {
        window.location.hash = sectionId;
    }

    loadSectionData(sectionId);
    window.scrollTo(0, 0);
}

async function loadSectionData(sectionId) {
    try {
        switch (sectionId) {
            case 'dashboard':
                await loadDashboard();
                break;
            case 'accounts':
                await loadAccounts();
                break;
            case 'usage-stats':
                await loadUsageStats();
                break;
            case 'logs':
                break;
            case 'settings':
                await loadSettings();
                break;
            case 'access-keys':
                await loadAccessKeys();
                break;
            case 'playground':
                await ensurePlaygroundModels();
                break;
        }
    } catch (error) {
        console.error(`加载${sectionId}数据失败:`, error);
    }
}

// ============================================================================
// Dashboard
// ============================================================================

async function loadDashboard() {
    const section = document.getElementById('dashboard');
    section?.setAttribute?.('aria-busy', 'true');
    try {
        const data = await apiCall('GET', '/admin/status');
        const accounts = (data.accounts || []).map(account => ({
            ...account,
            email: account.email || (String(account.label || '').includes('@') ? account.label : ''),
        }));

        const activeCount = accounts.filter(a => a.status === 'active').length;
        const totalRequests = accounts.reduce((sum, a) => sum + (a.request_count || 0), 0);
        // 池级列表（与 /v1/models 同口径：ACTIVE 账号各自心跳报的网页真实名字的并集，按心跳顺序）。
        // 旧后端没有这个字段时退回各账号列表的并集。
        const modelsSet = new Set();
        const modelLists = Array.isArray(data.models) ? [data.models] : accounts.map(a => a.models);
        modelLists.forEach(list => {
            if (Array.isArray(list)) list.forEach(m => modelsSet.add(m));
        });

        setText('stat-total', formatNumber(accounts.length));
        setText('stat-active', formatNumber(activeCount));
        setText('stat-requests', formatNumber(totalRequests));
        setText('stat-models', formatNumber(modelsSet.size || accounts.reduce((s, a) => s + (a.models_count || 0), 0)));

        const strategyMap = { 'round-robin': t('settings.strategy.roundRobin'), 'least-used': t('settings.strategy.leastUsed'), 'failover': t('settings.strategy.failover') };
        setText('info-strategy', strategyMap[data.strategy] || data.strategy);
        setText('info-concurrent', data.max_concurrent_per_account || '-');
        setText('info-total-accounts', accounts.length);
        setText('info-active-accounts', activeCount);

        renderAccountStatusGrid(accounts);
        renderModelsList(modelsSet);
        updatePlaygroundModels(modelsSet);
        await loadSystemInfo();

        // Bind and auto-check update button (must be after DOM is loaded)
        const updateBtn = document.getElementById('checkUpdateBtn');
        if (updateBtn && !updateBtn._bound) {
            updateBtn._bound = true;
            updateBtn.addEventListener('click', handleCheckUpdate);
            checkForUpdate();
        }
    } catch (error) {
        console.error('加载仪表盘失败:', error);
    } finally {
        section?.setAttribute?.('aria-busy', 'false');
    }
}

let uptimeInterval = null;

function startUptimeTimer(initialSeconds) {
    if (uptimeInterval) clearInterval(uptimeInterval);
    let seconds = initialSeconds;
    function update() {
        const d = Math.floor(seconds / 86400);
        const h = Math.floor((seconds % 86400) / 3600);
        const m = Math.floor((seconds % 3600) / 60);
        const s = seconds % 60;
        setText('uptime-display', d + t('time.days') + ' ' + h + t('time.hours') + ' ' + m + t('time.minutes') + ' ' + s + t('time.seconds'));
        seconds++;
    }
    update();
    uptimeInterval = setInterval(update, 1000);
}

async function loadSystemInfo() {
    try {
        const data = await apiCall('GET', '/admin/system-info');
        setText('sys-version', 'v' + data.version);
        setText('sys-ver-detail', 'v' + data.version);
        setText('sys-python', data.python_version);
        setText('sys-time', data.server_time);
        setText('sys-os', data.os);
        setText('sys-memory', data.memory_usage + ' MB / ' + data.memory_total + ' MB');
        setText('sys-cpu', data.cpu_percent + '%');
        setText('sys-mode', data.run_mode);
        setText('sys-pid', data.pid);
        if (data.uptime_seconds !== undefined) {
            startUptimeTimer(data.uptime_seconds);
        }
    } catch (error) {
        ['sys-version', 'sys-ver-detail', 'sys-python', 'sys-time', 'sys-os',
            'sys-memory', 'sys-cpu', 'sys-mode', 'sys-pid'].forEach(id => setText(id, '-'));
        console.error('加载系统信息失败:', error);
    }
}

// 账号卡片上的健康提示（纯函数，无 DOM 依赖，可被 node 直接跑）。
// issue #11 的教训：status 只有连挂 3 次或撞 401/403 才会变 EXPIRED，所以 cookie 已经
// 死透的账号在面板上照样绿着 ACTIVE；Requests/Errors/Models 也都没有鉴别力。
// 这里把后端真正的健康位和连续失败数摆出来，"绿着但已经死了"一眼可见。
// 返回 null 表示没什么好说的（健康且无连续失败），此时卡片不加任何噪音。
function _accountHealthNote(account) {
    if (!account) return null;
    if (account.is_healthy === false) {
        // 后端说会话不健康，但状态还标着 active —— 这正是面板骗人的那一格
        return {
            cls: account.status === 'active' ? 'text-danger' : 'text-muted',
            text: account.status === 'active'
                ? t('accounts.healthMismatch')
                : t('accounts.sessionUnhealthy')
        };
    }
    const streak = Number(account.consecutive_failures) || 0;
    if (streak > 0) {
        return { cls: 'text-warning', text: `${t('accounts.consecutiveFailures')}: ${streak}` };
    }
    return null;
}

// 与后端 app/core/account_pool.EMPTY_STREAK_THRESHOLD 对齐：连续空到这个数才算真的坏了
const EMPTY_STREAK_THRESHOLD = 3;

// 空响应提示（纯函数）。上游 HTTP 200 却一个字都没吐的次数，过去被当成成功，
// 面板上 Errors 纹丝不动 —— "每次都吐空"的账号完全看不出来（issue #11）。
// 从没空过就返回 null，不给正常账号添噪音。
function _accountEmptyNote(account) {
    const total = Number(account?.empty_count) || 0;
    if (total <= 0) return null;
    const streak = Number(account.consecutive_empty) || 0;
    return {
        cls: streak >= EMPTY_STREAK_THRESHOLD ? 'text-danger' : 'text-warning',
        text: streak > 0 ? `${total} (${t('accounts.consecutiveNow')} ${streak})` : String(total)
    };
}

// 空响应渲染成一行 account-detail；无提示时返回空串。
function _accountEmptyRow(account) {
    const note = _accountEmptyNote(account);
    if (!note) return '';
    return `
            <div class="account-detail">
                <span class="label">${t('accounts.emptyResponses')}</span>
                <span class="value ${note.cls}">${escapeHtml(note.text)}</span>
            </div>`;
}

// 最近错误的展示文本：错误摘要 + 发生时间。
// release(success=True) 只清 consecutive_failures / consecutive_empty，从不清 last_error，
// 所以三周前撞过一次 503 的账号今天仍然稳定显示那行字。不带时间的话运维会照着这条陈年旧账
// 去查根因 —— 正是 issue #11 要根治的"面板说了一句没有鉴别力的话"。
// 后端 get_status() 已经导出 last_error_at，这里把它渲染出来。
function _accountLastErrorText(account) {
    const msg = escapeHtml(String(account?.last_error ?? ''));
    if (!account?.last_error_at) return msg;
    return `${msg} (${escapeHtml(formatDate(account.last_error_at))})`;
}

// 健康提示渲染成一行 account-detail；无提示时返回空串（不占位）。
// 注意：note.text 里可能拼进后端来的数字，统一走 escapeHtml。
function _accountHealthRow(account) {
    const note = _accountHealthNote(account);
    if (!note) return '';
    return `
            <div class="account-detail">
                <span class="label">${t('accounts.health')}</span>
                <span class="value ${note.cls}">${escapeHtml(note.text)}</span>
            </div>`;
}

// 「浏览器保活」小标签（纯函数）：cookie 由浏览器保活插件推送的账号，服务端不再主动轮换
// （浏览器和服务端共用同一个谷歌会话，两边各自轮换会互相把对方顶下线）。默认的服务端轮换
// 不加任何东西；老后端没有 keepalive_mode 字段同样不显示。前导空格把它和前面的行内元素隔开。
function _accountKeepaliveTag(account) {
    if (account?.keepalive_mode !== 'browser') return '';
    return ` <span class="badge badge-info keepalive-tag" title="${escapeAttr(t('accounts.keepaliveBrowserHint'))}">${escapeHtml(t('accounts.keepaliveBrowser'))}</span>`;
}

// 「Cookie 不完整」小标签：新后端会告诉面板账号罐里有没有浏览器推来的整套 Cookie。
// 只有 PSID/PSIDTS 时模型目录可能退化成 Auto-only，等级也会显示未知；老后端没有这个字段就不显示。
function _accountCookieSetTag(account) {
    if (account?.full_cookie_set !== false) return '';
    return ` <span class="badge badge-warning cookie-set-tag" title="${escapeAttr(t('accounts.cookieSetIncompleteHint'))}">${escapeHtml(t('accounts.cookieSetIncomplete'))}</span>`;
}

// 「账号不匹配」小标签：标签是某个邮箱，但实际登录的是另一个 Google 账号。
// 这会让 Ultra 账号被免费账号的 Cookie 顶掉（模型只剩 Auto、等级未知），必须显眼。
function _accountEmailMismatchTag(account) {
    if (!account?.email_mismatch) return '';
    return ` <span class="badge badge-danger email-mismatch-tag" title="${escapeAttr(t('accounts.emailMismatchHint'))}">${escapeHtml(t('accounts.emailMismatch'))}</span>`;
}

// 账号订阅等级徽章：free / plus / pro / ultra，心跳还没探测到时显示「未知」。
function _accountTierBadge(tier) {
    const map = {
        free: ['badge-secondary', 'accounts.tierFree'],
        plus: ['badge-info', 'accounts.tierPlus'],
        pro: ['badge-success', 'accounts.tierPro'],
        ultra: ['badge-warning', 'accounts.tierUltra'],
    };
    const [cls, key] = map[String(tier || '').toLowerCase()] || ['badge-secondary', 'accounts.tierUnknown'];
    return `<span class="badge ${cls} account-tier-badge" title="${escapeAttr(t('accounts.tier'))}">${escapeHtml(t(key))}</span>`;
}

function renderAccountStatusGrid(accounts) {
    const container = document.getElementById('accountStatusGrid');
    if (!container) return;

    if (accounts.length === 0) {
        container.innerHTML = '<div class="empty-state"><i class="fas fa-server"></i><p>暂无账号</p></div>';
        return;
    }

    // 始终展示检测到的 Gemini 邮箱，不回退显示 account-N。
    container.innerHTML = accounts.map(account => `
        <div class="provider-card">
            <div class="provider-card-header">
                <h4>${escapeHtml(account.email || t('accounts.emailLabelUnavailable'))}</h4>
                <div class="provider-card-badges">${_accountTierBadge(account.tier)}${getStatusBadge(account.status)}${_accountKeepaliveTag(account)}${_accountCookieSetTag(account)}${_accountEmailMismatchTag(account)}</div>
            </div>
            <div class="account-detail">
                <span class="label">${t('accounts.requests')}</span>
                <span class="value">${formatNumber(account.request_count || 0)}</span>
            </div>
            <div class="account-detail">
                <span class="label">${t('accounts.errors')}</span>
                <span class="value">${formatNumber(account.error_count || 0)}</span>
            </div>
            <div class="account-detail">
                <span class="label">${t('accounts.concurrency')}</span>
                <span class="value">${account.active_requests || 0}</span>
            </div>
            <div class="account-detail">
                <span class="label">${t('accounts.models')}</span>
                <span class="value">${account.model_probe
                    ? escapeHtml(_modelProbeCount(account.model_probe)) : (account.models_count || 0)}</span>
            </div>
            <div class="account-detail">
                <span class="label">${t('accounts.lastSuccess')}</span>
                <span class="value">${escapeHtml(formatDate(account.last_success_at))}</span>
            </div>${_accountHealthRow(account)}${_accountEmptyRow(account)}
        </div>
    `).join('');
}

function renderModelsList(modelsSet) {
    const container = document.getElementById('modelsList');
    if (!container) return;

    // 不排序：按心跳顺序（与网页上的模型菜单一致）
    const models = Array.from(modelsSet);
    if (models.length === 0) {
        container.innerHTML = `<span class="text-muted">${t('accounts.noModels')}</span>`;
        return;
    }

    // 安全：不再把 model 拼进 onclick 单引号 JS 字符串（escapeHtml 不转义单引号，无法防逸出），
    // 改用 data-model 属性 + addEventListener，model 经 escapeAttr/escapeHtml 转义后写入
    container.innerHTML = models.map(model => `
        <span class="model-tag" data-model="${escapeAttr(model)}">
            <i class="fas fa-cube"></i> ${escapeHtml(model)}
        </span>
    `).join('');
    container.querySelectorAll('.model-tag').forEach(tag => {
        tag.addEventListener('click', () => copyModel(tag.dataset.model));
    });
}

function updatePlaygroundModels(modelsSet) {
    const select = document.getElementById('pg-model');
    if (!select) return;
    document.getElementById('pg-model-field')?.classList?.remove('is-loading');

    const models = Array.from(modelsSet);
    // Status lists pool-wide candidates, not the live options for this chat.
    // A background refresh must not silently substitute the first model.
    const previous = select.value || select.dataset?.missingModel;
    const missing = previous && !models.includes(previous);
    if (select.dataset) {
        if (missing) select.dataset.missingModel = previous;
        else delete select.dataset.missingModel;
    }
    if (models.length === 0) {
        select.innerHTML = `<option value="">${t('accounts.noModels')}</option>`;
        return;
    }

    const prompt = missing ? `<option value="">${escapeHtml(t('playground.chooseModel'))}</option>` : '';
    select.innerHTML = prompt + models.map(model =>
        `<option value="${escapeAttr(model)}">${escapeHtml(model)}</option>`
    ).join('');
    if (previous && models.includes(previous)) select.value = previous;
}

// 直接打开 / 刷新「模型测试」页（#playground）时仪表盘没加载过，下拉框会一直停在「加载中...」。
// 只在下拉框没有真实选项、或账号管理刚成功探测了模型时拉一次 /admin/status（与仪表盘同口径：
// 池级 models，旧后端退回各账号列表的并集）；切回来时保留仍在列表中的选中项。
async function ensurePlaygroundModels() {
    const select = document.getElementById('pg-model');
    if (!select) return;
    const refresh = select.dataset?.refreshModels === 'true';
    if (!refresh && select.querySelector('option[value]:not([value=""])')) return;
    if (refresh) delete select.dataset.refreshModels;
    let data;
    try {
        data = await apiCall('GET', '/admin/status');
    } catch (error) {
        // 后台刷新失败不抹掉已选模型；首次无数据则换成「无可用模型」，下次进入可重试。
        if (refresh) select.dataset.refreshModels = 'true';
        else updatePlaygroundModels(new Set());
        throw error;
    }
    const modelsSet = new Set();
    const modelLists = Array.isArray(data.models) ? [data.models] : (data.accounts || []).map(a => a.models);
    modelLists.forEach(list => {
        if (Array.isArray(list)) list.forEach(m => modelsSet.add(m));
    });
    updatePlaygroundModels(modelsSet);
}

// ============================================================================
// Accounts
// ============================================================================

const modelProbesInFlight = new Set();

function _modelProbeCount(probe) {
    const count = Array.isArray(probe.models) ? probe.models.length : 0;
    return probe.status === 'ok' ? formatNumber(count)
        : (count ? `${formatNumber(count)} · ${t('accounts.modelProbe.previous')}` : '—');
}

function _modelProbeMessage(status) {
    const keys = {
        ok: 'accounts.modelProbe.confirmed',
        stale: 'accounts.modelProbe.stale',
        failed: 'accounts.modelProbe.failed',
        unavailable: 'accounts.modelProbe.unavailable'
    };
    return t(Object.prototype.hasOwnProperty.call(keys, status) ? keys[status] : 'accounts.modelProbe.unknown');
}

function _accountModelProbeDetails(probe) {
    const names = probe.model_names ?? {};
    const models = Array.isArray(probe.models) ? probe.models.filter(model => typeof model === 'string') : [];
    const list = models.map(model => {
        const name = Object.prototype.hasOwnProperty.call(names, model) ? names[model] : null;
        if (typeof name !== 'string' || !name) return escapeHtml(model);
        return `<span title="${escapeAttr(model)}">${escapeHtml(name)}</span>`;
    }).join(', ');
    const lastSuccess = probe.last_success_at;
    const source = probe.thinking_levels_source;
    const levels = Array.isArray(probe.thinking_levels) ? probe.thinking_levels : [];
    const levelLabels = ['low', 'medium', 'high'].filter(level => levels.includes(level))
        .map(level => t(`settings.thinkingLevel.${level}`)).join(' / ');
    const thinkingDetail = source === 'gateway' && levelLabels
        ? `<span>${escapeHtml(levelLabels)}</span><span class="text-muted">${escapeHtml(t('accounts.modelProbe.thinkingHint'))}</span>`
        : `<span class="text-muted">${escapeHtml(t(source === 'disabled'
            ? 'accounts.modelProbe.thinkingDisabled' : 'accounts.modelProbe.thinkingUnknown'))}</span>`;
    const status = list && probe.status !== 'ok' && probe.status !== 'stale'
        ? `${_modelProbeMessage(probe.status)} · ${t('accounts.modelProbe.previous')}`
        : _modelProbeMessage(probe.status);

    return `
            <div class="account-detail account-probe-detail">
                <span class="label">${escapeHtml(t('accounts.modelProbe.models'))}</span>
                <div class="value account-probe-value">
                    ${list ? `<span>${list}</span>` : (probe.status === 'ok' ? `<span>${escapeHtml(t('accounts.noModels'))}</span>` : '')}
                    <span class="text-muted">${escapeHtml(status)}</span>
                    ${lastSuccess ? `<span class="text-muted">${escapeHtml(t('accounts.modelProbe.lastSuccess'))}: <time datetime="${escapeAttr(lastSuccess)}">${escapeHtml(formatDate(lastSuccess))}</time></span>` : ''}
                </div>
            </div>
            <div class="account-detail account-probe-detail">
                <span class="label">${escapeHtml(t('accounts.modelProbe.thinking'))}</span>
                <div class="value account-probe-value">${thinkingDetail}</div>
            </div>`;
}

function _modelProbeButtonLabel(pending) {
    return t(pending ? 'accounts.modelProbe.refreshing' : 'accounts.modelProbe.refresh');
}

function _setModelProbeButton(button, pending) {
    const label = _modelProbeButtonLabel(pending);
    button.querySelector('span').textContent = label;
    button.setAttribute('aria-label', `${label}: ${button.dataset.accountLabel || button.dataset.accountId}`);
    button.setAttribute('aria-disabled', String(pending));
}

async function probeAccountModels(button) {
    const accountId = button.dataset.accountId;
    // 用账号 ID 做并发门闩；列表重绘换了按钮节点，也不能重复发同一账号的请求。
    if (modelProbesInFlight.has(accountId)) return;
    modelProbesInFlight.add(accountId);
    _setModelProbeButton(button, true);
    const findButton = () => Array.from(document.getElementById('accountsList')
        ?.querySelectorAll('.acc-probe-models-btn') ?? []).find(item => item.dataset.accountId === accountId);
    try {
        const result = await apiCall('POST', `/admin/accounts/${encodeURIComponent(accountId)}/probe-models`);
        const probe = result?.model_probe;
        if (!probe) {
            showToast(t('accounts.modelProbe.failed'), 'error');
            return;
        }
        const card = findButton()?.closest('.account-card');
        const details = card?.querySelector('.account-probe-details');
        if (details) details.innerHTML = _accountModelProbeDetails(probe);
        const badge = card?.querySelector('.account-tier-badge');
        if (badge && typeof result.tier === 'string') badge.outerHTML = _accountTierBadge(result.tier);
        const kind = probe.status === 'ok' ? 'success' : probe.status === 'stale' ? 'warning' : 'error';
        showToast(`${button.dataset.accountLabel || accountId}: ${_modelProbeMessage(probe.status)}`, kind);
        if (probe.status === 'ok') {
            // 若模型测试页已经打开过，下次进入时按池级列表重载，不丢仍在列表中的选中项。
            const select = document.getElementById('pg-model');
            if (select) select.dataset.refreshModels = 'true';
        }
    } catch (error) {
        showToast(`${t('accounts.modelProbe.failed')}: ${error.message}`, 'error');
    } finally {
        modelProbesInFlight.delete(accountId);
        const current = findButton();
        if (current) _setModelProbeButton(current, false);
    }
}

// 模型熔断横幅（v1.6.46 规格 C.7 / I.14）：任一模型族 open / half_open、且熔断开关开着时，
// 在账号页顶部提示一行。open 显示绝对时间（loadAccounts 不轮询，倒计时只是打开页面那一刻的
// 快照）；half_open 单独一句（此时没有剩余时间可说）；MODEL_BREAKER_ENABLED=false 时谷歌照常调、
// 不绕开，所以不显示。族名、last_reason 都来自后端，照样转义。
function _modelBreakerBanner(breakers) {
    if (!breakers || typeof breakers !== 'object') return '';
    const lines = [];
    for (const [family, b] of Object.entries(breakers)) {
        if (!b || b.enabled === false) continue;
        let text;
        if (b.state === 'open') {
            text = t('accounts.breakerOpen')
                .replace('{family}', () => family)
                .replace('{time}', () => formatDate(b.retry_at));
        } else if (b.state === 'half_open') {
            text = t('accounts.breakerHalfOpen').replace('{family}', () => family);
            if (b.probe_in_flight) text += ` (${t('accounts.breakerProbing')})`;
        } else {
            continue;
        }
        const reason = b.last_reason
            ? `<div class="breaker-reason">${escapeHtml(t('accounts.breakerLastReason'))}: ${escapeHtml(String(b.last_reason))}</div>`
            : '';
        lines.push(`<div class="breaker-line"><div>${escapeHtml(text)}</div>${reason}</div>`);
    }
    if (!lines.length) return '';
    return `<div class="breaker-banner" role="status"><i class="fas fa-exclamation-triangle"></i><div>${lines.join('')}</div></div>`;
}

async function loadAccounts() {
    const container = document.getElementById('accountsList');
    container?.setAttribute?.('aria-busy', 'true');
    try {
        const data = await apiCall('GET', '/admin/accounts');
        const accounts = (data.accounts || []).map(account => ({
            ...account,
            email: account.email || (String(account.label || '').includes('@') ? account.label : ''),
        }));
        accountsCache = accounts;

        // 熔断横幅读的就是这个端点的 model_breakers（/admin/status 与 /admin/accounts 共用同一份）
        const breakerBanner = document.getElementById('modelBreakerBanner');
        if (breakerBanner) breakerBanner.innerHTML = _modelBreakerBanner(data.model_breakers);

        if (!container) return;

        if (accounts.length === 0) {
            container.innerHTML = `
                <div class="empty-state">
                    <i class="fas fa-users"></i>
                    <p>暂无账号</p>
                    <button class="btn btn-primary" onclick="window.app.openAddAccountModal()">
                        <i class="fas fa-plus"></i> ${t('accounts.noAccounts')}
                    </button>
                </div>`;
            return;
        }

        // 安全：account.label 来自服务端探测的邮箱；id/label 既作为文本（escapeHtml）也进入按钮的
        // data-* 属性（escapeAttr）。关键修复：原 onclick 把 label 拼进单引号 JS 字符串，
        // escapeHtml 不转义单引号无法防逸出，故改为 data-account-id/data-account-label +
        // addEventListener，使用户数据不再出现在属性内的 JS 字符串字面量里。
        container.innerHTML = accounts.map(account => {
            const idEsc = escapeAttr(account.id);
            // 账号名只认探测到的 Gemini 邮箱；没有就显示「邮箱待探测」，绝不回退成 account-N。
            const emailText = String(account.email || account.label || '').trim();
            const emailName = emailText.includes('@') ? emailText : t('accounts.emailLabelUnavailable');
            const labelEsc = escapeAttr(emailName === t('accounts.emailLabelUnavailable') ? '' : emailName);
            const probe = account.model_probe;
            const probing = probe && modelProbesInFlight.has(String(account.id));
            const probeLabel = probe ? _modelProbeButtonLabel(probing) : '';
            return `
            <div class="account-card">
                <div class="account-card-header">
                    <div>
                <h4>${escapeHtml(emailName)}</h4>
                        <span class="text-muted">ID: ${escapeHtml(String(account.id ?? ''))}</span>${_accountKeepaliveTag(account)}${_accountCookieSetTag(account)}${_accountEmailMismatchTag(account)}
                    </div>
                    <div class="account-card-badges">${_accountTierBadge(account.tier)}${getStatusBadge(account.status)}</div>
                </div>
                <div class="account-detail">
                    <span class="label">PSID</span>
                    <span class="value">${escapeHtml(maskString(account.psid || '', 12))}</span>
                </div>
                ${account.proxy ? `<div class="account-detail">
                    <span class="label">${t('accounts.proxy')}</span>
                    <span class="value">${escapeHtml(account.proxy)}</span>
                </div>` : ''}
                <div class="account-detail">
                    <span class="label">${t('accounts.requests')}</span>
                    <span class="value">${formatNumber(account.request_count || 0)}</span>
                </div>
                <div class="account-detail">
                    <span class="label">${t('accounts.errors')}</span>
                    <span class="value">${formatNumber(account.error_count || 0)}</span>
                </div>
                ${probe ? `<div class="account-probe-details">${_accountModelProbeDetails(probe)}</div>` : `<div class="account-detail">
                    <span class="label">${t('accounts.models')}</span>
                    <span class="value">${Array.isArray(account.models) && account.models.length
                        ? escapeHtml(account.models.join(', '))
                        : (account.models_count || 0)}</span>
                </div>`}
                <div class="account-detail">
                    <span class="label">${t('accounts.lastSuccess')}</span>
                    <span class="value">${escapeHtml(formatDate(account.last_success_at))}</span>
                </div>
    ${_accountHealthRow(account)}${_accountEmptyRow(account)}
                ${account.last_error ? `
                <div class="account-detail">
                    <span class="label">${t('accounts.lastError')}</span>
                    <span class="value text-muted">${_accountLastErrorText(account)}</span>
                </div>` : ''}
                <div class="account-actions">
                    <button class="btn btn-sm btn-primary acc-test-btn" data-account-id="${idEsc}">
                        <i class="fas fa-vial"></i> ${t('accounts.test')}
                    </button>
                    <button class="btn btn-sm btn-outline acc-check-btn" data-account-id="${idEsc}">
                        <i class="fas fa-heartbeat"></i> ${t('accounts.check')}
                    </button>
                    ${probe ? `<button type="button" class="btn btn-sm btn-outline acc-probe-models-btn"
                            data-account-id="${idEsc}" data-account-label="${labelEsc}"
                            aria-label="${escapeAttr(`${probeLabel}: ${emailName}`)}" aria-disabled="${probing}">
                        <i class="fas fa-sync-alt" aria-hidden="true"></i> <span>${escapeHtml(probeLabel)}</span>
                    </button>` : ''}
                    <button class="btn btn-sm btn-outline acc-cookie-btn" data-account-id="${idEsc}" data-account-label="${labelEsc}">
                        <i class="fas fa-cookie-bite"></i> ${t('accounts.updateCookie')}
                    </button>
                    <button class="btn btn-sm btn-outline acc-edit-label-btn" data-account-id="${idEsc}" data-account-label="${labelEsc}">
                        <i class="fas fa-sync-alt"></i> ${escapeHtml(t('accounts.refreshEmailLabel'))}
                    </button>
                    <button class="btn btn-sm btn-outline acc-proxy-btn" data-account-id="${idEsc}" data-account-proxy="${escapeAttr(account.proxy || '')}">
                        <i class="fas fa-globe"></i> ${escapeHtml(t('accounts.editProxy'))}
                    </button>
                    <button class="btn btn-sm btn-danger acc-remove-btn" data-account-id="${idEsc}">
                        <i class="fas fa-trash"></i> ${t('accounts.delete')}
                    </button>
                </div>
            </div>
        `;
        }).join('');

        // 通过 dataset 取回原始（已解码）值绑定事件，避免用户数据出现在 inline JS 字符串里
        container.querySelectorAll('.acc-check-btn').forEach(btn => {
            btn.addEventListener('click', () => checkAccount(btn.dataset.accountId));
        });
        container.querySelectorAll('.acc-test-btn').forEach(btn => {
            btn.addEventListener('click', () => openTestAccountModal(btn.dataset.accountId));
        });
        container.querySelectorAll('.acc-probe-models-btn').forEach(btn => {
            btn.addEventListener('click', () => probeAccountModels(btn));
        });
        container.querySelectorAll('.acc-cookie-btn').forEach(btn => {
            btn.addEventListener('click', () => openUpdateCookieModal(btn.dataset.accountId, btn.dataset.accountLabel || ''));
        });
        container.querySelectorAll('.acc-edit-label-btn').forEach(btn => {
            btn.addEventListener('click', () => openEditLabelModal(btn.dataset.accountId, btn.dataset.accountLabel || ''));
        });
        container.querySelectorAll('.acc-proxy-btn').forEach(btn => {
            btn.addEventListener('click', () => openEditProxyModal(btn.dataset.accountId, btn.dataset.accountProxy || ''));
        });
        container.querySelectorAll('.acc-remove-btn').forEach(btn => {
            btn.addEventListener('click', () => removeAccount(btn.dataset.accountId));
        });
    } catch (error) {
        console.error('加载账号列表失败:', error);
        if (container) {
            container.innerHTML = `
                <div class="empty-state">
                    <i class="fas fa-exclamation-circle"></i>
                    <p>${escapeHtml(t('accounts.loadFailed') || '加载失败')}</p>
                </div>`;
        }
    } finally {
        if (container) {
            container.setAttribute?.('aria-busy', 'false');
            container.removeAttribute?.('inert');
        }
    }
}

async function checkAccount(accountId) {
    try {
        showToast(t('accounts.checking'), 'info');
        const result = await apiCall('GET', `/admin/accounts/${accountId}/check`);
        showToast(t(result.valid ? 'accounts.checkValid' : 'accounts.checkFailed'), result.valid ? 'success' : 'error');
        await loadAccounts();
        await loadDashboard();
    } catch (error) {
        showToast(`${t('accounts.checkFailed')}: ${error.message}`, 'error');
    }
}

function openTestAccountModal(accountId) {
    const account = accountsCache.find(a => String(a.id) === String(accountId));
    if (!account) {
        showToast(t('accounts.test.failed') + ': account not found', 'error');
        return;
    }
    const email = String(account.email || account.label || account.id || '');
    const models = Array.isArray(account.models) && account.models.length
        ? account.models : ['gemini-auto'];
    const names = (account.model_probe && account.model_probe.model_names) || {};
    const options = models.map(model => {
        const friendly = names[model] ? ` · ${names[model]}` : '';
        return `<option value="${escapeAttr(model)}">${escapeHtml(model + friendly)}</option>`;
    }).join('');
    const defaultModel = models.includes('gemini-auto') ? 'gemini-auto' : models[0];

    const overlay = document.createElement('div');
    overlay.className = 'modal-overlay active';
    overlay.style.bottom = '0';
    overlay.innerHTML = `
        <div role="dialog" aria-modal="true" aria-label="${escapeAttr(t('accounts.test.title'))}"
             style="background:var(--bg-primary);border-radius:16px;width:92%;max-width:760px;max-height:92vh;display:flex;flex-direction:column;box-shadow:0 24px 80px rgba(0,0,0,.35);animation:modalIn .2s ease;overflow:hidden">
            <div style="display:flex;align-items:center;justify-content:space-between;padding:1.15rem 1.5rem;border-bottom:1px solid var(--border-color)">
                <h3 style="margin:0;font-size:1.1rem;font-weight:700;color:var(--text-primary)">${escapeHtml(t('accounts.test.title'))}</h3>
                <button type="button" class="test-close-x" aria-label="${escapeAttr(t('accounts.test.close'))}"
                        style="width:34px;height:34px;border-radius:50%;border:none;background:var(--bg-tertiary);color:var(--text-secondary);cursor:pointer">
                    <i class="fas fa-times"></i>
                </button>
            </div>
            <div style="padding:1.25rem 1.5rem;overflow-y:auto">
                <div style="display:flex;align-items:center;gap:.9rem;padding:.9rem 1rem;background:var(--bg-tertiary);border:1px solid var(--border-color);border-radius:14px;margin-bottom:1.1rem">
                    <div style="width:48px;height:48px;border-radius:12px;background:linear-gradient(135deg,#2dd4bf,#0f9f8f);display:flex;align-items:center;justify-content:center;color:#fff;flex-shrink:0">
                        <i class="fas fa-play" style="font-size:1rem"></i>
                    </div>
                    <div style="min-width:0;flex:1">
                        <div style="font-weight:700;color:var(--text-primary);white-space:nowrap;overflow:hidden;text-overflow:ellipsis">${escapeHtml(email)}</div>
                        <div style="display:flex;gap:.4rem;margin-top:.32rem;flex-wrap:wrap">
                            <span style="font-size:.68rem;padding:.1rem .4rem;border-radius:6px;background:var(--bg-primary);color:var(--text-secondary);border:1px solid var(--border-color)">GEMINI</span>
                            <span style="font-size:.68rem;padding:.1rem .4rem;border-radius:6px;background:var(--bg-primary);color:var(--text-secondary);border:1px solid var(--border-color)">${escapeHtml(t('accounts.test.account'))}</span>
                        </div>
                    </div>
                    <div style="display:flex;gap:.4rem;align-items:center;flex-shrink:0">${_accountTierBadge(account.tier)}${getStatusBadge(account.status)}</div>
                </div>

                <label for="acc-test-model" style="display:block;margin:0 0 .45rem;font-size:.82rem;font-weight:600;color:var(--text-primary)">${escapeHtml(t('accounts.test.model'))}</label>
                <select id="acc-test-model" class="form-control" style="margin-bottom:1.05rem">${options}</select>

                <label for="acc-test-mode" style="display:block;margin:0 0 .45rem;font-size:.82rem;font-weight:600;color:var(--text-primary)">${escapeHtml(t('accounts.test.mode'))}</label>
                <select id="acc-test-mode" class="form-control" style="margin-bottom:1.05rem">
                    <option value="normal">${escapeHtml(t('accounts.test.mode.normal'))}</option>
                </select>

                <div id="acc-test-log" role="log" aria-live="polite"
                     style="background:#0f172a;border-radius:12px;padding:.9rem 1rem;height:210px;overflow:auto;font-family:ui-monospace,SFMono-Regular,Menlo,Consolas,monospace;font-size:.78rem;line-height:1.75;color:#94a3b8">
                    <div style="color:#64748b"><i class="fas fa-play" style="margin-right:.45rem"></i>${escapeHtml(t('accounts.test.ready'))}</div>
                </div>
            </div>
            <div style="display:flex;align-items:center;justify-content:space-between;gap:.75rem;padding:1rem 1.5rem;border-top:1px solid var(--border-color);flex-wrap:wrap">
                <div style="display:flex;align-items:center;gap:1.1rem;color:var(--text-secondary);font-size:.78rem;flex-wrap:wrap">
                    <span><i class="fas fa-th" style="margin-right:.35rem"></i>${escapeHtml(t('accounts.test.modelsLabel'))}</span>
                    <span><i class="fas fa-comment-dots" style="margin-right:.35rem"></i>${escapeHtml(t('accounts.test.prompt'))}: "hi"</span>
                </div>
                <div style="display:flex;gap:.6rem">
                    <button type="button" class="btn btn-outline test-close-btn">${escapeHtml(t('accounts.test.close'))}</button>
                    <button type="button" class="btn btn-primary test-start-btn"><i class="fas fa-play"></i> ${escapeHtml(t('accounts.test.start'))}</button>
                </div>
            </div>
        </div>`;

    const close = () => {
        overlay.style.opacity = '0';
        setTimeout(() => overlay.remove(), 200);
    };
    overlay.querySelector('.test-close-x').onclick = close;
    overlay.querySelector('.test-close-btn').onclick = close;
    overlay.addEventListener('click', (event) => { if (event.target === overlay) close(); });

    const modelSelect = overlay.querySelector('#acc-test-model');
    modelSelect.value = defaultModel;
    const logEl = overlay.querySelector('#acc-test-log');
    const appendLog = (text, color = '#94a3b8') => {
        const line = document.createElement('div');
        line.style.color = color;
        line.style.whiteSpace = 'pre-wrap';
        line.textContent = `[${new Date().toLocaleTimeString()}] ${text}`;
        logEl.appendChild(line);
        logEl.scrollTop = logEl.scrollHeight;
    };

    const startBtn = overlay.querySelector('.test-start-btn');
    startBtn.onclick = async () => {
        const model = modelSelect.value;
        startBtn.disabled = true;
        startBtn.innerHTML = `<i class="fas fa-spinner fa-spin"></i> ${escapeHtml(t('accounts.test.running'))}`;
        logEl.innerHTML = '';
        appendLog(`账号: ${email}`, '#e2e8f0');
        appendLog(`模型: ${model}`);
        appendLog('发送请求...');
        const controller = new AbortController();
        const timeoutMs = 70000;
        const timer = setTimeout(() => controller.abort(), timeoutMs);
        try {
            const result = await apiCall('POST', `/admin/accounts/${encodeURIComponent(accountId)}/test`, {
                model,
                prompt: 'hi',
            }, { signal: controller.signal, silent: true });
            const ms = result.elapsed_ms || 0;
            appendLog(`响应: ${result.ok ? 'OK' : 'FAILED'} (${ms}ms)`, result.ok ? '#34d399' : '#f87171');
            if (result.model_selected !== null && result.model_selected !== undefined) {
                const active = result.model_active ? ` · ${result.model_active}` : '';
                appendLog(`模型选择: selected=${result.model_selected}${active}`,
                    result.model_selected ? '#34d399' : '#f59e0b');
            }
            if (result.thinking_level) {
                const confirmed = result.thinking_level_selected === false ? '未确认' : '已确认';
                appendLog(`思考档位: ${result.thinking_level} (${confirmed})`,
                    result.thinking_level_selected === false ? '#f59e0b' : '#34d399');
            }
            appendLog('返回内容:', '#e2e8f0');
            appendLog(result.text || '(空)', '#cbd5e1');
            appendLog(result.ok ? t('accounts.test.success') : t('accounts.test.failed'),
                result.ok ? '#34d399' : '#f87171');
        } catch (error) {
            if (error && error.name === 'AbortError') {
                appendLog('测试超时（70s），已取消', '#f87171');
            } else {
                appendLog(`${t('accounts.test.failed')}: ${error.message}`, '#f87171');
            }
        } finally {
            clearTimeout(timer);
            startBtn.disabled = false;
            startBtn.innerHTML = `<i class="fas fa-play"></i> ${escapeHtml(t('accounts.test.start'))}`;
            loadAccounts();
            loadDashboard();
        }
    };

    document.body.appendChild(overlay);
    modelSelect.focus();
}

async function removeAccount(accountId) {
    const confirmed = await showConfirm({
        title: t('confirm.delete.title'),
        message: t('confirm.delete.message'),
        confirmText: t('confirm.delete.btn'),
        cancelText: t('confirm.cancel'),
        type: 'danger'
    });
    if (!confirmed) return;

    try {
        showToast(t('accounts.deleting'), 'info');
        await apiCall('DELETE', `/admin/accounts/${accountId}`);
        showToast(t('accounts.deleted'), 'success');
        await loadAccounts();
        await loadDashboard();
    } catch (error) {
        showToast(`${t('accounts.deleteFailed')}: ${error.message}`, 'error');
    }
}

function openAddAccountModal() {
    const modal = document.getElementById('addAccountModal');
    if (modal) {
        modal.classList.add('active');
        const status = document.getElementById('batchLoginStatus');
        if (status) {
            status.hidden = true;
            status.innerHTML = '';
        }
    }
}

function closeAddAccountModal() {
    const modal = document.getElementById('addAccountModal');
    if (modal) {
        modal.classList.remove('active');
        const inputs = modal.querySelectorAll('input, textarea');
        inputs.forEach(input => { input.value = ''; });
        const status = document.getElementById('batchLoginStatus');
        if (status) {
            status.hidden = true;
            status.innerHTML = '';
        }
    }
}

let loginSessionId = null;
let loginSessionTimer = null;

function showLoginSession(result) {
    closeAddAccountModal();
    loginSessionId = result.session_id;
    const modal = document.getElementById('loginSessionModal');
    const frame = document.getElementById('loginSessionFrame');
    const status = document.getElementById('loginSessionStatus');
    if (frame) frame.src = result.viewer_url || 'about:blank';
    if (status) status.textContent = t('accounts.loginWaiting');
    if (modal) modal.classList.add('active');
    if (loginSessionTimer) clearTimeout(loginSessionTimer);
    loginSessionTimer = setTimeout(() => pollLoginSession(result.session_id), 1500);
}

async function startLoginSession() {
    const proxy = document.getElementById('add-proxy')?.value.trim() || '';
    const button = document.getElementById('startManualLogin');
    if (button) {
        button.disabled = true;
        button.classList?.add('is-loading');
        button.setAttribute?.('aria-busy', 'true');
    }
    try {
        showToast(t('accounts.loginStarting'), 'info');
        const result = await apiCall('POST', '/admin/accounts/login-session', proxy ? { proxy } : {});
        showLoginSession(result);
    } catch (error) {
        showToast(`${t('accounts.loginFailed')}: ${error.message}`, 'error');
    } finally {
        if (button) {
            button.disabled = false;
            button.classList?.remove('is-loading');
            button.removeAttribute?.('aria-busy');
        }
    }
}

let batchLoginJobId = null;
let batchLoginTimer = null;

function renderBatchLogin(job) {
    const status = document.getElementById('batchLoginStatus');
    if (!status) return;
    status.hidden = false;
    const labels = {
        queued: t('accounts.batchQueued'),
        starting: t('accounts.batchStarting'),
        email: t('accounts.batchSigningIn'),
        password: t('accounts.batchSigningIn'),
        totp: t('accounts.batchSigningIn'),
        captcha: t('accounts.batchCaptcha'),
        importing: t('accounts.batchImporting'),
        done: t('accounts.batchDone'),
        duplicate: t('accounts.batchDuplicate'),
        failed: t('accounts.batchFailed'),
        cancelled: t('accounts.batchCancelled'),
    };
    const rows = (job.items || []).map(item => {
        const state = item.state || 'queued';
        const label = labels[item.stage] || labels[state] || item.stage || state;
        const tier = item.tier ? `<span class="batch-login-tier">${escapeHtml(item.tier)}</span>` : '';
        const detail = item.error
            ? `<span class="batch-login-error">${escapeHtml(item.error)}</span>`
            : '';
        const viewer = item.viewer_url && state !== 'done'
            ? `<a class="batch-login-open" href="${escapeAttr(item.viewer_url)}" target="_blank" rel="noopener">${escapeHtml(t('accounts.batchOpenWindow'))}</a>`
            : '';
        return `<li class="batch-login-item batch-login-${escapeAttr(state)}">
            <span class="batch-login-email">${escapeHtml(item.email || '')}</span>
            ${tier}${viewer}<span class="batch-login-state">${escapeHtml(label)}</span>${detail}
        </li>`;
    }).join('');
    const captcha = (job.items || []).some(item => item.stage === 'captcha');
    const hint = captcha
        ? `<div class="batch-login-hint">${escapeHtml(t('accounts.batchCaptchaHint'))}</div>`
        : '';
    status.innerHTML = `<div class="batch-login-summary">${escapeHtml(
        t('accounts.batchProgress')
    )} ${job.done || 0}/${job.total || 0}</div>${hint}<ul class="batch-login-list">${rows}</ul>`;
}

async function pollBatchLogin(jobId) {
    if (batchLoginJobId !== jobId) return;
    batchLoginTimer = null;
    try {
        const job = await apiCall('GET', `/admin/accounts/batch-login/${encodeURIComponent(jobId)}`, null, { silent: true });
        if (batchLoginJobId !== jobId) return;
        renderBatchLogin(job);
        if (job.state === 'done' || job.state === 'failed') {
            const ok = (job.items || []).filter(item => item.state === 'done').length;
            if (job.state === 'failed') {
                showToast(job.error || t('accounts.batchFailed'), 'error');
            } else {
                showToast(`${t('accounts.batchFinished')} ${ok}/${job.total || 0}`, ok ? 'success' : 'error');
            }
            batchLoginJobId = null;
            await loadAccounts();
            await loadDashboard();
            return;
        }
        batchLoginTimer = setTimeout(() => pollBatchLogin(jobId), 2000);
    } catch (error) {
        if (batchLoginJobId !== jobId) return;
        const status = document.getElementById('batchLoginStatus');
        if (status) {
            status.hidden = false;
            status.textContent = `${t('accounts.batchFailed')}: ${error.message}`;
        }
        batchLoginTimer = setTimeout(() => pollBatchLogin(jobId), 3000);
    }
}

async function startBatchLogin() {
    const text = document.getElementById('batch-accounts')?.value.trim() || '';
    const proxy = document.getElementById('add-proxy')?.value.trim() || '';
    const button = document.getElementById('confirmAddAccount');
    if (!text) {
        showToast(t('accounts.batchEmpty'), 'error');
        return;
    }
    if (batchLoginJobId) {
        showToast(t('accounts.batchRunning'), 'info');
        return;
    }
    if (button) {
        button.disabled = true;
        button.classList?.add('is-loading');
        button.setAttribute?.('aria-busy', 'true');
    }
    try {
        const job = await apiCall('POST', '/admin/accounts/batch-login', proxy ? { text, proxy } : { text });
        batchLoginJobId = job.job_id;
        renderBatchLogin(job);
        batchLoginTimer = setTimeout(() => pollBatchLogin(job.job_id), 1500);
    } catch (error) {
        showToast(`${t('accounts.batchFailed')}: ${error.message}`, 'error');
    } finally {
        if (button) {
            button.disabled = false;
            button.classList?.remove('is-loading');
            button.removeAttribute?.('aria-busy');
        }
    }
}

async function pollLoginSession(sessionId) {
    if (loginSessionId !== sessionId) return;
    loginSessionTimer = null;
    const status = document.getElementById('loginSessionStatus');
    try {
        const data = await apiCall('GET', `/admin/accounts/login-session/${encodeURIComponent(sessionId)}`, null, { silent: true });
        if (loginSessionId !== sessionId) return;
        if (data.state === 'logged_in') {
            if (status) status.textContent = t('accounts.loginDetected');
            await completeLoginSession(sessionId);
            return;
        }
        if (['expired', 'failed', 'cancelled'].includes(data.state)) {
            const detail = data.error || t('accounts.loginExpired');
            if (status) status.textContent = detail;
            showToast(detail, 'error');
            await abortLoginSession(sessionId);
            return;
        }
        if (status) {
            status.textContent = data.email
                ? `${t('accounts.loginWaiting')} — ${data.email}`
                : t('accounts.loginWaiting');
        }
        loginSessionTimer = setTimeout(() => pollLoginSession(sessionId), 2000);
    } catch (error) {
        if (status) status.textContent = `${t('accounts.loginFailed')}: ${error.message}`;
        loginSessionTimer = setTimeout(() => pollLoginSession(sessionId), 3000);
    }
}

async function completeLoginSession(sessionId) {
    const status = document.getElementById('loginSessionStatus');
    try {
        const result = await apiCall('POST', `/admin/accounts/login-session/${encodeURIComponent(sessionId)}/complete`);
        const email = result?.account?.email || '';
        showToast(email ? `${t('accounts.loginSuccess')}: ${email}` : t('accounts.loginSuccess'), 'success');
        cleanupLoginSession(true);
        await loadAccounts();
        await loadDashboard();
    } catch (error) {
        showToast(`${t('accounts.loginFailed')}: ${error.message}`, 'error');
        if (status) status.textContent = `${t('accounts.loginFailed')}: ${error.message}`;
        await abortLoginSession(sessionId);
    }
}

async function cancelLoginSession() {
    const sessionId = loginSessionId;
    await abortLoginSession(sessionId);
}

async function abortLoginSession(sessionId) {
    cleanupLoginSession(true);
    if (!sessionId) return;
    try {
        await apiCall('DELETE', `/admin/accounts/login-session/${encodeURIComponent(sessionId)}`, null, { silent: true });
    } catch {
        // The worker may already have expired or completed the session.
    }
}

function cleanupLoginSession(clearFrame = true) {
    if (loginSessionTimer) {
        clearTimeout(loginSessionTimer);
        loginSessionTimer = null;
    }
    loginSessionId = null;
    const modal = document.getElementById('loginSessionModal');
    if (modal) modal.classList.remove('active');
    if (clearFrame) {
        const frame = document.getElementById('loginSessionFrame');
        if (frame) frame.src = 'about:blank';
    }
}

// ============================================================================
// Update Cookie Modal
// ============================================================================

let updateCookieAccountId = null;

function openUpdateCookieModal(accountId, label) {
    updateCookieAccountId = accountId;
    const modal = document.getElementById('updateCookieModal');
    const title = document.getElementById('updateCookieTitle');
    if (title) title.textContent = `更新 Cookie - ${label || accountId}`;
    if (modal) modal.classList.add('active');
}

function closeUpdateCookieModal() {
    const modal = document.getElementById('updateCookieModal');
    if (modal) {
        modal.classList.remove('active');
        const inputs = modal.querySelectorAll('input, textarea');
        inputs.forEach(input => { input.value = ''; });
    }
    updateCookieAccountId = null;
}

// 从粘贴的整段 Cookie 请求头里取某个名字的值（同名取第一个）。服务端会按同一口径再解析一遍整段、
// 并核对 psid / psidts 与其中的 __Secure-1PSID / __Secure-1PSIDTS 一致。
function _cookieFromHeader(header, name) {
    const text = header.replace(/^\s*cookie:\s*/i, '');
    for (const part of text.split(/[;\r\n]+/)) {
        const idx = part.indexOf('=');
        if (idx <= 0) continue;
        if (part.slice(0, idx).trim() === name) return part.slice(idx + 1).trim();
    }
    return '';
}

async function submitUpdateCookie() {
    const header = document.getElementById('update-cookie-header')?.value.trim() || '';
    let psid = document.getElementById('update-psid')?.value.trim() || '';
    let psidts = document.getElementById('update-psidts')?.value.trim() || '';
    const extra = {};

    if (header) {
        // 谷歌 11-20 改版后要整段 Cookie（含 OSID）：psid / psidts 一律以整段里的为准
        psid = _cookieFromHeader(header, '__Secure-1PSID');
        psidts = _cookieFromHeader(header, '__Secure-1PSIDTS');
        if (!psid) {
            showToast(t('accounts.fullCookieNoPsid'), 'warning');
            return;
        }
        extra.cookie_header = header;
    }

    if (!psid) {
        showToast(t('accounts.needPsid'), 'warning');
        return;
    }

    if (!updateCookieAccountId) {
        showToast('未选择账号', 'error');
        return;
    }

    const button = document.getElementById('confirmUpdateCookie');
    if (button) {
        button.disabled = true;
        button.classList?.add('is-loading');
        button.setAttribute?.('aria-busy', 'true');
    }
    try {
        showToast('正在更新 Cookie...', 'info');
        await apiCall('PUT', `/admin/accounts/${updateCookieAccountId}/cookies`, { psid, psidts, ...extra });
        showToast('Cookie 更新成功', 'success');
        closeUpdateCookieModal();
        await loadAccounts();
        await loadDashboard();
    } catch (error) {
        showToast(`更新失败: ${error.message}`, 'error');
    } finally {
        if (button) {
            button.disabled = false;
            button.classList?.remove('is-loading');
            button.removeAttribute?.('aria-busy');
        }
    }
}

// ============================================================================
// Edit Label Modal
// ============================================================================

let editLabelAccountId = null;

function openEditLabelModal(accountId, label) {
    editLabelAccountId = accountId;
    const modal = document.getElementById('editLabelModal');
    const title = document.getElementById('editLabelTitle');
    const input = document.getElementById('edit-label-input');
    if (title) title.textContent = `${t('accounts.refreshEmailLabel')} - ${label || accountId}`;
    if (input) {
        const emailText = String(label || '').trim();
        input.value = emailText.includes('@') ? emailText : t('accounts.emailLabelUnavailable');
    }
    if (input) input.readOnly = true;
    if (modal) modal.classList.add('active');
    if (input) {
        input.focus();
        input.select();
    }
}

function closeEditLabelModal() {
    const modal = document.getElementById('editLabelModal');
    if (modal) {
        modal.classList.remove('active');
        const inputs = modal.querySelectorAll('input');
        inputs.forEach(input => { input.value = ''; });
    }
    editLabelAccountId = null;
}

async function submitEditLabel() {
    if (!editLabelAccountId) return;

    const button = document.getElementById('confirmEditLabel');
    if (button) {
        button.disabled = true;
        button.classList?.add('is-loading');
        button.setAttribute?.('aria-busy', 'true');
    }
    try {
        showToast(t('accounts.updatingLabel'), 'info');
        await apiCall('PATCH', `/admin/accounts/${editLabelAccountId}`, {});
        showToast(t('accounts.emailLabelUpdated'), 'success');
        closeEditLabelModal();
        await loadAccounts();
        await loadDashboard();
    } catch (error) {
        showToast(`${t('accounts.emailLabelUpdateFailed')}: ${error.message}`, 'error');
    } finally {
        if (button) {
            button.disabled = false;
            button.classList?.remove('is-loading');
            button.removeAttribute?.('aria-busy');
        }
    }
}

// ============================================================================
// Edit Proxy Modal
// ============================================================================

let editProxyAccountId = null;

function openEditProxyModal(accountId, maskedProxy) {
    editProxyAccountId = accountId;
    const modal = document.getElementById('editProxyModal');
    const current = document.getElementById('edit-proxy-current');
    const input = document.getElementById('edit-proxy-input');
    const clear = document.getElementById('edit-proxy-clear');
    if (current) {
        current.textContent = maskedProxy
            ? `${t('accounts.currentProxy')}: ${maskedProxy}`
            : t('accounts.noProxy');
    }
    if (input) input.value = '';
    if (clear) {
        clear.checked = false;
        clear.disabled = !maskedProxy;
    }
    if (modal) modal.classList.add('active');
    if (input) input.focus();
}

function closeEditProxyModal() {
    const modal = document.getElementById('editProxyModal');
    if (modal) {
        modal.classList.remove('active');
        const input = document.getElementById('edit-proxy-input');
        if (input) input.value = '';
        const clear = document.getElementById('edit-proxy-clear');
        if (clear) clear.checked = false;
    }
    editProxyAccountId = null;
}

async function submitEditProxy() {
    if (!editProxyAccountId) return;
    const input = document.getElementById('edit-proxy-input');
    const clear = document.getElementById('edit-proxy-clear');
    const clearing = !!clear?.checked;
    const proxy = clearing ? '' : (input?.value.trim() || '');
    if (!clearing && !proxy) {
        showToast(t('accounts.proxyNoChange'), 'info');
        return;
    }

    const button = document.getElementById('confirmEditProxy');
    if (button) {
        button.disabled = true;
        button.classList?.add('is-loading');
        button.setAttribute?.('aria-busy', 'true');
    }
    try {
        await apiCall('PATCH', `/admin/accounts/${editProxyAccountId}/proxy`, { proxy });
        showToast(t('accounts.proxyUpdated'), 'success');
        closeEditProxyModal();
        await loadAccounts();
        await loadDashboard();
    } catch (error) {
        showToast(`${t('accounts.proxyUpdateFailed')}: ${error.message}`, 'error');
    } finally {
        if (button) {
            button.disabled = false;
            button.classList?.remove('is-loading');
            button.removeAttribute?.('aria-busy');
        }
    }
}

// ============================================================================
// Playground
// ============================================================================

// 模型测试页自己的会话 id：后端用它把后续轮次续接到同一个 Gemini 网页会话上。
// 不传的话每一轮都会把完整 messages 拍平成 "Human:/Assistant:" 提示词重新开会话，
// Gemini 网页端看到的就是一整段对话记录，而不是原生多轮对话。
let _pgConversationId = `pg-${Date.now().toString(36)}-${Math.random().toString(36).slice(2, 10)}`;
let _pgMessages = [];
let _pgImages = [];  // 待发送的图片 [{dataUrl, name}]

// 与后端 app/utils/tools.py 对齐，用于生图等待态 UI
const _PG_IMAGE_INTENT_PATTERNS = [
    '画一', '画个', '画张', '画幅', '画副', '帮我画', '给我画', '画图', '画一张', '画一幅',
    '画个图', '画张图', '画幅图', '画一只', '画只', '画头', '画条',
    '生成图片', '生成一张图', '生成图像', '生成一幅', '生成一张照片', '生成张图', '生成个图',
    '生成海报', '生成插画', '生成一张海报',
    '做一张图', '做个图', '做张图', '做一张海报', '做个海报', '做张海报', '做一张照片',
    '设计一张海报', '设计海报', '设计一张图', '设计张海报', '设计个海报', '设计一幅',
    '画一张海报', '画张海报', '画个海报', '画海报',
    '绘制', '绘一', '画出', '出一张图', '出张图', 'p一张', 'p个图', '做幅',
    '一张海报', '张海报', '幅海报', '来张图', '来一张图', '来个图',
    'draw a', 'draw an', 'draw me', 'generate an image', 'generate a picture',
    'generate an picture', 'generate a poster', 'create an image', 'create a picture',
    'create a photo', 'create a poster', 'design a poster', 'make an image',
    'make a picture', 'make a poster', 'an image of', 'a picture of', 'a photo of',
    'a poster of', 'image of a', 'picture of a', 'poster of',
];
const _PG_IMG_NOUNS = ['图', '图片', '图像', '海报', '插画', '照片', '壁纸', 'logo', '头像', '封面',
    'image', 'picture', 'poster', 'photo', 'drawing', 'illustration', 'wallpaper', 'avatar'];
const _PG_IMG_VERBS = ['画', '生成', '绘', '做', '设计', '出', '整', '来', '搞', '弄', '制作', '帮我', '给我',
    '想要', '要', '想', '需要', '求', '来一', '来个', '来张',
    'draw', 'generate', 'create', 'make', 'design', 'render', 'want', 'need'];

function _pgIsImageGenerationIntent(text) {
    if (!text) return false;
    const low = text.toLowerCase();
    return _PG_IMAGE_INTENT_PATTERNS.some((p) => low.includes(p));
}

function _pgMaybeImageGenerationIntent(text) {
    if (!text) return false;
    if (_pgIsImageGenerationIntent(text)) return true;
    const low = text.toLowerCase();
    return _PG_IMG_NOUNS.some((n) => low.includes(n)) && _PG_IMG_VERBS.some((v) => low.includes(v));
}

function _pgShowGeneratingWait(aiMsg, aiBubble, chatContainer) {
    aiMsg.classList.add('pg-generating');
    aiBubble.setAttribute('role', 'status');
    aiBubble.setAttribute('aria-live', 'polite');
    aiBubble.setAttribute('aria-busy', 'true');
    aiBubble.innerHTML = `
        <span class="pg-wait-text">${escapeHtml(t('playground.generatingImage'))}</span>
        <span class="pg-wait-hint">${escapeHtml(t('playground.generatingHint'))}</span>
        <span class="pg-wait-pulse" aria-hidden="true"></span>
    `;
    chatContainer.scrollTop = chatContainer.scrollHeight;
}

function _pgClearGeneratingState(aiMsg, aiBubble) {
    aiMsg.classList.remove('pg-generating');
    aiBubble.removeAttribute('aria-busy');
    aiBubble.removeAttribute('aria-live');
    aiBubble.removeAttribute('role');
}

function _pgShowStillWorking(aiBubble) {
    const textEl = aiBubble.querySelector('.pg-wait-text');
    if (textEl) textEl.textContent = t('playground.stillWorking');
}

function _pgFormatPlaygroundError(error, status) {
    const raw = (error?.message || '').toLowerCase();
    const statusHint = status ? String(status) : '';
    if (raw.includes('network') || raw.includes('failed to fetch') ||
        raw.includes('520') || raw.includes('502') || raw.includes('504') ||
        statusHint === '520' || statusHint === '502' || statusHint === '504') {
        return t('playground.networkError');
    }
    if (error?.message) {
        return `${t('playground.requestFailed')}: ${error.message}`;
    }
    return `${t('playground.requestFailed')} (${status || 'unknown'})`;
}

// SSE 帧分类（纯函数，无 DOM 依赖，可被 node 直接跑）。
// 后端出错时发的是顶层 {"error":{message,type,code}} 帧（app/routers/openai.py::_err_chunk），
// 它没有 choices —— 旧代码只读 chunk.choices[0].delta，于是 503/529/500/400 全部被静默吃掉，
// 最后一律渲染成"无响应内容"，真实原因彻底丢失（issue #11）。
function _pgClassifyChunk(chunk) {
    if (chunk && typeof chunk === 'object' && chunk.error && typeof chunk.error === 'object') {
        return {
            kind: 'error',
            message: chunk.error.message == null ? '' : String(chunk.error.message),
            // responses/gemini/claude 路由的 error 帧没有 code，必须容忍 undefined/null
            code: chunk.error.code == null ? null : chunk.error.code,
            ...(chunk.error.reason ? { reason: chunk.error.reason } : {})
        };
    }
    const delta = chunk?.choices?.[0]?.delta;
    return {
        kind: 'delta',
        role: delta?.role || '',
        content: delta?.content || '',
        reasoning: delta?.reasoning_content || '',
        toolCalls: delta?.tool_calls || null
    };
}

// error 帧 → 给用户看的一行文本（纯函数）。
// message 是上游 str(exc) 原文，完全不可信：这里只做长度钳制与空白折叠，
// 转义由调用方用 textContent 承担（绝不进 innerHTML，更不能进 _pgRenderContent —— 后者会把
// 文本里的图片 URL 还原成 <img>）。
const _PG_ERR_MAX = 500;
function _pgFormatStreamError(err) {
    const raw = String(err?.message ?? '').replace(/\s+/g, ' ').trim();
    const msg = raw.length > _PG_ERR_MAX ? `${raw.slice(0, _PG_ERR_MAX)}…` : raw;
    const head = err?.code == null
        ? t('playground.gatewayError')
        : `${t('playground.gatewayError')} (${err.code})`;
    return msg ? `${head}: ${msg}` : head;
}

// 流收尾后决定气泡最终呈现（纯函数）。四种结果：
//   'error'         —— 出错且一个字都没流出来：整条替换成错误文本
//   'partial-error' —— 已经流出内容后才出错：保留已收到的内容，错误追加在末尾（绝不抹掉）
//   'empty'         —— 无内容也无错误：合法空响应（只有思考链 / 占位被过滤 / 上游 200 空体），
//                      沿用"无响应内容"，不伪造错误
//   'content'       —— 正常
function _pgStreamOutcome(content, streamError) {
    if (streamError) {
        return {
            mode: content ? 'partial-error' : 'error',
            content: content || '',
            errorText: _pgFormatStreamError(streamError)
        };
    }
    if (!content) return { mode: 'empty', content: '', errorText: '' };
    return { mode: 'content', content, errorText: '' };
}

// 上游错误文本一律走 textContent 构建 DOM，天然免疫注入；不用 innerHTML 模板串，
// 免得日后有人顺手把 message 挪进属性上下文（escapeHtml 不转义引号）。
function _pgErrorSpan(text) {
    const span = document.createElement('span');
    span.className = 'text-danger';
    span.textContent = text;
    return span;
}

function _pgSetSendBusy(busy) {
    const pgSend = document.getElementById('pg-send');
    if (!pgSend) return;
    pgSend.disabled = busy;
    pgSend.classList.toggle('is-loading', busy);
    if (busy) pgSend.setAttribute('aria-busy', 'true');
    else pgSend.removeAttribute('aria-busy');
}

// 模型测试页的思考档位：none / low / medium / high 原样发出；'default' = 不传档位参数（返回 null），
// 其余（含空值）回出厂默认档 low。
function _pgThinkingEffort(value) {
    const levels = ['none', 'low', 'medium', 'high'];
    const v = String(value ?? '').trim().toLowerCase();
    if (v === 'default') return null;
    return levels.includes(v) ? v : 'low';
}

// 模型测试页发给 /v1/chat/completions 的请求体。选了低 / 中 / 高时 reasoning_effort 显式带上：
// 服务端只有客户端明确要了思考才回传思考内容（按默认档替客户端开的思考不回传），
// 不带的话测试页就看不到思考过程，也和下拉框里选的档位对不上。
// 选「按默认档」时**不带** reasoning_effort：与普通不传参的客户端走同一条路，测出的就是
// 设置页「默认思考档位」（含 off）在生产上的真实速度，思考内容按规定不回传。
function _pgBuildChatRequest(model, messages, conversationId, thinkingLevel) {
    const body = {
        model,
        messages: [...messages],
        stream: true
    };
    if (conversationId) {
        body.conversation_id = conversationId;
    }
    const effort = _pgThinkingEffort(thinkingLevel);
    if (effort) {
        body.reasoning_effort = effort;
    }
    return body;
}

async function sendPlaygroundRequest() {
    const pgSend = document.getElementById('pg-send');
    if (pgSend?.disabled) return;

    const input = document.getElementById('pg-message');
    const draftText = input?.value ?? '';
    const message = draftText.trim();
    const model = document.getElementById('pg-model')?.value;
    const chatContainer = document.getElementById('pg-chat');
    if (!model) {
        showToast(t('playground.chooseModel'), 'warning');
        return;
    }

    if (!message && _pgImages.length === 0) {
        showToast(t('playground.emptyMessage'), 'warning');
        return;
    }

    const placeholder = chatContainer?.querySelector('.chat-placeholder');
    if (placeholder) placeholder.remove();

    const isImageGen = _pgMaybeImageGenerationIntent(message);

    // 组装多模态 content：有图片时用数组格式，纯文本保持字符串
    let userContent;
    if (_pgImages.length > 0) {
        userContent = [];
        if (message) userContent.push({ type: 'text', text: message });
        for (const img of _pgImages) {
            userContent.push({ type: 'image_url', image_url: { url: img.dataUrl } });
        }
    } else {
        userContent = message;
    }
    _pgMessages.push({ role: 'user', content: userContent });

    const imgHtml = _pgImages.map(img => `<img src="${img.dataUrl}" class="chat-img" alt="${escapeHtml(img.name)}">`).join('');
    const userMsg = document.createElement('div');
    userMsg.className = 'chat-message user';
    userMsg.innerHTML = `
        <div class="chat-avatar"><i class="fas fa-user"></i></div>
        <div class="chat-bubble">${escapeHtml(message)}${imgHtml}</div>
    `;
    chatContainer.appendChild(userMsg);

    const aiMsg = document.createElement('div');
    aiMsg.className = 'chat-message assistant';
    aiMsg.innerHTML = `
        <div class="chat-avatar"><i class="fas fa-microchip"></i></div>
        <div class="chat-content"><div class="chat-bubble"><span class="typing-cursor"></span></div></div>
    `;
    chatContainer.appendChild(aiMsg);
    const aiBubble = aiMsg.querySelector('.chat-bubble');
    chatContainer.scrollTop = chatContainer.scrollHeight;

    if (isImageGen) {
        _pgShowGeneratingWait(aiMsg, aiBubble, chatContainer);
    }

    const conversationId = _pgConversationId;
    const draftImages = _pgImages;
    input.value = '';
    _pgImages = [];
    // Restore only a confirmed pre-submit rejection. Keep later edits and
    // attachments together, and never carry a draft into a new conversation.
    let edited = false;
    const markEdited = () => { edited = true; };
    input.addEventListener?.('input', markEdited, { once: true });
    const preSubmitError = (status, code) => {
        let key;
        if (status === 422 && code === 'model_unavailable') key = 'playground.modelUnavailable';
        else if (status === 422 && code === 'thinking_level_unavailable') key = 'playground.thinkingLevelUnavailable';
        else if (status === 504 && code === 'browser_not_ready') key = 'playground.browserNotReady';
        else return '';
        if (!edited && !input.value && !_pgImages.length && conversationId === _pgConversationId) {
            input.value = draftText;
            _pgImages = draftImages;
            _renderPgImagePreview();
        }
        return t(key).replace('{model}', () => model);
    };
    _renderPgImagePreview();
    _pgSetSendBusy(true);

    const token = localStorage.getItem('gemini2api_token');
    const thinkingLevel = document.getElementById('pg-thinking-level')?.value;
    const reqBody = _pgBuildChatRequest(
        model, _pgMessages, _pgConversationId,
        thinkingLevel
    );

    const formatPgDuration = (ms) => (
        ms >= 1000 ? `${(ms / 1000).toFixed(1)}s` : `${Math.round(Math.max(0, ms))}ms`
    );
    const isNoThinking = _pgThinkingEffort(thinkingLevel) === 'none';
    const t0 = performance.now();
    let firstVisibleAt = null;
    let firstTextAt = null;
    let hadReasoning = false;
    let lastContent = '';
    let waitTimerId = null;

    const stopWaitTimer = () => {
        if (waitTimerId !== null) {
            clearInterval(waitTimerId);
            waitTimerId = null;
        }
    };

    if (!isImageGen) {
        const waitKey = isNoThinking ? 'playground.waitingReply' : 'playground.thinkingWait';
        const waitSpan = document.createElement('span');
        waitSpan.className = 'pg-wait-timer';
        const cursorSpan = document.createElement('span');
        cursorSpan.className = 'typing-cursor';
        let lastSec = -1;
        const updateWaitText = () => {
            const sec = Math.floor(Math.max(0, (performance.now() - t0) / 1000));
            if (sec === lastSec) return;
            lastSec = sec;
            waitSpan.textContent = t(waitKey).replace('{sec}', () => String(sec));
        };
        updateWaitText();
        aiBubble.textContent = '';
        aiBubble.appendChild(waitSpan);
        aiBubble.appendChild(cursorSpan);
        waitTimerId = setInterval(() => {
            if (!waitSpan.isConnected) {
                stopWaitTimer();
                return;
            }
            updateWaitText();
        }, 250);
    }

    aiMsg._pgTiming = {
        onReasoning() {
            hadReasoning = true;
            if (firstVisibleAt === null) {
                firstVisibleAt = performance.now();
            }
        },
        onText(curContent) {
            const now = performance.now();
            if (firstVisibleAt === null) firstVisibleAt = now;
            if (firstTextAt === null) {
                firstTextAt = now;
                stopWaitTimer();
            }
            if (curContent) lastContent = curContent;
        },
        stopTimer: stopWaitTimer,
        renderMetrics() {
            stopWaitTimer();
            if (aiMsg.isConnected === false) return;
            const tEnd = performance.now();
            const parts = [];
            if (!isImageGen && (hadReasoning || !isNoThinking) && firstTextAt !== null) {
                parts.push(t('playground.metrics.thinking').replace('{time}', () => formatPgDuration(firstTextAt - t0)));
            }
            if (firstVisibleAt !== null) {
                parts.push(t('playground.metrics.ttft').replace('{time}', () => formatPgDuration(firstVisibleAt - t0)));
            }
            if (firstTextAt !== null) {
                const genSec = (tEnd - firstTextAt) / 1000;
                if (genSec >= 0.05 && lastContent) {
                    const chars = Array.from(lastContent).length;
                    if (chars > 0) {
                        const rate = (chars / genSec).toFixed(1);
                        parts.push(t('playground.metrics.speed').replace('{rate}', () => rate));
                    }
                }
            }
            parts.push(t('playground.metrics.total').replace('{time}', () => formatPgDuration(tEnd - t0)));

            const metricsEl = document.createElement('div');
            metricsEl.className = 'pg-metrics';
            metricsEl.title = t('playground.metrics.tooltip');
            metricsEl.textContent = parts.join(' · ');
            aiBubble.parentNode?.appendChild(metricsEl);
            if (chatContainer) chatContainer.scrollTop = chatContainer.scrollHeight;
        }
    };

    try {
        const resp = await fetch('/admin/playground/chat/completions', {
            method: 'POST',
            headers: {
                'Content-Type': 'application/json',
                'Authorization': `Bearer ${token}`
            },
            body: JSON.stringify(reqBody)
        });

        if (conversationId !== _pgConversationId) {
            await resp.body?.cancel();
            return;
        }
        if (!resp.ok) {
            const err = await resp.json().catch(() => null);
            if (conversationId !== _pgConversationId) return;
            _pgMessages.pop();
            const msg = preSubmitError(resp.status, err?.error?.code) || err?.error?.message
                || _pgFormatPlaygroundError(null, resp.status);
            _pgClearGeneratingState(aiMsg, aiBubble);
            aiBubble.innerHTML = `<span class="text-danger">${escapeHtml(msg)}</span>`;
            return;
        }

        const reader = resp.body.getReader();
        const decoder = new TextDecoder();
        let buffer = '';
        let content = '';
        let gotContent = false;
        let streamError = null;
        let reasoningBody = null;
        const ensureReasoningBlock = () => {
            aiMsg._pgTiming?.onReasoning();
            if (reasoningBody) return reasoningBody;
            const det = document.createElement('details');
            det.className = 'pg-reasoning';
            det.open = true;
            const summary = document.createElement('summary');
            summary.textContent = t('playground.reasoningTitle');
            const body = document.createElement('div');
            body.className = 'pg-reasoning-body';
            det.appendChild(summary);
            det.appendChild(body);
            aiBubble.parentNode.insertBefore(det, aiBubble);   // .chat-content column: reasoning ABOVE the answer bubble
            reasoningBody = body;
            return reasoningBody;
        };

        while (true) {
            const { done, value } = await reader.read();
            if (conversationId !== _pgConversationId) {
                await reader.cancel();
                return;
            }
            if (done) break;

            buffer += decoder.decode(value, { stream: true });
            const lines = buffer.split('\n');
            buffer = lines.pop();

            for (const rawLine of lines) {
                const line = rawLine.replace(/\r$/, '');
                if (line.startsWith(':')) {
                    if (isImageGen && !gotContent) _pgShowStillWorking(aiBubble);
                    continue;
                }
                if (!line.startsWith('data: ')) continue;
                const data = line.slice(6).trim();
                if (data === '[DONE]') break;
                try {
                    const chunk = JSON.parse(data);
                    const info = _pgClassifyChunk(chunk);
                    if (info.kind === 'error') {
                        // 记下来，但不中断循环：错误帧后面紧跟 [DONE]，收尾时统一渲染，
                        // 这样已经流出的内容也能原样保住。
                        streamError = info;
                        continue;
                    }
                    if (info.role && !info.content && isImageGen && !gotContent) {
                        _pgShowStillWorking(aiBubble);
                        continue;
                    }
                    const piece = info.content;
                    if (piece) {
                        gotContent = true;
                        _pgClearGeneratingState(aiMsg, aiBubble);
                        content += piece;
                        aiBubble.textContent = content;
                        aiMsg._pgTiming?.onText(content);
                        chatContainer.scrollTop = chatContainer.scrollHeight;
                    }
                    const rPiece = info.reasoning;
                    if (rPiece) {
                        const rb = ensureReasoningBlock();
                        rb.textContent += rPiece;
                        chatContainer.scrollTop = chatContainer.scrollHeight;
                    }
                } catch {}
            }
        }

        if (!content && !reasoningBody && streamError) {
            const explanation = preSubmitError(streamError.code, streamError.reason);
            if (explanation) streamError.message = explanation;
        }
        const outcome = _pgStreamOutcome(content, streamError);
        _pgClearGeneratingState(aiMsg, aiBubble);
        if (outcome.mode === 'error') {
            // 一个字都没收到：这一轮没有助手回复，把用户消息弹回去（与 !resp.ok / catch 分支一致），
            // 否则下一轮会重复发送一条没有应答的孤儿消息。
            _pgMessages.pop();
            aiBubble.textContent = '';
            aiBubble.appendChild(_pgErrorSpan(outcome.errorText));
        } else if (outcome.mode === 'partial-error') {
            // 已收到的内容照常渲染，错误只做追加 —— 绝不把用户已经看到的正文抹掉
            aiBubble.innerHTML = _pgRenderContent(outcome.content);
            aiBubble.appendChild(document.createElement('br'));
            aiBubble.appendChild(_pgErrorSpan(outcome.errorText));
            chatContainer.scrollTop = chatContainer.scrollHeight;
            _pgMessages.push({ role: 'assistant', content: outcome.content });
        } else if (outcome.mode === 'empty') {
            aiBubble.textContent = t('playground.noContent');
        } else {
            aiBubble.innerHTML = _pgRenderContent(outcome.content);
            chatContainer.scrollTop = chatContainer.scrollHeight;
            _pgMessages.push({ role: 'assistant', content: outcome.content });
        }
    } catch (error) {
        if (conversationId !== _pgConversationId) return;
        _pgMessages.pop();
        _pgClearGeneratingState(aiMsg, aiBubble);
        aiBubble.innerHTML = `<span class="text-danger">${escapeHtml(_pgFormatPlaygroundError(error))}</span>`;
    } finally {
        input.removeEventListener?.('input', markEdited);
        aiMsg._pgTiming?.stopTimer();
        aiMsg._pgTiming?.renderMetrics();
        _pgSetSendBusy(false);
    }
}

function escapeHtml(text) {
    const div = document.createElement('div');
    div.textContent = text == null ? '' : text;
    return div.innerHTML;
}

// 双引号属性上下文专用转义：escapeHtml(textContent 实现) 不转义 ASCII 双引号，
// 直接拼入 src="..."/alt="..." 仍可被 `"` 逸出注入事件属性，故额外转义双引号。
function escapeAttr(text) {
    return escapeHtml(text).replace(/"/g, '&quot;');
}

// 把 AI 回复渲染成 HTML：markdown 图片 ![](url)、裸图片 URL/data URI → <img>，其余文本转义
function _pgRenderContent(text) {
    if (!text) return '';
    const imgs = [];
    let s = text;
    // 1) markdown 图片 ![alt](url)
    s = s.replace(/!\[[^\]]*\]\((data:image\/[^)]+|https?:\/\/[^)\s]+)\)/g, (m, url) => {
        const i = imgs.push(url) - 1;
        return ` IMG${i} `;
    });
    // 2) 裸的 data:image 或 /images/ 图片 URL
    s = s.replace(/(data:image\/[A-Za-z0-9.+-]+;base64,[A-Za-z0-9+/=]+)/g, (m, url) => {
        const i = imgs.push(url) - 1;
        return ` IMG${i} `;
    });
    s = s.replace(/(https?:\/\/[^\s)]+\/images\/[^\s)]+\.(?:png|jpg|jpeg|webp|gif))/gi, (m, url) => {
        const i = imgs.push(url) - 1;
        return ` IMG${i} `;
    });
    // 转义剩余文本，再把占位符还原成 <img>
    let html = escapeHtml(s);
    imgs.forEach((url, i) => {
        // 安全：url 来自模型输出（不可信），且捕获正则允许出现双引号，直接拼进 src="..."
        // 会被 `"` 逸出注入 onerror 等事件属性。仅允许 http(s)/data:image 协议，
        // 并用 escapeAttr 转义属性值，杜绝属性逸出型 XSS。
        const safeUrl = /^(https?:|data:image\/)/i.test(url) ? escapeAttr(url) : '';
        html = html.replace(` IMG${i} `,
            `<img src="${safeUrl}" class="chat-img" alt="generated image">`);
    });
    return html;
}

function clearPlayground() {
    const chatContainer = document.getElementById('pg-chat');
    if (chatContainer) {
        chatContainer.innerHTML = `<div class="chat-placeholder"><i class="fas fa-comment-dots"></i><p>${escapeHtml(t('playground.startChat'))}</p></div>`;
    }
    const message = document.getElementById('pg-message');
    if (message) message.value = '';
    // A fresh id forces the worker to open a brand-new Gemini chat instead of
    // reusing the previous conversation page.
    _pgConversationId = `pg-${Date.now().toString(36)}-${Math.random().toString(36).slice(2, 10)}`;
    _pgMessages = [];
    _pgImages = [];
    _renderPgImagePreview();
}

function _renderPgImagePreview() {
    const box = document.getElementById('pg-image-preview');
    if (!box) return;
    box.innerHTML = _pgImages.map((img, i) =>
        `<span class="pg-img-thumb"><img src="${img.dataUrl}" alt="${escapeHtml(img.name)}"><button type="button" class="pg-img-del" data-idx="${i}">&times;</button></span>`
    ).join('');
    box.querySelectorAll('.pg-img-del').forEach(btn => {
        btn.addEventListener('click', () => {
            _pgImages.splice(parseInt(btn.dataset.idx), 1);
            _renderPgImagePreview();
        });
    });
}

function _handlePgImageSelect(files) {
    for (const file of files) {
        if (!file.type.startsWith('image/')) continue;
        const reader = new FileReader();
        reader.onload = (e) => {
            _pgImages.push({ dataUrl: e.target.result, name: file.name });
            _renderPgImagePreview();
        };
        reader.readAsDataURL(file);
    }
}

// ============================================================================
// Utilities
// ====================================================================================

function setText(id, text) {
    const el = document.getElementById(id);
    if (el) el.textContent = text;
}

async function copyModel(model) {
    const ok = await copyToClipboard(model);
    showToast(ok ? `已复制: ${model}` : '复制失败', ok ? 'success' : 'error');
}

// ============================================================================
// Update Check
// ============================================================================

let updateInfo = null;

async function checkForUpdate() {
    try {
        const data = await apiCall('GET', '/admin/check-update');
        updateInfo = data;
        updateCheckButton(data);
    } catch (error) {
        console.error('检查更新失败:', error);
    }
}

function updateCheckButton(data) {
    const btn = document.getElementById('checkUpdateBtn');
    if (!btn) return;

    const text = btn.querySelector('span');

    if (data.has_update) {
        btn.classList.remove('btn-outline');
        btn.classList.add('btn-success');
        if (text) text.textContent = t('dashboard.updateAvailable') + ' v' + data.latest;
    } else {
        if (text) text.textContent = t('dashboard.upToDate');
    }
}

async function handleCheckUpdate() {
    const btn = document.getElementById('checkUpdateBtn');
    if (!btn) return;

    if (updateInfo && updateInfo.has_update) {
        const updateCmd = './deploy.sh';

        const overlay = document.createElement('div');
        overlay.className = 'modal-overlay active';
        overlay.style.bottom = '0';
        overlay.innerHTML = `
            <div style="background:var(--bg-primary);border-radius:var(--radius-xl,16px);width:90%;max-width:460px;box-shadow:0 20px 60px rgba(0,0,0,0.3);animation:modalIn 0.2s ease">
                <div style="padding:1.5rem 2rem;text-align:center">
                    <div style="width:56px;height:56px;border-radius:50%;background:var(--primary-color)15;display:inline-flex;align-items:center;justify-content:center;margin-bottom:1rem">
                        <i class="fas fa-cloud-download-alt" style="font-size:1.5rem;color:var(--primary-color)"></i>
                    </div>
                    <h3 style="margin:0 0 0.5rem;font-size:1.125rem;color:var(--text-primary)">${t('confirm.update.title')} v${escapeHtml(String(updateInfo.latest ?? ''))}</h3>
                    <p style="margin:0.75rem 0 0.5rem;color:var(--text-secondary);font-size:0.85rem">${t('confirm.update.message')}</p>
                    <div style="display:flex;align-items:center;background:var(--bg-tertiary);border-radius:var(--radius-lg,10px);padding:0.6rem 1rem;margin:0.5rem 0;border:1px solid var(--border-color)">
                        <code style="flex:1;font-size:0.8rem;color:var(--text-primary);font-family:monospace;word-break:break-all">${updateCmd}</code>
                        <button class="update-copy-btn" style="flex-shrink:0;margin-left:0.5rem;background:none;border:none;color:var(--text-secondary);cursor:pointer;padding:0.25rem;border-radius:4px;transition:all 0.2s" title="${t('toast.copied')}">
                            <i class="fas fa-copy" style="font-size:0.9rem"></i>
                        </button>
                    </div>
                </div>
                <div style="display:flex;gap:0.75rem;padding:0 2rem 1.5rem;justify-content:center">
                    <button class="update-close-btn" style="flex:1;padding:0.625rem 1.25rem;border-radius:var(--radius-lg,10px);border:1px solid var(--border-color);background:var(--bg-tertiary);color:var(--text-primary);cursor:pointer;font-size:0.875rem;font-weight:500;transition:all 0.2s">${t('confirm.cancel')}</button>
                </div>
            </div>
        `;

        const close = () => {
            overlay.style.opacity = '0';
            setTimeout(() => overlay.remove(), 200);
        };

        overlay.querySelector('.update-copy-btn').onclick = async () => {
            try {
                await navigator.clipboard.writeText(updateCmd);
            } catch (e) {
                const ta = document.createElement('textarea');
                ta.value = updateCmd;
                document.body.appendChild(ta);
                ta.select();
                document.execCommand('copy');
                document.body.removeChild(ta);
            }
            const icon = overlay.querySelector('.update-copy-btn i');
            icon.className = 'fas fa-check';
            setTimeout(() => { icon.className = 'fas fa-copy'; }, 1500);
            showToast(t('toast.copied'), 'success');
        };

        overlay.querySelector('.update-close-btn').onclick = close;
        overlay.addEventListener('click', (e) => { if (e.target === overlay) close(); });

        document.body.appendChild(overlay);
    } else {
        // Check for update
        btn.disabled = true;
        await checkForUpdate();
        btn.disabled = false;
    }
}

// ============================================================================
// Event Listeners
// ============================================================================

function initEventListeners() {
    // Add account button
    const addAccountBtn = document.getElementById('addAccountBtn');
    if (addAccountBtn) {
        addAccountBtn.addEventListener('click', openAddAccountModal);
    }

    // Confirm add account
    const confirmBtn = document.getElementById('confirmAddAccount');
    if (confirmBtn) {
        confirmBtn.addEventListener('click', startBatchLogin);
    }

    // Optional interactive login (accounts without a stored password / TOTP)
    const manualLoginBtn = document.getElementById('startManualLogin');
    if (manualLoginBtn) {
        manualLoginBtn.addEventListener('click', startLoginSession);
    }

    // Add account modal close buttons
    const addModal = document.getElementById('addAccountModal');
    if (addModal) {
        addModal.querySelectorAll('.modal-close, .modal-cancel').forEach(btn => {
            btn.addEventListener('click', closeAddAccountModal);
        });
        addModal.addEventListener('click', (e) => {
            if (e.target === addModal) closeAddAccountModal();
        });
    }

    // Interactive browser login viewer
    const loginModal = document.getElementById('loginSessionModal');
    if (loginModal) {
        loginModal.querySelectorAll('.modal-close').forEach(btn => {
            btn.addEventListener('click', cancelLoginSession);
        });
        loginModal.addEventListener('click', (e) => {
            if (e.target === loginModal) cancelLoginSession();
        });
    }
    document.getElementById('cancelLoginSessionBtn')?.addEventListener('click', cancelLoginSession);

    // Update cookie modal
    const updateModal = document.getElementById('updateCookieModal');
    if (updateModal) {
        updateModal.querySelectorAll('.modal-close, .modal-cancel').forEach(btn => {
            btn.addEventListener('click', closeUpdateCookieModal);
        });
        updateModal.addEventListener('click', (e) => {
            if (e.target === updateModal) closeUpdateCookieModal();
        });
        const confirmUpdateBtn = document.getElementById('confirmUpdateCookie');
        if (confirmUpdateBtn) {
            confirmUpdateBtn.addEventListener('click', submitUpdateCookie);
        }
    }

    // Edit label modal
    const editLabelModal = document.getElementById('editLabelModal');
    if (editLabelModal) {
        editLabelModal.querySelectorAll('.modal-close, .modal-cancel').forEach(btn => {
            btn.addEventListener('click', closeEditLabelModal);
        });
        editLabelModal.addEventListener('click', (e) => {
            if (e.target === editLabelModal) closeEditLabelModal();
        });
        const confirmEditLabelBtn = document.getElementById('confirmEditLabel');
        if (confirmEditLabelBtn) {
            confirmEditLabelBtn.addEventListener('click', submitEditLabel);
        }
        const editLabelInput = document.getElementById('edit-label-input');
        if (editLabelInput) {
            editLabelInput.addEventListener('keydown', (e) => {
                if (e.key === 'Enter') {
                    e.preventDefault();
                    submitEditLabel();
                } else if (e.key === 'Escape') {
                    e.preventDefault();
                    closeEditLabelModal();
                }
            });
        }
    }

    // Edit proxy modal
    const editProxyModal = document.getElementById('editProxyModal');
    if (editProxyModal) {
        editProxyModal.querySelectorAll('.modal-close, .modal-cancel').forEach(btn => {
            btn.addEventListener('click', closeEditProxyModal);
        });
        editProxyModal.addEventListener('click', (e) => {
            if (e.target === editProxyModal) closeEditProxyModal();
        });
        const confirmEditProxyBtn = document.getElementById('confirmEditProxy');
        if (confirmEditProxyBtn) {
            confirmEditProxyBtn.addEventListener('click', submitEditProxy);
        }
        const editProxyInput = document.getElementById('edit-proxy-input');
        const editProxyClear = document.getElementById('edit-proxy-clear');
        if (editProxyInput && editProxyClear) {
            editProxyInput.addEventListener('input', () => {
                if (editProxyInput.value.trim()) editProxyClear.checked = false;
            });
            editProxyClear.addEventListener('change', () => {
                if (editProxyClear.checked) editProxyInput.value = '';
            });
        }
        if (editProxyInput) {
            editProxyInput.addEventListener('keydown', (e) => {
                if (e.key === 'Enter') {
                    e.preventDefault();
                    submitEditProxy();
                } else if (e.key === 'Escape') {
                    e.preventDefault();
                    closeEditProxyModal();
                }
            });
        }
    }

    // Playground send
    const pgSend = document.getElementById('pg-send');
    if (pgSend) {
        pgSend.addEventListener('click', sendPlaygroundRequest);
    }

    // Playground textarea: Enter to send, Shift+Enter for newline
    const pgMessage = document.getElementById('pg-message');
    if (pgMessage) {
        pgMessage.addEventListener('keydown', (e) => {
            if (e.key === 'Enter' && !e.shiftKey) {
                e.preventDefault();
                sendPlaygroundRequest();
            }
        });
    }

    // Playground clear
    const pgClear = document.getElementById('pg-clear-btn');
    if (pgClear) {
        pgClear.addEventListener('click', clearPlayground);
    }

    // Playground image upload
    const pgImageBtn = document.getElementById('pg-image-btn');
    const pgImageInput = document.getElementById('pg-image-input');
    if (pgImageBtn && pgImageInput) {
        pgImageBtn.addEventListener('click', () => pgImageInput.click());
        pgImageInput.addEventListener('change', (e) => {
            _handlePgImageSelect(e.target.files);
            e.target.value = '';
        });
    }

    // Restart
    const restartBtn = document.getElementById('restartBtn');
    if (restartBtn) {
        restartBtn.addEventListener('click', async () => {
            const confirmed = await showConfirm({
                title: t('confirm.restart.title'),
                message: t('confirm.restart.message'),
                confirmText: t('confirm.restart.btn'),
                cancelText: t('confirm.cancel'),
                type: 'warning'
            });
            if (!confirmed) return;
            restartBtn.classList.add('restarting');
            showToast(t('toast.restarting'), 'success');
            try {
                await apiCall('POST', '/admin/restart');
            } catch (e) {}
            setTimeout(() => {
                const check = setInterval(async () => {
                    try {
                        const resp = await fetch('/health');
                        if (resp.ok) {
                            clearInterval(check);
                            window.location.reload();
                        }
                    } catch (e) {}
                }, 1500);
                setTimeout(() => {
                    clearInterval(check);
                    window.location.reload();
                }, 15000);
            }, 2000);
        });
    }

    // Logout
    const logoutBtn = document.getElementById('logoutBtn');
    if (logoutBtn) {
        logoutBtn.addEventListener('click', async () => {
            const confirmed = await showConfirm({
                title: t('confirm.logout.title'),
                message: t('confirm.logout.message'),
                confirmText: t('confirm.logout.btn'),
                cancelText: t('confirm.cancel'),
                type: 'info'
            });
            if (confirmed) logout();
        });
    }

    // Refresh account status
    const refreshBtn = document.getElementById('refreshAccountStatusBtn');
    if (refreshBtn) {
        refreshBtn.addEventListener('click', loadDashboard);
    }

    // Mobile menu toggle
    const mobileToggle = document.getElementById('mobileMenuToggle');
    if (mobileToggle) {
        mobileToggle.addEventListener('click', () => {
            const controls = document.getElementById('headerControls');
            if (!controls) return;
            const open = controls.classList.toggle('show');
            mobileToggle.setAttribute('aria-expanded', open ? 'true' : 'false');
        });
    }
}

// ============================================================================
// Initialization
// ============================================================================

async function initApp() {
    if (isAppInitialized) return;
    isAppInitialized = true;

    initElements();
    initThemeSwitcher();
    initI18n();
    initLanguageSwitcher();
    initNavigation();
    initEventListeners();
    initLogs();
    initUsageStats();
    initSettings();
    initAccessKeys();

    console.log('Gemini2API 管理控制台已加载');
}

// Expose functions for onclick handlers
window.app = {
    checkAccount,
    removeAccount,
    openAddAccountModal,
    closeAddAccountModal,
    openUpdateCookieModal,
    closeUpdateCookieModal,
    openEditLabelModal,
    closeEditLabelModal,
    sendPlaygroundRequest,
    clearPlayground,
    copyModel,
    reloadCurrentSection() {
        const activeSection = document.querySelector('.section.active');
        if (activeSection) {
            loadSectionData(activeSection.id);
        }
    }
};

// Wait for components to load, then initialize
window.addEventListener('componentsLoaded', async () => {
    const authSuccess = await initAuth();
    if (authSuccess) {
        await initApp();
    }
});

// Fallback: if components are already in DOM (static HTML)
document.addEventListener('DOMContentLoaded', () => {
    setTimeout(async () => {
        if (!isAppInitialized) {
            const sidebar = document.querySelector('.sidebar');
            if (sidebar) {
                const authSuccess = await initAuth();
                if (authSuccess) await initApp();
            }
        }
    }, 500);
});
