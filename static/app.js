/**
 * Smart Ease Subscription & Revenue Manager
 * Desktop Frontend Controller
 */

// Direct Online Cloud Connection (NO local server needed)
// Our own domain (some mobile networks can't look up onrender.com); the Render address works too.
const PROD_API_BASE = 'https://api.easecreativesuite.com';
// Served by the server itself (either address) -> same origin. Opened elsewhere -> talk to production
// (set localStorage 'se_api_same_origin' = '1' to test against a locally running server).
let _sameOriginApi = false;
try { _sameOriginApi = localStorage.getItem('se_api_same_origin') === '1'; } catch (_) {}
const _onServer = window.location.hostname.includes('onrender.com') || window.location.hostname === 'api.easecreativesuite.com';
const API_BASE = (_onServer || _sameOriginApi) ? '' : PROD_API_BASE;

const _nativeFetch = window.fetch;
const ADMIN_TOKEN_KEY = 'se_admin_token';

function getAdminToken() {
  try { return localStorage.getItem(ADMIN_TOKEN_KEY); } catch (_) { return null; }
}

// Returning from "Continue with Google": the server puts the session token (or an error) in the URL fragment.
let _googleAdminError = '';
(function takeGoogleAdminResult() {
  const params = new URLSearchParams(window.location.hash.slice(1));
  const token = params.get('admin_token');
  _googleAdminError = params.get('admin_error') || '';
  if (token) { try { localStorage.setItem(ADMIN_TOKEN_KEY, token); } catch (_) {} }
  window._gmailResult = { connected: params.get('gmail_connected'), error: params.get('gmail_error') };
  if (token || _googleAdminError || window._gmailResult.connected || window._gmailResult.error) {
    history.replaceState(null, '', window.location.pathname + window.location.search);
  }
})();

// All /api/ calls go to the server with the admin's session token; 401/403 opens the sign-in form.
window.fetch = async function(url, options = {}) {
  if (typeof url !== 'string' || !url.startsWith('/api/')) {
    return _nativeFetch(url, options);
  }
  const token = getAdminToken();
  if (token) {
    options = { ...options, headers: { ...(options.headers || {}), Authorization: `Bearer ${token}` } };
  }
  const res = await _nativeFetch(API_BASE + url, options);
  if (res.status === 401 || res.status === 403) {
    showAdminLogin(_googleAdminError || (res.status === 403 ? 'This account is not an administrator.' : ''));
  }
  return res;
};

function showAdminLogin(message) {
  if (document.getElementById('adminLoginOverlay')) return;
  const overlay = document.createElement('div');
  overlay.id = 'adminLoginOverlay';
  overlay.style.cssText = 'position:fixed;inset:0;z-index:10000;background:rgba(15,23,42,0.92);display:flex;align-items:center;justify-content:center;padding:16px;';
  overlay.innerHTML = `
    <form id="adminLoginForm" style="background:#0f172a;border:1px solid #334155;border-radius:12px;padding:24px;width:100%;max-width:360px;color:#e2e8f0;font-family:inherit;display:flex;flex-direction:column;gap:12px;">
      <h2 style="margin:0;font-size:18px;">Admin sign in</h2>
      
      <a href="${API_BASE}/api/v1/auth/google/admin-start?back=${encodeURIComponent(API_BASE || location.origin)}" style="display:flex;align-items:center;justify-content:center;gap:10px;padding:10px;border-radius:8px;background:#fff;color:#1f1f1f;font-weight:700;text-decoration:none;">
        <svg width="18" height="18" viewBox="0 0 48 48" aria-hidden="true"><path fill="#EA4335" d="M24 9.5c3.5 0 6.6 1.2 9 3.6l6.7-6.7C35.6 2.4 30.2 0 24 0 14.6 0 6.6 5.4 2.7 13.3l7.8 6C12.4 13.6 17.7 9.5 24 9.5z"/><path fill="#4285F4" d="M46.5 24.5c0-1.6-.1-3.1-.4-4.5H24v9h12.7c-.6 3-2.3 5.5-4.8 7.2l7.5 5.8c4.4-4.1 7.1-10.1 7.1-17.5z"/><path fill="#FBBC05" d="M10.5 28.7c-.5-1.4-.8-3-.8-4.7s.3-3.3.8-4.7l-7.8-6C1 16.6 0 20.2 0 24s1 7.4 2.7 10.7l7.8-6z"/><path fill="#34A853" d="M24 48c6.5 0 11.9-2.1 15.9-5.8l-7.5-5.8c-2.1 1.4-4.9 2.3-8.4 2.3-6.3 0-11.6-4.1-13.5-9.8l-7.8 6C6.6 42.6 14.6 48 24 48z"/></svg>
        Continue with Google
      </a>
      <p style="margin:0;font-size:12px;color:#64748b;text-align:center;">or</p>
      <input id="adminLoginEmail" type="email" placeholder="Email" autocomplete="username" required style="padding:10px;border-radius:8px;border:1px solid #334155;background:#020617;color:#fff;">
      <input id="adminLoginPassword" type="password" placeholder="Password" autocomplete="current-password" required style="padding:10px;border-radius:8px;border:1px solid #334155;background:#020617;color:#fff;">
      <div id="adminLoginError" style="font-size:13px;color:#fca5a5;${message ? '' : 'display:none;'}">${message || ''}</div>
      <button type="submit" style="padding:10px;border:none;border-radius:8px;background:#0284c7;color:#fff;font-weight:700;cursor:pointer;">Sign in</button>
    </form>`;
  document.body.appendChild(overlay);

  overlay.querySelector('#adminLoginForm').addEventListener('submit', async (e) => {
    e.preventDefault();
    const errBox = overlay.querySelector('#adminLoginError');
    errBox.style.display = 'none';
    try {
      const res = await _nativeFetch(API_BASE + '/api/v1/auth/login', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          email: overlay.querySelector('#adminLoginEmail').value.trim(),
          password: overlay.querySelector('#adminLoginPassword').value,
          product: 'Subscription Manager Admin'
        })
      });
      const data = await res.json().catch(() => ({}));
      if (!res.ok || !data.success || !data.token) {
        throw new Error(data.error || data.detail || 'Sign in failed.');
      }
      try { localStorage.setItem(ADMIN_TOKEN_KEY, data.token); } catch (_) {}
      window.location.reload();
    } catch (err) {
      errBox.textContent = err.message;
      errBox.style.display = 'block';
    }
  });
}

// Installable app: register the service worker (served from /static/, so it covers the console only).
if ('serviceWorker' in navigator && window.location.protocol === 'https:') {
  window.addEventListener('load', () => {
    navigator.serviceWorker.register('/static/sw.js', { scope: '/static/' }).catch(() => {});
  });
}

async function adminSignOut() {
  try { await fetch('/api/v1/auth/logout', { method: 'POST' }); } catch (_) {}
  try { localStorage.removeItem(ADMIN_TOKEN_KEY); } catch (_) {}
  window.location.reload();
}
window.adminSignOut = adminSignOut;

// Application State
const state = {
  currentTab: 'dashboard',
  chartYear: new Date().getFullYear(),
  chartMonth: new Date().getMonth() + 1,
  dailyDate: new Date().toISOString().split('T')[0],
  monthlyMonth: new Date().toISOString().substring(0, 7),
  users: [],         // Customers tab (after search)
  allUsers: [],      // everyone, for the Dashboard
  txns: [],          // all payments, for the Dashboard
  logins: [],        // recent sign-ins
  detailUser: null,  // customer open in the customer window
  packages: [],
  subscriptions: [],
  transactions: []
};

// DOM Ready
document.addEventListener('DOMContentLoaded', () => {
  initNavigation();
  initModals();
  initDashboard();
  initUsers();
  initPackages();
  initSubscriptions();
  initRevenue();

  // Initial Data Load
  loadDashboardData();
  loadGmailStatus();
  loadReleaseMailStatus();
  if (window._gmailResult.connected || window._gmailResult.error) switchTab('settings');
  if (window._gmailResult.connected) showToast(`Gmail connected: ${escapeHtml(window._gmailResult.connected)}`, 'success');
  if (window._gmailResult.error) showToast(escapeHtml(window._gmailResult.error), 'error');
});

// Gmail as the sender for password reset codes (customers reset their own passwords).
async function loadGmailStatus() {
  const text = document.getElementById('gmailStatusText');
  if (!text) return;
  try {
    const res = await fetch('/api/v1/admin/gmail/status');
    if (!res.ok) return;
    const s = await res.json();
    const own = s.own || {};
    text.textContent = own.ready ? `Sending from ${own.address}`
      : (s.connected ? `Sending from ${s.email}` : 'Not connected') + (own.problem ? ` · ${own.problem}` : '');
    document.getElementById('btnGmailConnect').textContent = s.connected ? 'Reconnect' : 'Connect Gmail';
    document.getElementById('btnGmailTest').style.display = s.connected || own.ready ? '' : 'none';
    document.getElementById('btnGmailDisconnect').style.display = s.connected ? '' : 'none';
  } catch (_) {
    text.textContent = 'Could not check';
  }
}

async function connectGmail(read = false) {
  try {
    const res = await fetch('/api/v1/admin/gmail/connect', {
      method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ read })
    });
    const data = await res.json().catch(() => ({}));
    if (!res.ok || !data.url) throw new Error(data.detail || 'Could not start the Gmail connection');
    window.location.href = data.url;
  } catch (err) {
    showToast(err.message, 'error');
  }
}

async function testGmail() {
  try {
    const res = await fetch('/api/v1/admin/gmail/test', { method: 'POST' });
    const data = await res.json().catch(() => ({}));
    if (!res.ok) throw new Error(data.detail || 'Test email failed');
    showToast(`Sent to ${escapeHtml(data.sentTo)}`, 'success');
  } catch (err) {
    showToast(err.message, 'error');
  }
}

async function disconnectGmail() {
  if (!confirm('Disconnect Gmail? Password resets will stop working.')) return;
  await fetch('/api/v1/admin/gmail/disconnect', { method: 'POST' });
  loadGmailStatus();
}

// "New version" emails: sent from the connected Gmail, at most the daily limit per day.
let _releaseMailTimer = null;

async function loadReleaseMailStatus() {
  const text = document.getElementById('releaseMailStatus');
  if (!text) return;
  try {
    const res = await fetch('/api/v1/admin/release-email/status');
    if (!res.ok) return;
    const s = await res.json();
    const c = s.campaign;
    let line;
    if (!s.gmailConnected) line = 'Connect Gmail first';
    else if (!c) line = `${s.recipients} customers`;
    else if (s.sending) line = `Sending ${escapeHtml(c.label)}: ${c.sent} sent, ${c.remaining} to go…`;
    else if (c.remaining > 0) line = `${escapeHtml(c.label)}: ${c.sent} sent, ${c.remaining} left`
      + (c.problem ? ` · ${escapeHtml(c.problem)}` : s.sentToday >= s.dailyLimit ? ` (daily limit, send the rest tomorrow)` : '');
    else line = `Last: ${escapeHtml(c.label)}, ${c.sent - c.failed} sent`
      + (c.failed ? `, ${c.failed} failed` : '');
    text.innerHTML = line;
    // The "Email all customers" card uses the same sender.
    _customerMailCount = s.recipients;
    document.getElementById('customerMailStatus').textContent = s.gmailConnected
      ? `${s.recipients} customers` : 'Connect Gmail first';
    setText('customerMailLimit', s.dailyLimit);
    document.getElementById('btnReleaseMailContinue').style.display =
      c && !s.sending && c.remaining > 0 && s.sentToday < s.dailyLimit ? '' : 'none';
    loadSentEmails();
    clearTimeout(_releaseMailTimer);
    if (s.sending) _releaseMailTimer = setTimeout(loadReleaseMailStatus, 4000);
  } catch (_) {
    text.textContent = 'Could not check';
  }
}

function toggleReleaseMailForm(show) {
  document.getElementById('releaseMailForm').style.display = show ? 'flex' : 'none';
  document.getElementById('btnReleaseMailNew').style.display = show ? 'none' : '';
}

async function startReleaseMail(event, replace = false) {
  if (event) event.preventDefault();
  const body = {
    app: document.getElementById('releaseMailApp').value,
    version: document.getElementById('releaseMailVersion').value.trim(),
    notes: document.getElementById('releaseMailNotes').value,
    url: document.getElementById('releaseMailUrl').value.trim(),
    replace
  };
  if (!replace && !confirm(`Tell all customers ${body.app} ${body.version} is out?`)) return;
  try {
    const res = await fetch('/api/v1/admin/release-email/start', {
      method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body)
    });
    const data = await res.json().catch(() => ({}));
    if (res.status === 409 && !replace && /haven't all gone out/.test(data.detail || '')) {
      if (confirm(`${data.detail}\n\nStart the new one anyway?`)) return startReleaseMail(null, true);
      return;
    }
    if (!res.ok) throw new Error(data.detail || 'Could not start the emails');
    toggleReleaseMailForm(false);
    showToast('Sending', 'success');
  } catch (err) {
    showToast(escapeHtml(err.message), 'error');
  }
  loadReleaseMailStatus();
}

// Customers' emails to the connected Gmail (read only; answering opens Gmail).
async function loadReplies(refresh = false) {
  const box = byId('repliesList');
  if (!box) return;
  const btn = byId('btnRepliesRefresh');
  btn.disabled = true;
  try {
    const res = await fetch(`/api/v1/admin/replies${refresh ? '?refresh=1' : ''}`);
    const d = await res.json().catch(() => ({}));
    btn.style.display = res.ok && !d.canRead ? 'none' : '';
    if (!res.ok) throw new Error(d.detail || 'Could not load');
    if (!d.connected) box.textContent = 'Connect Gmail first';
    else if (!d.canRead) {
      box.innerHTML = `<div style="display:flex;flex-wrap:wrap;align-items:center;gap:12px;">
        <span>Let the console read customers' emails from your Gmail.</span>
        <button class="btn btn-primary btn-sm" onclick="connectGmail(true)">Allow</button></div>`;
    } else if (!d.messages.length) box.textContent = 'None yet';
    else {
      box.innerHTML = d.messages.map(m => `
        <details style="border-top:1px solid rgba(148,163,184,0.18);padding:10px 0;">
          <summary style="cursor:pointer;">
            <strong style="color:#f1f5f9;">${escapeHtml(m.name || m.email)}</strong>
            ${m.unread ? '<span class="badge badge-blue">New</span>' : ''}
            <span>· ${escapeHtml(fmtWhen(m.at))}</span>
            <div class="cell-sub" style="white-space:nowrap;overflow:hidden;text-overflow:ellipsis;">${escapeHtml(m.text.replace(/\s+/g, ' ').slice(0, 140))}</div>
          </summary>
          <div style="margin:10px 0;color:#cbd5e1;white-space:pre-wrap;overflow-wrap:anywhere;">${escapeHtml(m.text)}</div>
          <div style="display:flex;flex-wrap:wrap;align-items:center;gap:8px;">
            <a class="btn btn-primary btn-sm" style="text-decoration:none;" target="_blank" rel="noopener" href="https://mail.google.com/mail/?authuser=${encodeURIComponent(d.gmail)}#all/${encodeURIComponent(m.threadId)}">Reply in Gmail</a>
            <button class="btn btn-secondary btn-sm" onclick="openUserDetail('${escapeHtml(m.userId)}')">Customer</button>
            ${m.files ? `<span>${m.files} attachment${m.files === 1 ? '' : 's'}</span>` : ''}
          </div>
        </details>`).join('');
    }
  } catch (err) {
    box.textContent = err.message;
  }
  btn.disabled = false;
}

// Every email sent to customers, and who opened it.
async function loadSentEmails() {
  const body = byId('sentEmailsBody');
  if (!body) return;
  if (!body._clicks) {
    body._clicks = true;
    body.addEventListener('click', (e) => {
      const row = e.target.closest('[data-email]');
      if (row) openSentEmail(row.dataset.email);
    });
    byId('btnCloseSentEmail').addEventListener('click', () => byId('modalSentEmail').classList.remove('open'));
    byId('sentEmailContent').addEventListener('click', (e) => {
      const row = e.target.closest('[data-user]');
      if (!row || !row.dataset.user) return;
      byId('modalSentEmail').classList.remove('open');
      openUserDetail(row.dataset.user);
    });
  }
  try {
    const res = await fetch('/api/v1/admin/sent-emails');
    if (!res.ok) throw new Error();
    const list = await res.json();
    body.innerHTML = list.length ? list.map(m => `
      <tr data-email="${escapeHtml(m.id)}" style="cursor:pointer;">
        <td><strong>${escapeHtml(m.label)}</strong></td>
        <td>${escapeHtml(fmtWhen(m.createdAt))}</td>
        <td class="num">${m.sent}</td>
        <td class="num">${m.tracked ? `<strong>${m.opened}</strong>` : '<span class="text-muted">Not tracked</span>'}</td>
      </tr>`).join('') : '<tr><td colspan="4" class="text-center text-muted">None yet</td></tr>';
  } catch (_) {
    body.innerHTML = '<tr><td colspan="4" class="text-center text-muted">Could not load</td></tr>';
  }
}

async function openSentEmail(id) {
  try {
    const res = await fetch(`/api/v1/admin/sent-emails/${encodeURIComponent(id)}`);
    const m = await res.json().catch(() => ({}));
    if (!res.ok) throw new Error(m.detail || 'Could not open the email');
    const people = [...m.people].sort((a, b) => (b.openedAt || '').localeCompare(a.openedAt || ''));
    setText('sentEmailTitle', m.label);
    setText('sentEmailSummary', `${m.sent} sent${m.tracked ? ` · ${m.opened} opened` : ''}${m.failed ? ` · ${m.failed} failed` : ''}`);
    const status = p => p.failed ? '<span class="badge badge-danger">Failed</span>'
      : p.openedAt ? `<span class="badge badge-active">Opened</span> ${escapeHtml(fmtWhen(p.openedAt))}`
      : m.tracked ? '<span class="text-muted">Not yet</span>' : '<span class="text-muted">Not tracked</span>';
    byId('sentEmailContent').innerHTML = `
      <details style="margin-bottom:12px;"><summary style="cursor:pointer;">Message</summary>
        <div class="text-muted" style="white-space:pre-wrap;margin-top:8px;">${escapeHtml(m.text)}</div></details>
      <div class="table-responsive"><table class="data-table">
        <thead><tr><th>Customer</th><th>Opened</th></tr></thead>
        <tbody>${people.map(p => `
          <tr data-user="${escapeHtml(p.id)}" style="cursor:pointer;">
            <td><strong>${escapeHtml(p.name || '-')}</strong><div class="cell-sub">${escapeHtml(p.email)}</div></td>
            <td>${status(p)}</td>
          </tr>`).join('')}</tbody>
      </table></div>
      ${m.tracked ? '<div class="text-hint" style="margin-top:8px;">A guide: some mail apps hide opens.</div>' : ''}`;
    byId('modalSentEmail').classList.add('open');
  } catch (err) {
    showToast(escapeHtml(err.message), 'error');
  }
}

// A message the admin writes, to every customer.
let _customerMailCount = 0;

function toggleCustomerMailForm(show) {
  document.getElementById('customerMailForm').style.display = show ? 'flex' : 'none';
  document.getElementById('btnCustomerMailNew').style.display = show ? 'none' : '';
}

function customerMailBody() {
  return {
    subject: document.getElementById('customerMailSubject').value.trim(),
    message: document.getElementById('customerMailText').value,
    url: document.getElementById('customerMailUrl').value.trim()
  };
}

async function testCustomerMail() {
  if (!document.getElementById('customerMailForm').reportValidity()) return;
  const btn = document.getElementById('btnCustomerMailTest');
  btn.disabled = true;
  try {
    const res = await fetch('/api/v1/admin/customer-email/test', {
      method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(customerMailBody())
    });
    const data = await res.json().catch(() => ({}));
    if (!res.ok) throw new Error(data.detail || 'Could not send the test');
    showToast(`Sent to ${escapeHtml(data.sentTo)} only`, 'success');
  } catch (err) {
    showToast(escapeHtml(err.message), 'error');
  }
  btn.disabled = false;
}

async function startCustomerMail(event, replace = false) {
  if (event) event.preventDefault();
  const body = { ...customerMailBody(), replace };
  if (!replace && !confirm(`Send "${body.subject}" to ${_customerMailCount} customers? This can't be undone.`)) return;
  try {
    const res = await fetch('/api/v1/admin/customer-email/start', {
      method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body)
    });
    const data = await res.json().catch(() => ({}));
    if (res.status === 409 && !replace && /haven't all gone out/.test(data.detail || '')) {
      if (confirm(`${data.detail}\n\nStart the new one anyway?`)) return startCustomerMail(null, true);
      return;
    }
    if (!res.ok) throw new Error(data.detail || 'Could not start the emails');
    toggleCustomerMailForm(false);
    showToast('Sending', 'success');
  } catch (err) {
    showToast(escapeHtml(err.message), 'error');
  }
  loadReleaseMailStatus();
}

async function continueReleaseMail() {
  try {
    const res = await fetch('/api/v1/admin/release-email/continue', { method: 'POST' });
    const data = await res.json().catch(() => ({}));
    if (!res.ok) throw new Error(data.detail || 'Could not continue');
    showToast('Sending the rest', 'success');
  } catch (err) {
    showToast(escapeHtml(err.message), 'error');
  }
  loadReleaseMailStatus();
}

// Toast notification helper
function showToast(message, type = 'info') {
  const container = document.getElementById('toastContainer');
  if (!container) return;
  const toast = document.createElement('div');
  toast.className = `toast ${type}`;
  toast.innerHTML = `<span>${message}</span>`;
  container.appendChild(toast);
  setTimeout(() => {
    toast.style.opacity = '0';
    setTimeout(() => toast.remove(), 200);
  }, 3500);
}

// Format Currency
function fmtUSD(val) {
  const num = parseFloat(val || 0);
  return '$' + num.toLocaleString('en-US', { minimumFractionDigits: 2, maximumFractionDigits: 2 });
}

// ==========================================
// NAVIGATION CONTROLLER
// ==========================================
function initNavigation() {
  const tabs = document.querySelectorAll('.nav-tab');
  tabs.forEach(tab => {
    tab.addEventListener('click', () => {
      const target = tab.dataset.tab;
      switchTab(target);
    });
  });
}

function switchTab(tabId) {
  state.currentTab = tabId;
  document.querySelectorAll('.nav-tab').forEach(t => {
    t.classList.toggle('active', t.dataset.tab === tabId);
  });
  document.querySelectorAll('.tab-panel').forEach(p => {
    p.classList.toggle('active', p.id === `tab-${tabId}`);
  });

  // Trigger data refreshes when switching tabs
  if (tabId === 'dashboard') loadDashboardData();
  else if (tabId === 'users') loadUsersData();
  else if (tabId === 'packages') loadPackagesData();
  else if (tabId === 'subscriptions') loadSubscriptionsData();
  else if (tabId === 'revenue') loadRevenueData();
  else if (tabId === 'settings') { loadGmailStatus(); loadReleaseMailStatus(); loadReplies(); }
}

// ==========================================
// 1. DASHBOARD & REVENUE CHART
// ==========================================
// ---- Plain, local display helpers (times in Uganda, short app names, plan status) ----
const UG_TZ = 'Africa/Kampala';
const LIVE_STATUSES = ['Active', 'Expiring Soon', 'Lifetime'];

function byId(id) { return document.getElementById(id); }
function setText(id, value) { const el = byId(id); if (el) el.textContent = value; }

function parseServerTime(ts) {
  if (!ts) return null;
  let s = String(ts).trim();
  if (/^\d{4}-\d{2}-\d{2}$/.test(s)) s += 'T00:00:00';
  s = s.replace(' ', 'T');
  if (!/(Z|[+-]\d{2}:?\d{2})$/.test(s)) s += 'Z';  // the server stores UTC
  const d = new Date(s);
  return isNaN(d.getTime()) ? null : d;
}

function ugDay(d) { return d.toLocaleDateString('en-CA', { timeZone: UG_TZ }); }

function isTodayUG(ts) {
  const d = parseServerTime(ts);
  return !!d && ugDay(d) === ugDay(new Date());
}

// "Today 14:53", "Yesterday 09:10", "26 Nov 14:53"
function fmtWhen(ts) {
  const d = parseServerTime(ts);
  if (!d) return ts ? String(ts) : '-';
  const time = d.toLocaleTimeString('en-GB', { timeZone: UG_TZ, hour: '2-digit', minute: '2-digit' });
  const now = new Date();
  if (ugDay(d) === ugDay(now)) return `Today ${time}`;
  if (ugDay(d) === ugDay(new Date(now.getTime() - 86400000))) return `Yesterday ${time}`;
  const opts = { timeZone: UG_TZ, day: 'numeric', month: 'short' };
  if (d.getUTCFullYear() !== now.getUTCFullYear()) opts.year = 'numeric';
  return `${d.toLocaleDateString('en-GB', opts)} ${time}`;
}

// "26 Nov 2026"
function fmtDate(ts) {
  const d = parseServerTime(ts);
  if (!d) return ts ? String(ts).slice(0, 10) : '-';
  return d.toLocaleDateString('en-GB', { timeZone: UG_TZ, day: 'numeric', month: 'short', year: 'numeric' });
}

function appShort(name) {
  const v = String(name || '').toLowerCase();
  if (!v) return '';
  if (v.includes('admin')) return 'Admin console';
  if (v.includes('photobook')) return 'Photobook';
  if (v.includes('select')) return 'Ease Select';
  if (v.includes('retouch')) return 'Retouch';
  if (v.includes('school')) return 'School Sync';
  if (v.includes('download')) return 'Ease Download';
  if (v.includes('ease sync') || v === 'ease_sync') return 'Ease Sync';
  if (v.includes('web')) return 'Website';
  return String(name);
}

function livePlans(u) {
  return (u.user_subscriptions || []).filter(s => LIVE_STATUSES.includes(s.status) && s.payment_status === 'Verified');
}

// ---- Real money only ----
// A payment counts as money only when it is finished (Verified), is not free access given from
// the console (Admin Grant, $0), and has money left after refunds.
function isFreeGrant(t) {
  return String(t.payment_provider || '').toLowerCase() === 'admin grant'
    || (t.payment_status === 'Verified' && !(Number(t.amount) > 0));
}
function paidAmount(t) {
  return Math.max(0, (Number(t.amount) || 0) - (Number(t.refund_amount) || 0));
}
// Left over from when the system was built: demo Stripe charges and the old test card form. No money came in.
function isSamplePayment(t) {
  return /^(ch_3Pz|CARD-)/.test(String(t.transaction_reference || ''));
}
function isRealPayment(t) {
  return t.payment_status === 'Verified' && !isSamplePayment(t) &&Number(t.is_verified ?? 1) === 1 && !isFreeGrant(t) && paidAmount(t) > 0;
}
// A live plan the customer actually paid for (free access from the console has amount_paid 0).
function paidLivePlans(u) {
  return livePlans(u).filter(s => Number(s.amount_paid) > 0);
}
function realPaymentsOf(userId) {
  return (state.txns || []).filter(t => t.user_id === userId && isRealPayment(t));
}
function totalPaidBy(userId) {
  return realPaymentsOf(userId).reduce((sum, t) => sum + paidAmount(t), 0);
}
function ugMonthKey(ts) {  // "2026-11" in Uganda time
  const d = parseServerTime(ts);
  return d ? ugDay(d).slice(0, 7) : '';
}
async function ensureTxns() {
  if (state.txnsLoaded) return;
  try {
    const res = await fetch('/api/v1/transactions');
    if (res.ok) { state.txns = await res.json(); state.txnsLoaded = true; }
  } catch (_) {}
}

// One plain answer per customer: which plan, when it ends, and a status.
function planSummary(u) {
  const live = livePlans(u);
  const subs = u.user_subscriptions || [];
  if (live.length) {
    const lifetime = live.some(s => s.status === 'Lifetime' || !s.expiry_date);
    const ends = lifetime ? null : live.map(s => String(s.expiry_date)).sort().slice(-1)[0];
    const paid = live.some(s => Number(s.amount_paid) > 0);
    return {
      names: [...new Set(live.map(s => s.product_or_package || 'Plan'))].join(' + '),
      ends, lifetime, paid,
      status: live.every(s => s.status === 'Expiring Soon') ? 'soon' : (paid ? 'active' : 'free')
    };
  }
  if (subs.length) {
    return {
      names: subs[0].product_or_package || 'Plan',
      ends: subs[0].expiry_date, lifetime: false,
      status: subs[0].payment_status === 'Pending' ? 'pending' : 'ended'
    };
  }
  return { names: 'No plan', ends: null, lifetime: false, status: 'none' };
}

function planStatusBadge(status) {
  return {
    active: '<span class="badge badge-active">Paying</span>',
    free: '<span class="badge badge-blue">Free</span>',
    soon: '<span class="badge badge-warning">Ends soon</span>',
    ended: '<span class="badge badge-danger">Ended</span>',
    pending: '<span class="badge badge-warning">Unfinished</span>',
    none: '<span class="badge badge-neutral">No plan</span>'
  }[status] || '<span class="badge badge-neutral">-</span>';
}

// Rows with data-user open that customer (ids only; names never go into attributes or code).
function openCustomerOnClick(container) {
  if (!container || container._customerClicks) return;
  container._customerClicks = true;
  container.addEventListener('click', (e) => {
    const row = e.target.closest('[data-user]');
    if (row && row.dataset.user) openUserDetail(row.dataset.user);
  });
}

function initDashboard() {
  byId('btnPrevMonth')?.addEventListener('click', () => {
    state.chartMonth -= 1;
    if (state.chartMonth < 1) { state.chartMonth = 12; state.chartYear -= 1; }
    loadRevenueChart();
  });
  byId('btnNextMonth')?.addEventListener('click', () => {
    state.chartMonth += 1;
    if (state.chartMonth > 12) { state.chartMonth = 1; state.chartYear += 1; }
    loadRevenueChart();
  });
  byId('btnViewAllTxns')?.addEventListener('click', () => switchTab('revenue'));

  // The 4 numbers open the matching list.
  document.querySelectorAll('[data-go]').forEach(card => card.addEventListener('click', () => {
    const [tab, show] = card.dataset.go.split(':');
    if (tab === 'users') {
      const sel = byId('filterShow');
      if (sel) sel.value = show || 'all';
    }
    switchTab(tab);
  }));

  openCustomerOnClick(byId('attentionList'));
  openCustomerOnClick(byId('activityBody'));
}

async function loadDashboardData() {
  try {
    await Promise.all([refreshUsers(), refreshTxns()]);
    renderDashboard();
  } catch (err) {
    console.error('Dashboard load error:', err);
  }
}

async function refreshUsers() {
  const res = await fetch('/api/v1/users');
  if (!res.ok) throw new Error('Could not load customers');
  state.allUsers = await res.json();
  state.usersLoaded = true;
}
async function refreshTxns() {
  const res = await fetch('/api/v1/transactions');
  if (!res.ok) throw new Error('Could not load payments');
  state.txns = await res.json();
  state.txnsLoaded = true;
}

function renderDashboard() {
  if (!state.usersLoaded || !state.txnsLoaded) return;
  try {
    const users = state.allUsers || [];
    const withPlan = users.filter(u => livePlans(u).length);
    const paying = users.filter(u => paidLivePlans(u).length);
    const freeOnly = withPlan.length - paying.length;
    const online = state.online || users.filter(u => u.is_online);
    const newToday = users.filter(u => isTodayUG(u.registered_date));

    // Money: only finished, real payments, counted by Uganda date.
    const thisMonth = ugDay(new Date()).slice(0, 7);
    const real = (state.txns || []).filter(isRealPayment);
    const monthTotal = real.filter(t => ugMonthKey(t.transaction_date) === thisMonth).reduce((s, t) => s + paidAmount(t), 0);
    const todayTotal = real.filter(t => isTodayUG(t.transaction_date)).reduce((s, t) => s + paidAmount(t), 0);

    setText('kpiTotalUsers', users.length);
    setText('kpiNewToday', newToday.length ? `${newToday.length} new today` : '');
    setText('kpiWithPlan', paying.length);
    setText('kpiOnlineNow', `${freeOnly ? `${freeOnly} free · ` : ''}${online.length} online`);
    setText('kpiExpiringSoon', users.filter(u => planSummary(u).status === 'soon').length);
    setText('kpiMonthEarnings', fmtUSD(monthTotal));
    setText('kpiTodayEarnings', `Today: ${fmtUSD(todayTotal)} · All time: ${fmtUSD(real.reduce((s, t) => s + paidAmount(t), 0))}`);

    renderAttention(newToday);
    renderPlansInUse(withPlan);
    renderOnlineByApp(online);
    renderOnlineList(online);
    renderActivity();
    loadRevenueChart();
  } catch (err) {
    console.error('Dashboard error:', err);
  }
}

function renderAttention(newToday) {
  const list = byId('attentionList');
  if (!list) return;
  const items = [];
  const now = Date.now();

  (state.allUsers || []).forEach(u => {
    const p = planSummary(u);
    if (p.status === 'soon') {
      items.push({ order: 1, when: p.ends, user: u.id, tone: 'amber',
        html: `<strong>${escapeHtml(u.full_name || u.email)}</strong>: ${escapeHtml(p.names)} ends ${escapeHtml(fmtDate(p.ends))}` });
    }
  });
  (state.txns || []).forEach(t => {
    if (String(t.payment_provider || '').toLowerCase() === 'admin grant') return;
    const d = parseServerTime(t.transaction_date);
    const ageDays = d ? (now - d.getTime()) / 86400000 : 99;
    const who = escapeHtml(t.customer_name || t.customer_email || 'A customer');
    const what = `${fmtUSD(t.amount)} for ${escapeHtml(t.product_or_package || 'a plan')}`;
    if (t.payment_status === 'Failed' && ageDays <= 7) {
      items.push({ order: 2, user: t.user_id, tone: 'red',
        html: `Failed: <strong>${who}</strong>, ${what} <span class="text-muted">(${escapeHtml(fmtWhen(t.transaction_date))})</span>` });
    } else if (t.payment_status === 'Pending' && ageDays <= 3) {
      items.push({ order: 3, user: t.user_id, tone: 'amber',
        html: `Unfinished: <strong>${who}</strong>, ${what} <span class="text-muted">(${escapeHtml(fmtWhen(t.transaction_date))})</span>` });
    }
  });
  (newToday || []).forEach(u => {
    items.push({ order: 4, user: u.id, tone: 'blue',
      html: `New: <strong>${escapeHtml(u.full_name || u.email)}</strong> <span class="text-muted">${escapeHtml(u.email || '')}</span>` });
  });

  if (!items.length) {
    list.innerHTML = '<li class="attention-empty">Nothing</li>';
    return;
  }
  items.sort((a, b) => a.order - b.order);
  const shown = items.slice(0, 12);
  list.innerHTML = shown.map(i => `
    <li class="attention-item" ${i.user ? `data-user="${escapeHtml(i.user)}"` : ''}>
      <span class="att-dot att-${i.tone}"></span><span>${i.html}</span>
    </li>`).join('') + (items.length > shown.length ? `<li class="attention-empty">and ${items.length - shown.length} more</li>` : '');
}

function renderPlansInUse(withPlan) {
  const body = byId('plansInUseBody');
  if (!body) return;
  // Per plan: customers who paid for it, and customers given it free.
  const counts = {};
  withPlan.forEach(u => {
    const byName = {};
    livePlans(u).forEach(s => {
      const name = s.product_or_package || 'Plan';
      byName[name] = byName[name] || Number(s.amount_paid) > 0;
    });
    Object.entries(byName).forEach(([name, paid]) => {
      counts[name] = counts[name] || { paid: 0, free: 0 };
      counts[name][paid ? 'paid' : 'free'] += 1;
    });
  });
  const rows = Object.entries(counts).sort((a, b) => (b[1].paid - a[1].paid) || (b[1].free - a[1].free));
  body.innerHTML = rows.length
    ? rows.map(([name, c]) => `<tr><td>${escapeHtml(name)}</td><td class="num"><strong>${c.paid}</strong></td><td class="num text-muted">${c.free || '-'}</td></tr>`).join('')
    : '<tr><td colspan="3" class="text-center text-muted">None</td></tr>';
}

function renderOnlineByApp(online) {
  const box = byId('onlineByApp');
  if (!box) return;
  if (!online.length) {
    box.textContent = 'Nobody online';
    return;
  }
  const counts = {};
  online.forEach(u => { const a = appShort(u.last_app) || 'An app'; counts[a] = (counts[a] || 0) + 1; });
  box.innerHTML = '<span class="pulse-dot"></span> Online: ' +
    Object.entries(counts).map(([a, n]) => `${escapeHtml(a)} <strong>${n}</strong>`).join(' &middot; ');
}

// "UG" -> "Uganda"
const _countryNames = (() => { try { return new Intl.DisplayNames(['en'], { type: 'region' }); } catch (_) { return null; } })();
function countryName(code) {
  if (!code) return '';
  try { return (_countryNames && _countryNames.of(code)) || code; } catch (_) { return code; }
}

function renderOnlineList(online) {
  const body = byId('onlineBody');
  if (!body) return;
  openCustomerOnClick(body);
  setText('onlineCount', online.length ? `(${online.length})` : '');
  body.innerHTML = online.length ? online.map(u => `
    <tr data-user="${escapeHtml(u.id)}" class="clickable">
      <td><strong>${escapeHtml(u.full_name || u.email || 'Customer')}</strong><div class="cell-sub">${escapeHtml(u.email || '')}</div></td>
      <td>${escapeHtml(appShort(u.last_app) || '-')}</td>
      <td>${escapeHtml(u.device_hostname || '-')}</td>
      <td>${escapeHtml(countryName(u.last_country) || '-')}</td>
    </tr>`).join('') : '<tr><td colspan="4" class="text-center text-muted">Nobody</td></tr>';
}

// Payments and sign-ins together, newest first.
function renderActivity(freshIds) {
  const body = byId('activityBody');
  if (!body) return;
  const rows = [];
  (state.txns || []).filter(t => isRealPayment(t) || (isFreeGrant(t) && t.payment_status === 'Verified')).slice(0, 15).forEach(t => rows.push({
    when: t.transaction_date, user: t.user_id,
    name: t.customer_name || t.customer_email || 'Customer',
    what: isRealPayment(t)
      ? `<span class="badge badge-active">Paid ${fmtUSD(paidAmount(t))}</span>`
      : '<span class="badge badge-blue">Free</span>',
    details: [t.product_or_package, isRealPayment(t) ? t.payment_provider : 'from the console', countryName(t.country)].filter(Boolean).map(escapeHtml).join(' &middot; ')
  }));
  (state.logins || []).forEach(l => rows.push({
    when: l.login_time, user: l.user_id, fresh: freshIds && freshIds.has(l.id),
    name: l.full_name || l.email || 'Customer',
    what: `Signed in to ${escapeHtml(appShort(l.product) || 'an app')}`,
    details: [l.device_hostname || 'Unknown computer', String(l.auth_method || '').toLowerCase().includes('google') ? 'Google' : 'Email & password', countryName(l.country)]
      .filter(Boolean).map(escapeHtml).join(' &middot; ')
  }));
  rows.sort((a, b) => ((parseServerTime(b.when) || 0) - (parseServerTime(a.when) || 0)));
  if (!rows.length) {
    body.innerHTML = '<tr><td colspan="4" class="text-center text-muted">None yet</td></tr>';
    return;
  }
  body.innerHTML = rows.slice(0, 25).map(r => `
    <tr ${r.user ? `data-user="${escapeHtml(r.user)}" class="clickable"` : ''}${r.fresh ? ' style="background:rgba(16,185,129,0.08);"' : ''}>
      <td class="nowrap">${escapeHtml(fmtWhen(r.when))}</td>
      <td><strong>${escapeHtml(r.name)}</strong></td>
      <td>${r.what}</td>
      <td class="text-muted">${r.details}</td>
    </tr>`).join('');
}

async function loadRevenueChart() {
  try {
    // Built from the real payments themselves, by Uganda date (same numbers as the rest of the console).
    await ensureTxns();
    const y = state.chartYear, mo = state.chartMonth;
    const key = `${y}-${String(mo).padStart(2, '0')}`;
    const daysInMonth = new Date(Date.UTC(y, mo, 0)).getUTCDate();
    const daily = Array.from({ length: daysInMonth }, (_, i) => ({
      day: i + 1, date: `${key}-${String(i + 1).padStart(2, '0')}`, total: 0, count: 0
    }));
    (state.txns || []).filter(isRealPayment).forEach(t => {
      const d = parseServerTime(t.transaction_date);
      if (!d) return;
      const day = ugDay(d);
      if (day.slice(0, 7) !== key) return;
      const slot = daily[parseInt(day.slice(8, 10), 10) - 1];
      slot.total += paidAmount(t);
      slot.count += 1;
    });
    const total = daily.reduce((s, d) => s + d.total, 0);
    document.getElementById('chartMonthLabel').textContent =
      new Date(Date.UTC(y, mo - 1, 15)).toLocaleDateString('en-GB', { month: 'long', year: 'numeric', timeZone: 'UTC' });
    document.getElementById('chartStatSummary').innerHTML = `Total <strong>${fmtUSD(total)}</strong>`;

    renderSvgRevenueChart(daily);
  } catch (err) {
    console.error('Chart load error:', err);
  }
}

function renderSvgRevenueChart(dailyData) {
  const host = document.getElementById('chartSvgHost');
  if (!host) return;

  const width = host.clientWidth || 900;
  const height = 280;
  const padding = { top: 25, right: 30, bottom: 40, left: 60 };

  const maxVal = Math.max(...dailyData.map(d => d.total), 10);
  const chartW = width - padding.left - padding.right;
  const chartH = height - padding.top - padding.bottom;
  const barWidth = Math.max(chartW / dailyData.length - 4, 6);

  // Build SVG bars
  let barsHtml = '';
  dailyData.forEach((d, i) => {
    const x = padding.left + i * (chartW / dailyData.length) + 2;
    const barH = d.total > 0 ? Math.max((d.total / maxVal) * chartH, 4) : 0;
    const y = padding.top + chartH - barH;

    const fill = '#3b82f6';

    barsHtml += `
      <rect x="${x}" y="${y}" width="${barWidth}" height="${barH}" fill="${fill}" rx="3">
        <title>${fmtDate(d.date)}: ${fmtUSD(d.total)} from ${d.count} payment${d.count === 1 ? '' : 's'}</title>
      </rect>
      ${(i % 5 === 0 || i === dailyData.length - 1) ? `
        <text x="${x + barWidth/2}" y="${height - 12}" fill="#64748b" font-size="11" text-anchor="middle">${d.day}</text>
      ` : ''}
    `;
  });

  // Grid lines
  const gridLines = [0, 0.5, 1].map(ratio => {
    const y = padding.top + chartH * (1 - ratio);
    const label = fmtUSD(maxVal * ratio);
    return `
      <line x1="${padding.left}" y1="${y}" x2="${width - padding.right}" y2="${y}" stroke="rgba(255,255,255,0.06)" stroke-dasharray="3,3" />
      <text x="${padding.left - 8}" y="${y + 4}" fill="#64748b" font-size="10" text-anchor="end">${label}</text>
    `;
  }).join('');

  host.innerHTML = `
    <svg width="100%" height="100%" viewBox="0 0 ${width} ${height}" preserveAspectRatio="none">
      ${gridLines}
      ${barsHtml}
    </svg>
  `;
}

// ==========================================
// 2. USER MANAGEMENT
// ==========================================
function initUsers() {
  byId('userSearchInput')?.addEventListener('input', debounce(showUsers, 150));
  byId('filterShow')?.addEventListener('change', showUsers);
  byId('btnExportUsersCsv')?.addEventListener('click', () => {
    window.location.href = '/api/v1/export/users.csv';
  });
  openCustomerOnClick(byId('usersTableBody'));
}

// "Show" is worked out here from each customer's plans, so it always matches the Dashboard numbers.
const SHOW_FILTERS = {
  all: () => true,
  active: u => paidLivePlans(u).length > 0,
  free_access: u => livePlans(u).length > 0 && !paidLivePlans(u).length,
  expiring_soon: u => planSummary(u).status === 'soon',
  expired: u => planSummary(u).status === 'ended',
  free: u => planSummary(u).status === 'none',
  online: u => !!u.is_online
};

async function loadUsersData() {
  if (state.usersLoaded && state.txnsLoaded) showUsers();  // what we have, at once; then the latest
  try {
    await Promise.all([refreshUsers(), ensureTxns()]);
    showUsers();
  } catch (err) {
    console.error('Users load error:', err);
  }
}

function showUsers() {
  const search = (byId('userSearchInput')?.value || '').trim().toLowerCase();
  const show = byId('filterShow')?.value || 'all';
  state.users = (state.allUsers || []).filter(u => !search
    || [u.full_name, u.email, u.smart_ease_account_id].some(v => String(v || '').toLowerCase().includes(search)));
  renderUsersTable(state.users.filter(SHOW_FILTERS[show] || SHOW_FILTERS.all));
}

function renderUsersTable(users) {
  const tbody = byId('usersTableBody');
  if (!tbody) return;
  setText('userCountSummary', `${users.length} customer${users.length === 1 ? '' : 's'}`);

  if (!users.length) {
    tbody.innerHTML = '<tr><td colspan="6" class="text-center text-muted">None</td></tr>';
    return;
  }

  tbody.innerHTML = users.map(u => {
    const p = planSummary(u);
    const neverSeen = !u.is_online && (!u.last_seen_relative || /never/i.test(u.last_seen_relative));
    const seen = u.is_online
      ? '<span class="badge badge-online"><span class="pulse-dot"></span> Now</span>'
      : escapeHtml(neverSeen ? 'Never' : u.last_seen_relative);
    const ends = p.lifetime ? 'Never' : (p.ends ? fmtDate(p.ends) : '-');
    return `
      <tr data-user="${escapeHtml(u.id)}" class="clickable">
        <td><strong>${escapeHtml(u.full_name || '-')}</strong><div class="cell-sub">${escapeHtml(u.email || '')}</div></td>
        <td>${escapeHtml(p.names)}</td>
        <td class="nowrap">${escapeHtml(ends)}</td>
        <td>${planStatusBadge(p.status)}</td>
        <td>${seen}${neverSeen ? '' : `<div class="cell-sub">${escapeHtml(appShort(u.last_app))}</div>`}</td>
        <td class="num">${fmtUSD(totalPaidBy(u.id))}</td>
      </tr>`;
  }).join('');
}

function getStatusBadge(status) {
  const st = (status || '').toLowerCase();
  if (st === 'active') return '<span class="badge badge-active">Active</span>';
  if (st === 'expiring soon') return '<span class="badge badge-warning">Ends soon</span>';
  if (st === 'expired') return '<span class="badge badge-danger">Ended</span>';
  if (st === 'lifetime') return '<span class="badge badge-lifetime">Never ends</span>';
  if (st === 'cancelled') return '<span class="badge badge-neutral">Cancelled</span>';
  if (st === 'payment pending') return '<span class="badge badge-warning">Unfinished</span>';
  if (st === 'payment failed') return '<span class="badge badge-danger">Payment failed</span>';
  return `<span class="badge badge-neutral">${escapeHtml(status || 'No plan')}</span>`;
}

function paymentBadge(t) {
  const status = t.payment_status;
  if (isSamplePayment(t)) return '<span class="badge badge-neutral">Test</span>';
  if (isFreeGrant(t) && status === 'Verified') return '<span class="badge badge-blue">Free</span>';
  if (Number(t.refund_amount) > 0 && paidAmount(t) === 0) return '<span class="badge badge-danger">Refunded</span>';
  if (status === 'Verified') return '<span class="badge badge-active">Paid</span>';
  if (status === 'Pending') return '<span class="badge badge-warning">Unfinished</span>';
  if (status === 'Failed') return '<span class="badge badge-danger">Failed</span>';
  return `<span class="badge badge-neutral">${escapeHtml(status || '-')}</span>`;
}

// Customer window: plan and dates first, then actions, computers, payments, plan history, sign-ins.
async function openUserDetail(userId) {
  try {
    const res = await fetch(`/api/v1/users/${encodeURIComponent(userId)}`);
    if (!res.ok) throw new Error('Failed to load customer');
    const data = await res.json();
    const u = data.user;
    state.detailUser = u;

    setText('mudUserName', u.full_name || u.email || 'Customer');
    setText('mudAccountBadge', u.email || '');

    if (!state.packages || !state.packages.length) {
      try { const pr = await fetch('/api/v1/packages'); if (pr.ok) state.packages = await pr.json(); } catch (_) {}
    }
    const subs = data.subscriptions || [];
    const txns = data.transactions || [];
    const activePass = subs.filter(s => s.payment_status === 'Verified' && LIVE_STATUSES.includes(s.status));
    const planText = activePass.length
      ? activePass.map(s => `<strong>${escapeHtml(s.product_or_package)}</strong><span class="text-muted">, ${s.expiry_date ? 'until ' + escapeHtml(fmtDate(s.expiry_date)) : 'never ends'}${Number(s.amount_paid) > 0 ? '' : ' (free)'}</span>`).join('<br>')
      : '<span class="text-red">No plan. The apps are locked for this customer.</span>';
    const realTotal = txns.filter(isRealPayment).reduce((s, t) => s + paidAmount(t), 0);
    const lastApp = appShort(u.last_app || u.source_app);
    const seenText = u.is_online
      ? `Using ${escapeHtml(lastApp || 'an app')} now`
      : (!u.last_seen_relative || /never/i.test(u.last_seen_relative) ? 'Never' : `${escapeHtml(u.last_seen_relative)}${lastApp ? ` in ${escapeHtml(lastApp)}` : ''}`);
    const pkgOptions = [...(state.packages || [])]
      .sort((a, b) => (a.sort_order ?? 99) - (b.sort_order ?? 99))
      .map(p => `<option value="${escapeHtml(p.id)}">${escapeHtml(p.name)}${(p.billing_interval === 'lifetime' || p.billing_type === 'one_time') ? ' (never ends)' : ''}</option>`).join('');

    byId('mudContent').innerHTML = `
      <div class="cust-summary">
        <div><div class="cs-label">Plan</div><div class="cs-value">${planText}</div></div>
        <div><div class="cs-label">Last seen</div><div class="cs-value">${seenText}</div></div>
        <div><div class="cs-label">Customer since</div><div class="cs-value">${escapeHtml(fmtDate(u.registered_date))}</div></div>
        <div><div class="cs-label">Paid</div><div class="cs-value"><strong>${fmtUSD(realTotal)}</strong> <span class="text-muted">(${txns.filter(isRealPayment).length})</span></div></div>
      </div>

      <div class="pass-panel">
        <div class="pass-status"><div class="pass-label">Give access</div></div>
        <div class="pass-actions">
          <select id="passPkg" class="select-control">${pkgOptions}</select>
          <input id="passDays" type="number" min="1" max="3650" value="30" class="text-input" style="width:90px;" title="Days of access">
          <span class="text-hint">days</span>
          <button class="btn btn-primary btn-sm" onclick="giveUserPass('${escapeHtml(u.id)}')">Give</button>
          <button class="btn btn-danger btn-sm" onclick="endUserPass('${escapeHtml(u.id)}')" ${activePass.length ? '' : 'disabled'}>End plan</button>
          <button class="btn btn-secondary btn-sm" onclick="resetUserPassword('${escapeHtml(u.id)}')" title="For a customer who forgot their password">New password</button>
        </div>
      </div>

      <div id="mudDevices" class="cust-section"></div>

      <h4 class="cust-heading">Payments</h4>
      <div class="table-responsive cust-section">
        <table class="data-table">
          <thead><tr><th>When</th><th>Plan</th><th class="num">Amount</th><th>How</th><th>Status</th></tr></thead>
          <tbody>${txns.length ? txns.map(t => `
            <tr>
              <td class="nowrap">${escapeHtml(fmtWhen(t.transaction_date))}</td>
              <td>${escapeHtml(t.product_or_package || '-')}</td>
              <td class="num"><strong>${isFreeGrant(t) ? 'Free' : fmtUSD(t.amount)}</strong></td>
              <td>${escapeHtml(isFreeGrant(t) ? 'Console' : (t.payment_provider || '-'))}</td>
              <td>${paymentBadge(t)}</td>
            </tr>`).join('') : '<tr><td colspan="5" class="text-center text-muted">No payments yet</td></tr>'}
          </tbody>
        </table>
      </div>

      <h4 class="cust-heading">Plan history</h4>
      <div class="table-responsive cust-section">
        <table class="data-table">
          <thead><tr><th>Plan</th><th>Started</th><th>Ends</th><th>Status</th></tr></thead>
          <tbody>${subs.length ? subs.map(s => `
            <tr>
              <td>${escapeHtml(s.product_or_package || '-')}</td>
              <td class="nowrap">${escapeHtml(fmtDate(s.start_date))}</td>
              <td class="nowrap">${escapeHtml(s.expiry_date ? fmtDate(s.expiry_date) : (s.status === 'Lifetime' ? 'Never' : '-'))}</td>
              <td>${getStatusBadge(s.status)}</td>
            </tr>`).join('') : '<tr><td colspan="4" class="text-center text-muted">No plans yet</td></tr>'}
          </tbody>
        </table>
      </div>

      <div id="mudLoginHistory" class="cust-section"></div>
    `;

    byId('modalUserDetail').classList.add('open');
  } catch (err) {
    showToast('Could not open the customer: ' + escapeHtml(err.message), 'error');
  }
}

// Admin pass controls (customer detail window)
async function giveUserPass(userId) {
  const pkgId = document.getElementById('passPkg')?.value;
  const pkg = (state.packages || []).find(p => p.id === pkgId) || {};
  const lifetime = pkg.billing_interval === 'lifetime' || pkg.billing_type === 'one_time';
  const days = parseInt(document.getElementById('passDays')?.value, 10);
  if (!lifetime && !(days >= 1)) return showToast('Enter the days', 'error');
  try {
    const res = await fetch('/api/v1/subscriptions', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ user_id: userId, package_id: pkgId, days: lifetime ? null : days, payment_provider: 'Admin Grant' })
    });
    if (!res.ok) throw new Error((await res.json().catch(() => ({}))).detail || 'Could not give the pass');
    showToast(lifetime ? 'Given, never ends' : `Given for ${days} days`, 'success');
    await loadUsersData();
    await openUserDetail(userId);
    loadDashboardData();
  } catch (err) {
    showToast(err.message, 'error');
  }
}

// Customer names are never put inside onclick="..." (a crafted name could break out and run script);
// buttons pass only the server-made id and the name is looked up here.
function customerNameById(userId) {
  const u = (state.detailUser && state.detailUser.id === userId)
    ? state.detailUser
    : [...(state.users || []), ...(state.allUsers || [])].find(x => x.id === userId);
  return (u && (u.full_name || u.email)) || 'this customer';
}

async function endUserPass(userId) {
  const name = customerNameById(userId);
  if (!confirm(`End ${name}'s plan now? Their apps will lock.`)) return;
  try {
    const res = await fetch(`/api/v1/users/${encodeURIComponent(userId)}/end-pass`, { method: 'POST' });
    if (!res.ok) throw new Error((await res.json().catch(() => ({}))).detail || 'Could not end the pass');
    showToast('Plan ended', 'success');
    await loadUsersData();
    await openUserDetail(userId);
    loadDashboardData();
  } catch (err) {
    showToast(err.message, 'error');
  }
}

async function resetUserPassword(userId) {
  const name = customerNameById(userId);
  if (!confirm(`New password for ${name}? The old one stops working and they are signed out everywhere.`)) return;
  try {
    const res = await fetch(`/api/v1/users/${encodeURIComponent(userId)}/reset-password`, {
      method: 'POST', headers: { 'Content-Type': 'application/json' }, body: '{}'
    });
    const data = await res.json().catch(() => ({}));
    if (!res.ok) throw new Error(data.detail || 'Could not reset the password');
    prompt(`Send this password to ${data.email || name}:`, data.temporaryPassword);
  } catch (err) {
    showToast(err.message, 'error');
  }
}

// ==========================================
// 3. PRODUCT & PACKAGE MANAGEMENT
// ==========================================
function initPackages() {
  // Handled dynamically
}

async function loadPackagesData() {
  try {
    const [res, uRes] = await Promise.all([fetch('/api/v1/packages'), fetch('/api/v1/users'), ensureTxns()]);
    if (!res.ok) throw new Error('Failed to load packages');
    state.packages = await res.json();
    if (uRes.ok) state.allUsers = await uRes.json();
    renderPackagesGrid(state.packages);
  } catch (err) {
    console.error('Packages error:', err);
  }
}

function renderPackagesGrid(pkgs) {
  const grid = document.getElementById('packagesGrid');
  if (!grid) return;

  // Prices customers pay are the card-payment options set on the server (LivePay needs $10+ per payment).
  const sorted = [...pkgs].sort((a, b) => (a.sort_order ?? 99) - (b.sort_order ?? 99));
  grid.innerHTML = sorted.map(p => {
    const options = Array.isArray(p.options) ? p.options : [];
    const onSale = p.for_sale !== false && options.length > 0;
    // Real figures: customers paying for this plan now, and money actually received for it.
    const payingNow = (state.allUsers || []).filter(u => paidLivePlans(u).some(s => s.package_id === p.id)).length;
    const freeNow = (state.allUsers || []).filter(u => livePlans(u).some(s => s.package_id === p.id && !(Number(s.amount_paid) > 0))).length;
    const earned = (state.txns || []).filter(t => t.package_id === p.id && isRealPayment(t)).reduce((s, t) => s + paidAmount(t), 0);
    return `
      <div class="pkg-card ${onSale ? '' : 'highlight'}">
        <div class="pkg-type-badge ${onSale ? 'pkg-type-recurring' : 'pkg-type-lifetime'}">
          ${onSale ? 'On sale' : 'Not for sale'}
        </div>
        <h3 class="pkg-title">${escapeHtml(p.name)}</h3>
        ${onSale
          ? `<div style="display:flex;flex-direction:column;gap:4px;margin:8px 0;">${options.map(o =>
              `<div style="display:flex;justify-content:space-between;font-size:0.9rem;"><span>${escapeHtml(o.label || (o.months + ' months'))}</span><strong>${fmtUSD(o.price)}</strong></div>`).join('')}</div>`
          : ''}
        <div class="pkg-stats-strip">
          <div>Paying: <strong>${payingNow}</strong>${freeNow ? ` <span class="text-muted">(+${freeNow} free)</span>` : ''}</div>
          <div>Received: <strong>${fmtUSD(earned)}</strong></div>
        </div>
      </div>
    `;
  }).join('');
}

function openEditPackageModal(id, name, price, desc) {
  document.getElementById('editPkgId').value = id;
  document.getElementById('editPkgName').value = name;
  document.getElementById('editPkgPrice').value = price;
  document.getElementById('editPkgDesc').value = desc;
  document.getElementById('modalEditPackage').classList.add('open');
}

// ==========================================
// 4. SUBSCRIPTION TRACKING
// ==========================================
function initSubscriptions() {
  byId('filterSubStatus')?.addEventListener('change', () => renderSubscriptionsTable(state.subscriptions));
  byId('filterSubAccessType')?.addEventListener('change', () => renderSubscriptionsTable(state.subscriptions));
  const body = byId('subscriptionsTableBody');
  openCustomerOnClick(body);
  // Cancel buttons carry only the subscription id; clicks on them don't open the customer.
  body?.addEventListener('click', (e) => {
    const btn = e.target.closest('[data-cancel-sub]');
    if (!btn) return;
    e.stopPropagation();
    cancelSub(btn.dataset.cancelSub);
  }, true);
}

async function loadSubscriptionsData() {
  try {
    const res = await fetch('/api/v1/subscriptions?status_filter=all');
    if (!res.ok) throw new Error('Failed to load subscriptions');
    state.subscriptions = await res.json();
    renderSubscriptionsTable(state.subscriptions);
  } catch (err) {
    console.error('Subscriptions error:', err);
  }
}

const SUB_SHOW = {
  running: s => LIVE_STATUSES.includes(s.status) && s.payment_status === 'Verified',
  soon: s => s.status === 'Expiring Soon' && s.payment_status === 'Verified',
  ended: s => s.status === 'Expired',
  cancelled: s => s.status === 'Cancelled',
  all: () => true
};

function renderSubscriptionsTable(subs) {
  const tbody = byId('subscriptionsTableBody');
  if (!tbody) return;
  const show = SUB_SHOW[byId('filterSubStatus')?.value] || SUB_SHOW.running;
  const kind = byId('filterSubAccessType')?.value || 'all';
  const isFree = s => !(Number(s.amount_paid) > 0);
  const list = (subs || []).filter(show).filter(s => kind === 'all' || (kind === 'free' ? isFree(s) : !isFree(s)));
  setText('subCountSummary', `${list.length} subscription${list.length === 1 ? '' : 's'}`);

  if (!list.length) {
    tbody.innerHTML = '<tr><td colspan="7" class="text-center text-muted">None</td></tr>';
    return;
  }
  tbody.innerHTML = list.map(s => {
    const lifetime = s.status === 'Lifetime' || !s.expiry_date;
    const paid = s.payment_status === 'Verified' && !isFree(s)
      ? `<strong>${fmtUSD(s.amount_paid)}</strong>`
      : (s.payment_status === 'Verified' ? '<span class="badge badge-blue">Free</span>' : paymentBadge(s));
    return `
      <tr data-user="${escapeHtml(s.user_id)}" class="clickable">
        <td><strong>${escapeHtml(s.customer_name || '-')}</strong><div class="cell-sub">${escapeHtml(s.customer_email || '')}</div></td>
        <td>${escapeHtml(s.product_or_package || '-')}</td>
        <td class="nowrap">${escapeHtml(fmtDate(s.start_date))}</td>
        <td class="nowrap">${escapeHtml(lifetime ? 'Never' : fmtDate(s.expiry_date))}</td>
        <td>${getStatusBadge(s.status)}</td>
        <td>${paid}</td>
        <td>${s.status === 'Cancelled' || s.status === 'Expired' ? '' :
          `<button class="btn btn-secondary btn-xs text-red" data-cancel-sub="${escapeHtml(s.id)}">Cancel</button>`}</td>
      </tr>`;
  }).join('');
}

async function cancelSub(subId) {
  if (!confirm('Cancel now? The customer loses this plan.')) return;
  try {
    const res = await fetch(`/api/v1/subscriptions/${encodeURIComponent(subId)}/cancel`, { method: 'POST' });
    if (!res.ok) throw new Error('Could not cancel it');
    showToast('Cancelled', 'info');
    loadSubscriptionsData();
  } catch (err) {
    showToast(escapeHtml(err.message), 'error');
  }
}

// ==========================================
// 5. DAILY & MONTHLY EARNINGS
// ==========================================
function initRevenue() {
  const monthPicker = byId('monthlyMonthPicker');
  if (monthPicker) {
    monthPicker.value = ugDay(new Date()).slice(0, 7);
    monthPicker.addEventListener('change', () => { state.earnAllTime = false; renderEarnings(); });
  }
  byId('earnAllTimeCard')?.addEventListener('click', () => { state.earnAllTime = !state.earnAllTime; renderEarnings(); });
  byId('filterTxProvider')?.addEventListener('change', renderEarnings);
  openCustomerOnClick(byId('allTransactionsTableBody'));
}

// Earnings are worked out from the payments themselves: only finished, real payments count as money.
async function loadRevenueData() {
  if (state.txnsLoaded) renderEarnings();  // what we have, at once; then the latest
  try {
    await refreshTxns();
  } catch (err) {
    console.error('Earnings error:', err);
  }
  renderEarnings();
}

function txnKind(t) {
  if (isRealPayment(t)) return 'paid';
  if (t.payment_status === 'Verified' && isFreeGrant(t)) return 'free';
  if (t.payment_status === 'Pending') return 'pending';
  if (t.payment_status === 'Failed') return 'failed';
  return 'other';
}

function renderEarnings() {
  const month = byId('monthlyMonthPicker')?.value || ugDay(new Date()).slice(0, 7);
  const allTime = !!state.earnAllTime;  // tapping the "All time" box shows everything; picking a month goes back
  const inMonth = (state.txns || []).filter(t => allTime || ugMonthKey(t.transaction_date) === month);

  const everPaid = (state.txns || []).filter(isRealPayment);
  const first = everPaid.map(t => parseServerTime(t.transaction_date)).filter(Boolean).sort((a, b) => a - b)[0];
  if (state.txnsLoaded) {
    setText('earnAllTime', fmtUSD(everPaid.reduce((s, t) => s + paidAmount(t), 0)));
    setText('earnAllTimeHint', first ? `${everPaid.length} payment${everPaid.length === 1 ? '' : 's'} since ${fmtDate(first.toISOString())}` : 'No payments yet');
  }
  byId('earnAllTimeCard')?.setAttribute('aria-pressed', String(allTime));

  const paid = inMonth.filter(isRealPayment);
  const total = paid.reduce((s, t) => s + paidAmount(t), 0);
  const refunds = inMonth.reduce((s, t) => s + (Number(t.refund_amount) || 0), 0);
  const label = allTime ? 'all time' : new Date(`${month}-15T12:00:00Z`).toLocaleDateString('en-GB', { month: 'long', year: 'numeric', timeZone: 'UTC' });

  setText('earnTotal', fmtUSD(total));
  setText('earnCount', `${paid.length} payment${paid.length === 1 ? '' : 's'}${allTime ? ', all time' : ` in ${label}`}`);
  setText('earnPayers', new Set(paid.map(t => t.user_id)).size);
  setText('earnRefunds', fmtUSD(refunds));
  setText('earnFree', inMonth.filter(t => txnKind(t) === 'free').length);

  const group = (keyOf) => {
    const g = {};
    paid.forEach(t => {
      const k = keyOf(t) || 'Other';
      g[k] = g[k] || { n: 0, sum: 0 };
      g[k].n += 1;
      g[k].sum += paidAmount(t);
    });
    return Object.entries(g).sort((a, b) => b[1].sum - a[1].sum);
  };
  const groupRows = (rows) => rows.length
    ? rows.map(([k, v]) => `<tr><td>${escapeHtml(k)}</td><td class="num">${v.n}</td><td class="num"><strong>${fmtUSD(v.sum)}</strong></td></tr>`).join('')
    : '<tr><td colspan="3" class="text-center text-muted">None</td></tr>';
  const planBox = byId('earnByPlan');
  if (planBox) planBox.innerHTML = groupRows(group(t => t.product_or_package));
  const methodBox = byId('earnByMethod');
  if (methodBox) methodBox.innerHTML = groupRows(group(t => t.payment_provider === 'Manual' ? 'Cash / bank' : t.payment_provider));

  const show = byId('filterTxProvider')?.value || 'paid';
  const names = { paid: 'Paid', pending: 'Not finished', failed: 'Failed', free: 'Free access', all: 'All payments' };
  setText('earnPaymentsTitle', `${names[show] || 'Payments'}${allTime ? ', all time' : ` in ${label}`}`);
  const list = show === 'all' ? inMonth : inMonth.filter(t => txnKind(t) === show);
  const body = byId('allTransactionsTableBody');
  if (!body) return;
  body.innerHTML = list.length ? list.map(t => `
    <tr data-user="${escapeHtml(t.user_id || '')}" class="clickable">
      <td class="nowrap">${escapeHtml(fmtWhen(t.transaction_date))}</td>
      <td><strong>${escapeHtml(t.customer_name || 'Customer')}</strong><div class="cell-sub">${escapeHtml(t.customer_email || '')}</div></td>
      <td>${escapeHtml(t.product_or_package || '-')}</td>
      <td class="num"><strong>${txnKind(t) === 'free' ? 'Free' : fmtUSD(txnKind(t) === 'paid' ? paidAmount(t) : t.amount)}</strong></td>
      <td>${escapeHtml(txnKind(t) === 'free' ? 'Console' : (t.payment_provider === 'Manual' ? 'Cash / bank' : (t.payment_provider || '-')))}</td>
      <td>${escapeHtml(countryName(t.country || t.customer_country) || '-')}</td>
      <td>${paymentBadge(t)}</td>
    </tr>`).join('') : '<tr><td colspan="7" class="text-center text-muted">None</td></tr>';
}

// ==========================================
// 7. MODALS CONTROLLER
// ==========================================
function initModals() {
  // Close buttons
  document.getElementById('btnCloseUserDetail')?.addEventListener('click', () => {
    document.getElementById('modalUserDetail').classList.remove('open');
  });

  document.getElementById('btnCloseRecordPayment')?.addEventListener('click', () => {
    document.getElementById('modalRecordPayment').classList.remove('open');
  });
  document.getElementById('btnCancelPayment')?.addEventListener('click', () => {
    document.getElementById('modalRecordPayment').classList.remove('open');
  });

  document.getElementById('btnCloseAddUser')?.addEventListener('click', () => {
    document.getElementById('modalAddUser').classList.remove('open');
  });
  document.getElementById('btnCancelAddUser')?.addEventListener('click', () => {
    document.getElementById('modalAddUser').classList.remove('open');
  });

  document.getElementById('btnCloseEditPackage')?.addEventListener('click', () => {
    document.getElementById('modalEditPackage').classList.remove('open');
  });
  document.getElementById('btnCancelEditPackage')?.addEventListener('click', () => {
    document.getElementById('modalEditPackage').classList.remove('open');
  });

  // Backdrop click-to-close for all modals
  document.querySelectorAll('.modal-backdrop').forEach(backdrop => {
    backdrop.addEventListener('click', (e) => {
      if (e.target === backdrop) {
        backdrop.classList.remove('open');
      }
    });
  });

  // Helper to dynamically populate and synchronize the Record Payment modal
  const setupRecordPaymentModal = async () => {
    const userSelect = document.getElementById('payUserSelect');
    const pkgSelect = document.getElementById('payPackageSelect');
    const amountInput = document.getElementById('payAmountInput');
    const refInput = document.getElementById('payRefInput');

    if (refInput && !refInput.value) {
      refInput.value = `PAY-${Date.now().toString().slice(-6)}`;
    }

    // Ensure packages are loaded
    if (!state.packages || state.packages.length === 0) {
      try {
        const res = await fetch('/api/v1/packages');
        if (res.ok) state.packages = await res.json();
      } catch (err) {
        console.warn('Could not load packages', err);
      }
    }

    if (pkgSelect && state.packages && state.packages.length > 0) {
      pkgSelect.innerHTML = state.packages.map(p => {
        const lifetime = p.billing_type === 'one_time' || p.billing_interval === 'lifetime';
        // Fill in the plan's real 1-month price; the admin can change it to what was actually received.
        const firstOption = Array.isArray(p.options) && p.options.length ? p.options[0] : null;
        const price = firstOption ? Number(firstOption.price) || 0 : 0;
        return `<option value="${escapeHtml(p.id)}" data-price="${price}">${escapeHtml(p.name)}${lifetime ? ' (never ends)' : ''}</option>`;
      }).join('');
    }

    // Ensure users are loaded
    if (!state.users || state.users.length === 0) {
      try {
        const res = await fetch('/api/v1/users');
        if (res.ok) state.users = await res.json();
      } catch (err) {
        console.warn('Could not load users', err);
      }
    }

    if (userSelect && state.users && state.users.length > 0) {
      userSelect.innerHTML = '<option value="">Choose…</option>' + 
        state.users.map(u => `<option value="${escapeHtml(u.id)}">${escapeHtml(u.full_name)} (${escapeHtml(u.smart_ease_account_id || u.email || u.id)})</option>`).join('');
    }

    // Auto-update amount field when package is chosen
    const syncAmount = () => {
      if (!pkgSelect || !amountInput) return;
      const opt = pkgSelect.selectedOptions[0];
      if (opt && opt.dataset.price) {
        amountInput.value = parseFloat(opt.dataset.price).toFixed(2);
      }
    };
    syncAmount();
    pkgSelect?.removeEventListener('change', syncAmount);
    pkgSelect?.addEventListener('change', syncAmount);
  };

  // Open Record Payment Modal
  document.getElementById('btnRecordPayment')?.addEventListener('click', async () => {
    await setupRecordPaymentModal();
    document.getElementById('modalRecordPayment').classList.add('open');
  });

  // Open Add Customer Modal
  document.getElementById('btnAddUserModal')?.addEventListener('click', () => {
    document.getElementById('modalAddUser').classList.add('open');
  });

  // Record Payment Form Submit
  document.getElementById('formRecordPayment')?.addEventListener('submit', async (e) => {
    e.preventDefault();
    const userId = document.getElementById('payUserSelect').value;
    const packageId = document.getElementById('payPackageSelect').value;
    const provider = document.getElementById('payProviderSelect').value;
    const amount = provider === 'Admin Grant' ? 0 : (parseFloat(document.getElementById('payAmountInput').value) || 0);
    const daysRaw = document.getElementById('payDaysInput')?.value.trim();
    const days = daysRaw ? parseInt(daysRaw, 10) : null;
    const ref = document.getElementById('payRefInput').value || `PAY-${Date.now().toString().slice(-6)}`;

    if (!userId) {
      showToast('Choose a customer', 'error');
      return;
    }
    // A payment must have the real amount received; $0 is only for free access.
    if (provider !== 'Admin Grant' && !(amount > 0)) {
      showToast('Enter the amount, or choose "Free"', 'error');
      return;
    }

    try {
      const res = await fetch('/api/v1/subscriptions', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          user_id: userId,
          package_id: packageId,
          amount: amount,
          days: days,
          payment_provider: provider,
          transaction_reference: ref
        })
      });
      if (!res.ok) {
        const errData = await res.json().catch(() => ({}));
        throw new Error(errData.detail || 'Failed to record subscription payment');
      }
      showToast(days ? `Saved, ${days} days` : 'Saved', 'success');
      document.getElementById('modalRecordPayment').classList.remove('open');
      document.getElementById('formRecordPayment').reset();
      loadDashboardData();
      loadUsersData();
      loadSubscriptionsData();
      loadRevenueData();
    } catch (err) {
      showToast(err.message, 'error');
    }
  });

  // Add Customer Form Submit
  document.getElementById('formAddUser')?.addEventListener('submit', async (e) => {
    e.preventDefault();
    const fullName = document.getElementById('addFullName').value;
    const email = document.getElementById('addEmail').value;
    const accountId = document.getElementById('addAccountId').value;
    const prod = document.getElementById('addProductOwned').value;

    try {
      const res = await fetch('/api/v1/users', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          full_name: fullName,
          email: email,
          smart_ease_account_id: accountId,
          product_owned: prod
        })
      });
      if (!res.ok) throw new Error('Failed to register customer');
      showToast('Customer added', 'success');
      document.getElementById('modalAddUser').classList.remove('open');
      document.getElementById('formAddUser').reset();
      loadUsersData();
      loadDashboardData();
    } catch (err) {
      showToast(err.message, 'error');
    }
  });

  // Edit Package Form Submit
  document.getElementById('formEditPackage')?.addEventListener('submit', async (e) => {
    e.preventDefault();
    const pkgId = document.getElementById('editPkgId').value;
    const name = document.getElementById('editPkgName').value;
    const price = parseFloat(document.getElementById('editPkgPrice').value);
    const desc = document.getElementById('editPkgDesc').value;

    try {
      const res = await fetch(`/api/v1/packages/${pkgId}`, {
        method: 'PUT',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ name, price, description: desc })
      });
      if (!res.ok) throw new Error('Failed to update package');
      showToast('Saved', 'success');
      document.getElementById('modalEditPackage').classList.remove('open');
      loadPackagesData();
      loadDashboardData();
    } catch (err) {
      showToast(err.message, 'error');
    }
  });
}

// Utility: Debounce
function debounce(func, wait) {
  let timeout;
  return function executedFunction(...args) {
    const later = () => {
      clearTimeout(timeout);
      func(...args);
    };
    clearTimeout(timeout);
    timeout = setTimeout(later, wait);
  };
}

// Utility: Escape HTML
function escapeHtml(str) {
  if (!str) return '';
  return String(str)
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;')
    .replace(/'/g, '&#039;');
}


// ==========================================
// LIVE LOGIN ACTIVITY (real-time feed + alerts)
// ==========================================
const loginState = { seen: new Set(), primed: false };

function loginMethodBadge(m) {
  const v = String(m || 'email').toLowerCase();
  if (v.includes('google')) return '<span class="badge badge-blue">Google</span>';
  return '<span class="badge badge-neutral">Email</span>';
}

async function loadRecentLogins() {
  const body = document.getElementById('activityBody');
  try {
    const res = await fetch('/api/v1/logins/recent?limit=25');
    if (!res.ok) throw new Error('HTTP ' + res.status);
    const data = await res.json();
    const logins = data.logins || [];

    // Toast + notification for brand-new logins (skip the first load)
    const fresh = logins.filter(l => l.id && !loginState.seen.has(l.id));
    logins.forEach(l => l.id && loginState.seen.add(l.id));
    if (loginState.primed && fresh.length) {
      fresh.slice(0, 3).forEach(l => {
        showToast(`${escapeHtml(l.full_name || l.email)} signed in to ${escapeHtml(appShort(l.product) || 'an app')}`, 'success');
        try {
          if ('Notification' in window && Notification.permission === 'granted') {
            new Notification('Smart Ease – New Login', { body: `${l.full_name || l.email} signed in to ${l.product || 'app'} on ${l.device_hostname || 'a device'}` });
          }
        } catch (e) {}
      });
    }
    const firstLoad = !loginState.primed;
    loginState.primed = true;
    state.logins = logins;
    renderActivity(firstLoad ? null : new Set(fresh.map(f => f.id)));
  } catch (err) {
    if (body && !loginState.primed) {
      body.innerHTML = `<tr><td colspan="4" class="text-center text-muted">Could not load. Trying again…</td></tr>`;
    }
  }
}

async function loadUserLoginHistory(userId) {
  const box = document.getElementById('mudLoginHistory');
  if (!box) return;
  box.innerHTML = '<h4 class="cust-heading">Sign-ins</h4><div class="text-muted" style="font-size:0.85rem;">Loading…</div>';
  try {
    const res = await fetch(`/api/v1/users/${encodeURIComponent(userId)}/logins?limit=15`);
    const data = await res.json();
    const rows = data.logins || [];
    box.innerHTML = `
      <h4 class="cust-heading">Sign-ins</h4>
      <div class="table-responsive"><table class="data-table">
        <thead><tr><th>When</th><th>App</th><th>Computer</th><th>How</th></tr></thead>
        <tbody>${rows.length ? rows.map(l => `
          <tr>
            <td class="nowrap">${escapeHtml(fmtWhen(l.login_time))}</td>
            <td>${escapeHtml(appShort(l.product) || '-')}</td>
            <td><code>${escapeHtml(l.device_hostname || 'Unknown')}</code></td>
            <td>${loginMethodBadge(l.auth_method)}</td>
          </tr>`).join('') : '<tr><td colspan="4" class="text-center text-muted">No sign-ins yet</td></tr>'}
        </tbody></table></div>`;
  } catch (e) {
    box.innerHTML = '';
  }
}

// Computers the account is used on (two-computer limit), with a button to free a slot.
async function loadUserDevices(userId) {
  const box = document.getElementById('mudDevices');
  if (!box) return;
  try {
    const res = await fetch(`/api/v1/users/${encodeURIComponent(userId)}/devices`);
    if (!res.ok) throw new Error('HTTP ' + res.status);
    const data = await res.json();
    const rows = data.devices || [];
    const active = rows.filter(d => !d.stale).length;
    box.innerHTML = `
      <h4 class="cust-heading">Computers <span class="text-muted" style="font-weight:400;">${active} of ${data.max} in use</span></h4>
      <div class="text-hint" style="margin-bottom:8px;">Freed after sign-out or ${data.staleDays} days unused</div>
      <div class="table-responsive"><table class="data-table">
        <thead><tr><th>Computer</th><th>Last app</th><th>Last used</th><th></th></tr></thead>
        <tbody>${rows.length ? rows.map(d => `
          <tr style="${d.stale ? 'opacity:0.55;' : ''}">
            <td><code>${escapeHtml(d.device_name || d.device_key)}</code>${d.stale ? ' <span class="badge badge-neutral">Not counted</span>' : ''}</td>
            <td>${escapeHtml(appShort(d.last_product) || '-')}</td>
            <td class="nowrap">${escapeHtml(fmtWhen(d.last_seen))}</td>
            <td><button class="btn btn-secondary btn-sm" data-remove-device="${escapeHtml(d.device_key)}">Remove</button></td>
          </tr>`).join('') : '<tr><td colspan="4" class="text-center text-muted">No computers yet</td></tr>'}
        </tbody></table></div>`;
    box.querySelectorAll('[data-remove-device]').forEach(btn => btn.addEventListener('click', async () => {
      const device = btn.dataset.removeDevice;
      if (!confirm(`Remove "${device}"?`)) return;
      try {
        const r = await fetch(`/api/v1/users/${encodeURIComponent(userId)}/devices/remove`, {
          method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ device })
        });
        if (!r.ok) throw new Error((await r.json().catch(() => ({}))).detail || 'Could not remove the computer');
        showToast('Removed', 'success');
        loadUserDevices(userId);
      } catch (e) {
        showToast(e.message, 'error');
      }
    }));
  } catch (e) {
    box.innerHTML = '';
  }
}

// Hook login history and computers into the customer profile modal
if (typeof openUserDetail === 'function') {
  const _origOpenUserDetail = openUserDetail;
  openUserDetail = async function (userId) {
    await _origOpenUserDetail(userId);
    loadUserDevices(userId);
    loadUserLoginHistory(userId);
  };
}

// ---- Live: one open request; the server looks every second and answers when something changes ----
const live = { run: 0, last: 0, snap: null };

function notifyAdmin(title, body) {
  try {
    if ('Notification' in window && Notification.permission === 'granted') new Notification(title, { body });
  } catch (_) {}
}

function showLiveBadge(on) {
  const badge = byId('loginLiveBadge');
  if (!badge) return;
  badge.className = `badge ${on ? 'badge-online' : 'badge-warning'}`;
  badge.innerHTML = on ? '<span class="pulse-dot"></span> Live' : 'Reconnecting…';
}

function showPayAlert(lp) {
  const box = byId('payAlert');
  if (!box || !lp) return;
  if (lp.down && box.hidden && live.snap) notifyAdmin('Card payments are not working', lp.problem);
  setText('payAlertText', lp.down ? `${lp.problem} · since ${fmtWhen(lp.since)}` : '');
  box.hidden = !lp.down;
}

async function applyLive(snap) {
  const old = live.snap;
  showPayAlert(snap.livepay);
  state.online = snap.online;
  if (!old) { live.snap = snap; renderDashboard(); renderOnlineList(snap.online); renderOnlineByApp(snap.online); return; }
  const changed = Object.keys(snap.parts).filter(k => snap.parts[k] !== old.parts[k]);
  const jobs = [];
  if (changed.includes('payments')) {
    const before = new Set((state.txns || []).filter(isRealPayment).map(t => t.id));
    const known = state.txnsLoaded;
    jobs.push(refreshTxns().then(() => {
      if (!known) return;
      state.txns.filter(t => isRealPayment(t) && !before.has(t.id)).slice(0, 3).forEach(t => {
        const text = `${t.customer_name || t.customer_email || 'A customer'} paid ${fmtUSD(paidAmount(t))} for ${t.product_or_package || 'a plan'}`;
        showToast(escapeHtml(text), 'success');
        notifyAdmin('New payment', text);
      });
    }));
  }
  if (changed.includes('customers') || changed.includes('plans')) jobs.push(refreshUsers());
  if (changed.includes('logins')) jobs.push(loadRecentLogins());
  await Promise.all(jobs);  // if one fails, the old version is kept, so it is asked for again
  live.snap = snap;
  const now = new Set(snap.online.map(u => u.id));
  (state.allUsers || []).forEach(u => { u.is_online = now.has(u.id); });
  if (state.currentTab === 'dashboard') renderDashboard();
  else if (state.currentTab === 'users') showUsers();
  else if (state.currentTab === 'revenue' && changed.includes('payments')) renderEarnings();
  else if (state.currentTab === 'subscriptions' && changed.includes('plans')) loadSubscriptionsData();
}

async function startLive() {
  const run = ++live.run;  // a newer loop replaces this one
  let wait = 1000;
  while (run === live.run) {
    try {
      const res = await fetch(`/api/v1/admin/live?v=${live.snap ? live.snap.version : ''}`);
      if (run !== live.run) return;
      if (res.status === 401 || res.status === 403) return;  // signed out: the sign-in form is showing
      if (!res.ok) throw new Error('HTTP ' + res.status);
      const snap = await res.json();
      live.last = Date.now();
      showLiveBadge(true);
      if (!live.snap || snap.version !== live.snap.version) await applyLive(snap);
      wait = 1000;
    } catch (err) {
      if (run !== live.run) return;
      showLiveBadge(false);
      await new Promise(r => setTimeout(r, wait));
      wait = Math.min(wait * 2, 30000);
    }
  }
}

document.addEventListener('DOMContentLoaded', () => {
  try {
    if ('Notification' in window && Notification.permission === 'default') Notification.requestPermission();
  } catch (e) {}
  loadRecentLogins();
  startLive();
  byId('btnPayFixed')?.addEventListener('click', async () => {
    const res = await fetch('/api/v1/admin/livepay/fixed', { method: 'POST' });
    if (res.ok) byId('payAlert').hidden = true;
  });
  // Coming back to the console (e.g. from another app on the phone) shows the latest at once.
  document.addEventListener('visibilitychange', () => {
    if (document.hidden) return;
    if (!live.last || Date.now() - live.last < 40000) return;  // still connected: nothing was missed
    startLive();
  });
});
