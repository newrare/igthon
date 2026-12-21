// Dashboard live-update engine, toasts, modals, and trading actions.
// Extracted from the rendered inline <script> of the former shell.py.
// ── Toast notifications ─────────────────────────────────────────────────────
const _TOAST_ICONS = { success:'circle-check', error:'circle-x', warning:'alert-circle', info:'info' };
const _TOAST_SVG = {
    'circle-check':  '<svg xmlns="http://www.w3.org/2000/svg" width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="12" r="10"/><path d="m9 12 2 2 4-4"/></svg>',
    'circle-x':      '<svg xmlns="http://www.w3.org/2000/svg" width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="12" r="10"/><path d="m15 9-6 6M9 9l6 6"/></svg>',
    'alert-circle':  '<svg xmlns="http://www.w3.org/2000/svg" width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="12" r="10"/><line x1="12" y1="8" x2="12" y2="12"/><line x1="12" y1="16" x2="12.01" y2="16"/></svg>',
    'info':          '<svg xmlns="http://www.w3.org/2000/svg" width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="12" r="10"/><path d="M12 16v-4M12 8h.01"/></svg>'
};

function showToast(title, msg, type) {
    type = type || 'info';
    let container = document.getElementById('toast-container');
    if (!container) {
        container = document.createElement('div');
        container.id = 'toast-container';
        document.body.appendChild(container);
    }
    const icon = _TOAST_SVG[_TOAST_ICONS[type]] || _TOAST_SVG['info'];
    const toast = document.createElement('div');
    toast.className = 'toast toast-' + type;
    toast.innerHTML =
        '<span class="toast-icon">' + icon + '</span>'
        + '<div class="toast-body">'
        + (title ? '<div class="toast-title">' + title + '</div>' : '')
        + (msg   ? '<div class="toast-msg">'   + msg   + '</div>' : '')
        + '</div>';
    container.appendChild(toast);
    const timer = setTimeout(function() { _dismissToast(toast); }, 4500);
    toast.addEventListener('click', function() { clearTimeout(timer); _dismissToast(toast); });
}

function _dismissToast(toast) {
    toast.classList.add('toast-out');
    toast.addEventListener('animationend', function() { toast.remove(); }, { once: true });
}

// ── Collapse state persistence ──────────────────────────────────────────────
const STORAGE_KEY = 'ig_sections_v1';

function _loadState() {
    try { return JSON.parse(localStorage.getItem(STORAGE_KEY) || '{}'); }
    catch { return {}; }
}

function _saveState(sid, collapsed) {
    const s = _loadState();
    s[sid] = collapsed;
    localStorage.setItem(STORAGE_KEY, JSON.stringify(s));
}

function _toggleSection(header) {
    const body = header.nextElementSibling;
    const btn  = header.querySelector('.section-toggle');
    if (!body || !btn) return;
    const collapsed = body.classList.toggle('collapsed');
    btn.textContent = collapsed ? '+' : '−';
    if (header.dataset.sid) _saveState(header.dataset.sid, collapsed);
}

// Event delegation — handles both existing and dynamically added headers
document.addEventListener('click', function(e) {
    const header = e.target.closest('.section-header');
    if (header) _toggleSection(header);
});

// Restore collapse state from localStorage before first paint
document.addEventListener('DOMContentLoaded', function() {
    const saved = _loadState();
    document.querySelectorAll('.section-header[data-sid]').forEach(function(header) {
        const sid = header.dataset.sid;
        if (saved[sid]) {
            const body = header.nextElementSibling;
            const btn  = header.querySelector('.section-toggle');
            if (body) body.classList.add('collapsed');
            if (btn)  btn.textContent = '+';
        }
    });
});

// ── Job mode switches (Actions section) ─────────────────────────────────────
// Each job toggles between automatic (scheduled) and manual (paused, Run-only).
// State changes only on user action, so the switches are not touched by the
// 2 s live poll — that would fight with mid-toggle interaction.
function _applyJobModeUI(card, auto) {
    const runBtn    = card.querySelector('.run-btn');
    const modeLabel = card.querySelector('.action-card-mode');
    if (runBtn) runBtn.style.display = auto ? 'none' : '';
    if (modeLabel) {
        modeLabel.textContent = auto ? 'Automatic' : 'Manual';
        modeLabel.className   = 'action-card-mode ' + (auto ? 'auto' : 'manual');
    }
    card.classList.toggle('is-auto', auto);
}

async function toggleJobMode(action, cb) {
    const auto = cb.checked;
    const card = cb.closest('.action-card');
    cb.disabled = true;
    try {
        const res = await fetch('/api/jobs/' + action + '/' + (auto ? 'auto' : 'manual'), { method: 'POST' });
        if (res.ok) {
            _applyJobModeUI(card, auto);
            showToast(action.replace(/_/g, ' '), auto ? 'Now automatic' : 'Now manual', auto ? 'success' : 'info');
        } else {
            cb.checked = !auto;  // revert on failure
            showToast(action.replace(/_/g, ' '), 'Failed to change mode', 'error');
        }
    } catch (e) {
        cb.checked = !auto;
        showToast(action.replace(/_/g, ' '), 'Network error', 'error');
    } finally {
        cb.disabled = false;
    }
}

// The open / stop / close selection is set in .env (the single source of truth)
// and shown read-only in the title bar — there is no runtime switching here.

// General pause-all / resume-all — flips every job at once.
async function setAllJobs(auto, btn) {
    btn.disabled = true;
    try {
        const res = await fetch(auto ? '/api/bot/resume' : '/api/bot/pause', { method: 'POST' });
        if (res.ok) {
            document.querySelectorAll('.action-card[data-action]').forEach(function(card) {
                const cb = card.querySelector('.switch input');
                if (cb) cb.checked = auto;
                _applyJobModeUI(card, auto);
            });
            showToast(auto ? 'All jobs automatic' : 'All jobs manual', null, auto ? 'success' : 'warning');
        } else {
            showToast('Error', 'Failed to switch all jobs', 'error');
        }
    } catch (e) {
        showToast('Error', 'Network error', 'error');
    } finally {
        btn.disabled = false;
    }
}

// ── Auto-open switch (merged into the title bar) ─────────────────────────────
// Authorises or blocks every AUTOMATIC opening for the current day, whatever the
// entry strategy selected in .env. Open positions keep running and the manual
// Buy / Sell buttons stay usable. The title bar itself is the switch: it turns
// green when openings are allowed and red when they are blocked.
//
// The bar is server-rendered on every poll (_render_title_bar), which stays the
// source of truth; the strings below mirror it only so the flip is instant
// instead of waiting for the next poll — and so the bar still updates when live
// refreshes are paused.
const AUTOOPEN_TEXT = {
    on: {
        state:  'Openings allowed',
        btn:    '<i data-lucide="hand" class="lc-icon"></i> Block for today',
    },
    off: {
        state:  'Openings blocked',
        btn:    '<i data-lucide="play" class="lc-icon"></i> Allow openings',
    },
};

function _applyAutoOpenUI(allowed) {
    const banner = document.getElementById('autoopen-banner');
    if (!banner) return;
    const text = AUTOOPEN_TEXT[allowed ? 'on' : 'off'];
    banner.classList.toggle('autoopen-on', allowed);
    banner.classList.toggle('autoopen-off', !allowed);
    const icon = banner.querySelector('.autoopen-icon');
    const wrap = document.getElementById('autoopen-state');
    const btn  = document.getElementById('autoopen-btn');
    // The state has no wording of its own in the bar (space): the lock icon and
    // the bar colour carry it, its wrapper's tooltip spells it out.
    if (wrap) wrap.title = text.state;
    // lucide swaps <i data-lucide> for an inline <svg>, so the icon element must
    // be rebuilt (not just re-attributed) and re-rendered.
    if (icon) icon.outerHTML = '<i data-lucide="' + (allowed ? 'unlock' : 'lock') + '" class="lc-icon autoopen-icon"></i>';
    if (btn) btn.innerHTML = text.btn;
    lucide.createIcons();
}

async function toggleAutoOpen(btn) {
    const banner  = document.getElementById('autoopen-banner');
    // Currently allowed → the button blocks; currently blocked → it re-allows.
    const allowed = banner && banner.classList.contains('autoopen-on');
    const target  = !allowed;
    btn.disabled  = true;
    try {
        const res = await fetch('/api/auto-open/' + (target ? 'on' : 'off'), { method: 'POST' });
        if (res.ok) {
            _applyAutoOpenUI(target);
            showToast(
                target ? 'Auto-open allowed' : 'Auto-open blocked for today',
                target ? 'The bot may open new positions again'
                       : 'No new automatic opening today — open positions keep running',
                target ? 'success' : 'warning',
            );
        } else {
            showToast('Auto-open', 'Failed to change the setting', 'error');
        }
    } catch (e) {
        showToast('Auto-open', 'Network error', 'error');
    } finally {
        btn.disabled = false;
    }
}

// ── End day (close everything now + block any further opening) ───────────────
// The hard stop: force-closes EVERY open position at market price and blocks
// automatic openings for the rest of the day. Irreversible on the position side,
// so it always asks first.
async function endDay(btn) {
    if (!confirm('End the day now?\n\nEvery open position is closed immediately at '
                 + 'market price and the bot stops opening new ones today.')) return;
    const label = btn.innerHTML;
    btn.disabled  = true;
    btn.innerHTML = '<i data-lucide="loader-circle" class="lc-icon lc-spin"></i> Closing…';
    lucide.createIcons();
    try {
        const res  = await fetch('/api/end-day', { method: 'POST' });
        const data = await res.json();
        if (res.ok) {
            _applyAutoOpenUI(false);
            const closed = data.closed || 0;
            showToast(
                'Day ended',
                closed + ' position' + (closed === 1 ? '' : 's') + ' closed — no further opening today',
                'warning',
            );
        } else {
            showToast('End day', data.error || 'Failed to end the day', 'error');
        }
    } catch (e) {
        showToast('End day', 'Network error', 'error');
    } finally {
        // A poll may have re-rendered the title bar (and with it this button)
        // while the close was running — restore the live node, not the orphan.
        const live = document.getElementById('endday-btn') || btn;
        live.disabled  = false;
        live.innerHTML = label;
        lucide.createIcons();
    }
}

// ── Live fragment polling (single request → in-place section updates) ────────
// One request every POLL_INTERVAL returns the HTML for every dynamic region.
// Only the fragments whose markup actually changed are swapped into the DOM, so
// there is no full-page reload, no scroll jump and no lost UI state.
const PAUSE_KEY     = 'ig_refresh_paused';
const POLL_INTERVAL = 1000; // ms
const LIVE_STAMPS   = ['refresh-kpi', 'refresh-market', 'refresh-day', 'refresh-queue', 'refresh-epics', 'refresh-positions', 'refresh-closed', 'refresh-epic-result', 'refresh-actions', 'refresh-signals', 'refresh-logs'];
const btnPause  = document.getElementById('btn-pause');
const footer    = document.getElementById('footer-refresh');

const LOGS_PAUSE_KEY = 'ig_logs_paused';

let _paused      = localStorage.getItem(PAUSE_KEY) === 'true';
let _logsPaused  = localStorage.getItem(LOGS_PAUSE_KEY) === 'true';
let _pendingLogs = null;
let _timeoutId   = null;
let _polling     = false;
const _lastFrags = {};

function _stamp(id, value) {
    const el = document.getElementById(id);
    if (el) el.textContent = value;
}

function _applyPauseUI() {
    if (_paused) {
        btnPause.innerHTML = '<i data-lucide="play" class="lc-icon"></i> Resume';
        btnPause.classList.add('paused');
        footer.textContent   = 'Live updates paused';
    } else {
        btnPause.innerHTML = '<i data-lucide="pause" class="lc-icon"></i> Pause';
        btnPause.classList.remove('paused');
        footer.textContent   = 'Live — updating every 2 s';
    }
    lucide.createIcons();
}

function togglePause() {
    _paused = !_paused;
    localStorage.setItem(PAUSE_KEY, _paused ? 'true' : 'false');
    if (_paused) {
        if (_timeoutId) clearTimeout(_timeoutId);
        _applyPauseUI();
    } else {
        _applyPauseUI();
        _poll();  // resume immediately
    }
}

// Per-section pause for the server logs — freezes only that section so the
// rest of the dashboard keeps refreshing while the user reads the log stream.
function _applyLogsPauseUI() {
    const btn = document.getElementById('btn-logs-pause');
    if (!btn) return;
    if (_logsPaused) {
        btn.innerHTML = '<i data-lucide="play" class="lc-icon"></i> Resume';
        btn.classList.add('paused');
    } else {
        btn.innerHTML = '<i data-lucide="pause" class="lc-icon"></i> Pause';
        btn.classList.remove('paused');
    }
    lucide.createIcons();
}

function toggleLogsPause(event) {
    if (event) event.stopPropagation();  // don't collapse the section
    _logsPaused = !_logsPaused;
    localStorage.setItem(LOGS_PAUSE_KEY, _logsPaused ? 'true' : 'false');
    _applyLogsPauseUI();
    // On resume, flush the freshest markup captured while paused (if any).
    if (!_logsPaused && _pendingLogs !== null) {
        const el = document.getElementById('frag-logs_section');
        if (el) {
            el.innerHTML = _pendingLogs;
            _lastFrags['logs_section'] = _pendingLogs;
            lucide.createIcons();
            _reapplyLogFilter();
        }
        _pendingLogs = null;
    }
}

// Swap only the fragments whose HTML actually changed since the last poll.
function _applyFragments(frags) {
    let changed = false;
    for (const id in frags) {
        // Hold the server-log section frozen while the user is reading it; keep
        // the freshest markup aside so resuming shows the latest without a wait.
        if (id === 'logs_section' && _logsPaused) {
            _pendingLogs = frags[id];
            continue;
        }
        const el = document.getElementById('frag-' + id);
        if (!el) continue;
        if (_lastFrags[id] !== frags[id]) {
            el.innerHTML   = frags[id];
            _lastFrags[id] = frags[id];
            changed = true;
        }
    }
    if (changed) lucide.createIcons();
    // A swapped fragment comes back in the server's own order, which would wipe
    // the column the user clicked to sort on (the market table re-renders every
    // second). Re-apply the active sorts so the chosen order — and the chart
    // carousel order derived from it — survives every refresh.
    if (changed && typeof window.reapplyTableSorts === 'function') {
        window.reapplyTableSorts();
    }
    _reapplyLogFilter();
}

function _scheduleNextPoll() {
    if (_timeoutId) clearTimeout(_timeoutId);
    _timeoutId = setTimeout(_poll, POLL_INTERVAL);
}

async function _poll() {
    if (_paused || _polling) return;
    _polling = true;
    try {
        const ctrl = new AbortController();
        const t    = setTimeout(() => ctrl.abort(), 5000);
        const res  = await fetch('/api/dashboard-fragments', { signal: ctrl.signal });
        clearTimeout(t);
        if (res.ok) {
            const data = await res.json();
            _applyFragments(data.fragments || {});
            _handleSignals(data.signals || []);
            const st = data.server_time || '';
            LIVE_STAMPS.forEach(function(id) { _stamp(id, st); });
        }
    } catch (_) {}
    finally {
        _polling = false;
        if (!_paused) _scheduleNextPoll();
    }
}

// Stamp every live section with the page-load time so no "updated —" placeholder
// survives until the first poll answers.
(function _initStamps() {
    const t = new Date().toLocaleTimeString('fr-FR', { hour12: false });
    LIVE_STAMPS.forEach(function(id) { _stamp(id, t); });
})();

_applyPauseUI();
_applyLogsPauseUI();
if (!_paused) {
    _scheduleNextPoll();
}

// ── Entry signals — desktop notifications for the opens the bot proposes ─────
// OPEN_MODE=notify hands every validated entry intent to the user instead of
// ordering it. The dashboard poll carries the pending list; each id notifies
// exactly once, whatever the tab's state, so a signal cannot be missed by
// looking away — and clicking the notification brings the chart up on that epic.
const _SEEN_SIGNALS_KEY = 'ig_seen_signals_v1';
let _seenSignals = new Set();

(function _loadSeenSignals() {
    // Persisted per browser: a page reload must not re-notify signals the user
    // has already been shown (the server list is still pending until its TTL).
    try {
        const raw = JSON.parse(sessionStorage.getItem(_SEEN_SIGNALS_KEY) || '[]');
        if (Array.isArray(raw)) _seenSignals = new Set(raw);
    } catch (_) {}
})();

function _rememberSignal(id) {
    _seenSignals.add(id);
    try {
        sessionStorage.setItem(_SEEN_SIGNALS_KEY, JSON.stringify([..._seenSignals]));
    } catch (_) {}
}

// ── Signal chime ────────────────────────────────────────────────────────────
// The page plays its own sound rather than relying on the desktop notification
// to make one: a web notification is silent unless the OS is configured to sound
// for this browser, which is off by default on macOS — so "notified" would mean
// "a banner I did not see". Synthesised with WebAudio (no asset to load, no
// network, works with the tab in the background) and pitched by direction:
// rising for a BUY, falling for a SELL, so the side is audible without looking.
const SOUND_KEY = 'ig_signal_sound';
let _soundEnabled = localStorage.getItem(SOUND_KEY) !== 'off';
let _audioCtx = null;

function _ensureAudio() {
    if (_audioCtx) return _audioCtx;
    const Ctx = window.AudioContext || window.webkitAudioContext;
    if (!Ctx) return null;
    try { _audioCtx = new Ctx(); } catch (_) { return null; }
    return _audioCtx;
}

// Browsers start every AudioContext suspended until a user gesture authorises
// audio. A signal can land hours after the page was opened, so the context is
// unlocked (and re-resumed, the browser may suspend it again) on any click.
['click', 'keydown', 'pointerdown', 'touchstart'].forEach(function(evt) {
    document.addEventListener(evt, function() {
        const ctx = _ensureAudio();
        if (ctx && ctx.state === 'suspended') ctx.resume().catch(function() {});
        _refreshAlertStatus();
    }, true);
});

// How loud and how insistent the chime is. A single quiet sine was easy to miss
// from another room, so each note now carries its own octave above (a harmonic
// reads much louder than a pure tone at the same gain) and the whole two-note
// motif repeats CHIME_REPEATS times. A compressor sits between the notes and the
// output so stacking partials raises loudness without ever clipping.
const CHIME_REPEATS     = 3;      // motif plays three times in a row
const CHIME_MOTIF_GAP   = 0.62;   // seconds between the start of two repeats
const CHIME_NOTE_GAP    = 0.16;   // seconds between the two notes of a motif
const CHIME_PEAK_GAIN   = 0.85;   // fundamental peak (compressor keeps it clean)
const CHIME_HARM_GAIN   = 0.34;   // octave above, adds presence not volume alone

function _chimeOutput(ctx) {
    if (ctx._igChimeOut) return ctx._igChimeOut;
    let out;
    try {
        const comp = ctx.createDynamicsCompressor();
        comp.threshold.setValueAtTime(-12, ctx.currentTime);
        comp.ratio.setValueAtTime(12, ctx.currentTime);
        comp.attack.setValueAtTime(0.003, ctx.currentTime);
        comp.release.setValueAtTime(0.25, ctx.currentTime);
        comp.connect(ctx.destination);
        out = comp;
    } catch (_) {
        out = ctx.destination;
    }
    ctx._igChimeOut = out;
    return out;
}

function _chimeNote(ctx, dest, freq, at, peak, type) {
    const osc  = ctx.createOscillator();
    const gain = ctx.createGain();
    osc.type = type;
    osc.frequency.setValueAtTime(freq, at);
    gain.gain.setValueAtTime(0.0001, at);
    gain.gain.exponentialRampToValueAtTime(peak, at + 0.02);
    gain.gain.exponentialRampToValueAtTime(0.0001, at + 0.38);
    osc.connect(gain).connect(dest);
    osc.start(at);
    osc.stop(at + 0.4);
}

function playSignalChime(direction) {
    if (!_soundEnabled) return;
    const ctx = _ensureAudio();
    if (!ctx) return;
    if (ctx.state === 'suspended') ctx.resume().catch(function() {});
    // Two notes, 160 ms apart: a chime, not a beep. Each is a fast attack and an
    // exponential decay so it reads as a bell and never clicks, and is pitched by
    // direction: rising for a BUY, falling for a SELL.
    const notes = (direction === 'SELL') ? [880, 587] : [587, 880];
    const dest  = _chimeOutput(ctx);
    const t0    = ctx.currentTime + 0.01;
    for (let r = 0; r < CHIME_REPEATS; r++) {
        const base = t0 + r * CHIME_MOTIF_GAP;
        notes.forEach(function(freq, i) {
            const at = base + i * CHIME_NOTE_GAP;
            _chimeNote(ctx, dest, freq,       at, CHIME_PEAK_GAIN, 'sine');
            _chimeNote(ctx, dest, freq * 2,   at, CHIME_HARM_GAIN, 'triangle');
        });
    }
}

function _soundToggleLabel(btn) {
    if (!btn) return;
    btn.innerHTML = '<i data-lucide="' + (_soundEnabled ? 'volume-2' : 'volume-x')
                  + '" class="lc-icon"></i> ' + (_soundEnabled ? 'Sound on' : 'Sound off');
    btn.title = _soundEnabled
        ? 'A chime plays on every new entry signal (click to mute)'
        : 'Signals are silent (click to unmute)';
    if (window.lucide) lucide.createIcons();
}

function toggleSignalSound(btn) {
    _soundEnabled = !_soundEnabled;
    try { localStorage.setItem(SOUND_KEY, _soundEnabled ? 'on' : 'off'); } catch (_) {}
    _soundToggleLabel(btn);
    // Play it back immediately: the click is also the gesture that unlocks the
    // audio context, so turning the sound on proves it actually works.
    if (_soundEnabled) playSignalChime('BUY');
    _refreshAlertStatus();
}

// ── Alert status — say out loud what is actually armed ──────────────────────
// Every part of this chain can be off for a reason the page can see (permission
// never granted, audio not yet unlocked by a click, stream disconnected). Left
// implicit, a silent dashboard is indistinguishable from a quiet market, so the
// section states its own readiness instead of letting the user guess.
let _streamState = 'connecting';

function _refreshAlertStatus() {
    const el = document.getElementById('signal-alert-status');
    if (!el) return;
    const bits = [];
    const perm = ('Notification' in window) ? Notification.permission : 'unsupported';
    if (perm === 'granted')      bits.push(['ok',   'desktop notifications on']);
    else if (perm === 'denied')  bits.push(['bad',  'notifications blocked by the browser']);
    else if (perm === 'default') bits.push(['warn', 'notifications not allowed yet — click Notifications']);
    else                         bits.push(['bad',  'this browser has no desktop notifications']);

    if (!_soundEnabled)                      bits.push(['warn', 'sound muted']);
    else if (!_audioCtx)                     bits.push(['warn', 'sound armed on your first click']);
    else if (_audioCtx.state === 'running')  bits.push(['ok',   'sound on']);
    else                                     bits.push(['warn', 'sound waiting for a click on the page']);

    if (_streamState === 'open')      bits.push(['ok',   'live stream connected']);
    else if (_streamState === 'down') bits.push(['bad',  'live stream down — falling back to the 1 s poll']);
    else                              bits.push(['warn', 'live stream connecting…']);

    el.innerHTML = bits.map(function(b) {
        return '<span class="alert-state alert-' + b[0] + '">' + b[1] + '</span>';
    }).join('');
}

// Fires the whole alert chain on a fake signal so the user can verify chime +
// notification + tab badge in one click instead of waiting for a real setup.
function testSignalAlert() {
    _showSignalNotification({
        id: 'test',
        epic: 'TEST.SIGNAL',
        name: 'Alert test — not a real signal',
        direction: 'BUY',
        strategy: 'test',
        score: 0,
        price: 0,
    });
    _updateTabBadge(_pendingCount + 1);
    // Drop the fake badge shortly after: it stands for no pending signal.
    setTimeout(function() { _updateTabBadge(Math.max(_pendingCount - 1, 0)); }, 8000);
}

// ── Live signal stream (server-sent events) ─────────────────────────────────
// The poll below keeps the dashboard's HTML fresh, but a browser throttles a
// hidden tab's timers to roughly one tick a minute — and a hidden tab is exactly
// when an alert matters. This connection is not throttled, so a signal raised
// while the user is in another window reaches the page at once. EventSource
// reconnects on its own; the poll stays as the belt-and-braces fallback and the
// id bookkeeping makes both paths idempotent.
(function _openSignalStream() {
    if (!('EventSource' in window)) { _streamState = 'down'; return; }
    let src;
    try { src = new EventSource('/api/signals/stream'); }
    catch (_) { _streamState = 'down'; _refreshAlertStatus(); return; }

    src.onopen = function() {
        _streamState = 'open';
        _refreshAlertStatus();
    };
    src.onmessage = function(evt) {
        try {
            const data = JSON.parse(evt.data);
            if (Array.isArray(data.signals)) _handleSignals(data.signals);
        } catch (_) {}
    };
    src.onerror = function() {
        // EventSource retries by itself; only report the outage.
        _streamState = 'down';
        _refreshAlertStatus();
    };
})();

// Hide the badge the moment the user comes back to the dashboard, and bring it
// straight back if they leave again with signals still pending.
document.addEventListener('visibilitychange', _repaintTabBadge);

function _notifyPermissionLabel(btn) {
    if (!btn) return;
    const supported = ('Notification' in window);
    const state = supported ? Notification.permission : 'unsupported';
    const map = {
        granted:     ['bell-ring', 'Notifications on',      'Desktop notifications are enabled for new entry signals'],
        denied:      ['bell-off',  'Notifications blocked', 'Your browser blocked notifications for this site — re-allow them in the site settings'],
        default:     ['bell',      'Notifications',         'Allow desktop notifications for new entry signals'],
        unsupported: ['bell-off',  'No notifications',      'This browser does not support desktop notifications'],
    };
    const [icon, label, title] = map[state] || map.default;
    btn.innerHTML = '<i data-lucide="' + icon + '" class="lc-icon"></i> ' + label;
    btn.title = title;
    btn.disabled = (state === 'denied' || state === 'unsupported');
    if (window.lucide) lucide.createIcons();
}

async function requestSignalNotifications(btn) {
    if (!('Notification' in window)) {
        showToast('Not supported', 'This browser has no desktop notifications', 'warning');
        _notifyPermissionLabel(btn);
        return;
    }
    try {
        // Must be called from a user gesture — hence the button.
        const perm = await Notification.requestPermission();
        if (perm === 'granted') {
            showToast('Notifications enabled', 'You will be alerted on every new entry signal', 'success');
        } else if (perm === 'denied') {
            showToast('Notifications blocked', 'Re-allow them in your browser site settings', 'warning');
        }
    } catch (e) {
        showToast('Notifications', e.message, 'error');
    }
    _notifyPermissionLabel(btn);
    _refreshAlertStatus();
}

function _showSignalNotification(sig) {
    if (sig.kind === 'review') { _showReviewNotification(sig); return; }
    const dir   = (sig.direction || 'BUY').toUpperCase();
    const title = dir + ' signal — ' + (sig.name || sig.epic);
    const price = sig.price ? ' @ ' + Number(sig.price).toFixed(2) : '';
    const body  = sig.epic + price
                + '\n' + (sig.strategy || 'strategy') + ' · score ' + (sig.score ?? 0)
                + '\nOpen it yourself if the market agrees.';
    // Always toast and always ring: both are independent of the notification
    // permission, so a refused (or OS-silenced) notification still reaches you.
    showToast(title, sig.epic + price + ' — your call', dir === 'SELL' ? 'warning' : 'info');
    playSignalChime(dir);
    if (!('Notification' in window) || Notification.permission !== 'granted') return;
    try {
        const notif = new Notification(title, {
            body: body,
            tag: 'ig-signal-' + sig.id,   // one notification per signal, never stacked
            requireInteraction: true,     // stays until the user acts on it
            silent: true,                 // the chime above is the sound — never double it
        });
        notif.onclick = function() {
            window.focus();
            notif.close();
            openSignalChart(sig.epic, sig.id, null);
        };
    } catch (_) {}
}

// A review is not a proposed open: the open book (the 10:00 basket) is still
// red at 11:00 and the user decides for the day. Same alert chain, other words.
function _showReviewNotification(sig) {
    const title = 'Basket review — your call for the day';
    const body  = sig.note || 'The basket is still open.';
    showToast(title, body, 'warning');
    playSignalChime('SELL');
    if (!('Notification' in window) || Notification.permission !== 'granted') return;
    try {
        const notif = new Notification(title, {
            body: body,
            tag: 'ig-signal-' + sig.id,
            requireInteraction: true,
            silent: true,
        });
        notif.onclick = function() {
            window.focus();
            notif.close();
            openSignalChart(sig.epic, sig.id, null);
        };
    } catch (_) {}
}

function _handleSignals(signals) {
    const live = new Set();
    signals.forEach(function(sig) {
        live.add(sig.id);
        if (_seenSignals.has(sig.id)) return;
        _rememberSignal(sig.id);
        _showSignalNotification(sig);
    });
    _updateTabBadge(signals.length);
    // Forget ids the server has dropped (dismissed or expired) so the set cannot
    // grow without bound over a long session.
    if (_seenSignals.size > 200) {
        _seenSignals = new Set([..._seenSignals].filter(function(id) { return live.has(id); }));
    }
}

// ── Tab badge — the alert channel that needs no permission ──────────────────
// A desktop notification can be refused, silenced by the OS or missed; the tab
// title and favicon cannot. While signals are pending the tab reads "(2) IG
// Trading Bot" with a dotted favicon, exactly like an unread count, so glancing
// at the browser is enough to know something is waiting.
const _BASE_TITLE = document.title;
let _pendingCount = 0;   // signals the server still lists as waiting
let _paintedCount = -1;  // what the tab currently shows

function _updateTabBadge(count) {
    _pendingCount = Math.max(count, 0);
    _repaintTabBadge();
}

function _repaintTabBadge() {
    // The badge answers "is something waiting while I am elsewhere?", so it is
    // shown only while the tab is hidden: with the dashboard in front of the
    // user the cards themselves are the notification, and a permanent "(2)" in
    // the title would just be noise.
    const shown = document.hidden ? _pendingCount : 0;
    if (shown === _paintedCount) return;   // never repaint for nothing
    _paintedCount = shown;
    document.title = shown > 0 ? '(' + shown + ') ' + _BASE_TITLE : _BASE_TITLE;
    _paintFavicon(shown);
}

function _paintFavicon(count) {
    let link = document.getElementById('favicon-badge');
    if (!link) {
        link = document.createElement('link');
        link.id  = 'favicon-badge';
        link.rel = 'icon';
        document.head.appendChild(link);
    }
    const c = document.createElement('canvas');
    c.width = c.height = 32;
    const ctx = c.getContext('2d');
    if (!ctx) return;
    // Base mark: the bot's amber square, so the tab is recognisable when idle.
    ctx.fillStyle = '#E07B39';
    ctx.beginPath();
    ctx.roundRect ? ctx.roundRect(2, 2, 28, 28, 7) : ctx.rect(2, 2, 28, 28);
    ctx.fill();
    ctx.fillStyle = '#120e0c';
    ctx.font = 'bold 19px -apple-system, sans-serif';
    ctx.textAlign = 'center';
    ctx.textBaseline = 'middle';
    ctx.fillText('IG', 16, 17);
    if (count > 0) {
        // Unread dot, top-right, with the count when it fits.
        ctx.fillStyle = '#ef4444';
        ctx.beginPath();
        ctx.arc(24, 8, 8, 0, Math.PI * 2);
        ctx.fill();
        ctx.fillStyle = '#fff';
        ctx.font = 'bold 11px -apple-system, sans-serif';
        ctx.fillText(count > 9 ? '9+' : String(count), 24, 9);
    }
    link.href = c.toDataURL('image/png');
}

// Looking at the chart IS the answer to a proposal: the user asked for it, saw
// the curve, and whatever they decide next (open by hand, or nothing) the card
// has served its purpose. So the signal is dismissed server-side the moment the
// chart opens and never comes back on the next poll. The chart is opened first
// so ``_buildChartEpicList`` still sees the card that was clicked.
function openSignalChart(epic, signalId, evt) {
    openChartModal(epic, evt);
    dismissSignal(signalId, null);
}

async function dismissSignal(signalId, btn) {
    if (btn) btn.disabled = true;
    try {
        const res = await fetch('/api/signals/' + signalId + '/dismiss', { method: 'POST' });
        if (!res.ok) {
            const data = await res.json().catch(function() { return {}; });
            showToast('Dismiss failed', data.error || 'Signal already gone', 'error');
            if (btn) btn.disabled = false;
            return;
        }
        const card = document.querySelector('.signal-card[data-signal-id="' + signalId + '"]');
        if (card) card.remove();   // the next poll re-renders the section anyway
    } catch (e) {
        showToast('Dismiss failed', e.message, 'error');
        if (btn) btn.disabled = false;
    }
}

document.addEventListener('DOMContentLoaded', function() {
    _notifyPermissionLabel(document.getElementById('notify-permission-btn'));
    _soundToggleLabel(document.getElementById('signal-sound-btn'));
    _refreshAlertStatus();
});

async function clearErrors() {
    try {
        await fetch('/api/ig-errors/clear', { method: 'POST' });
        document.getElementById('err-tbody').innerHTML =
            '<tr><td colspan="6" class="err-empty">No API errors recorded this session.</td></tr>';
        showToast('Error log cleared', null, 'info');
    } catch (e) {
        console.error('Clear errors failed', e);
        showToast('Error', 'Failed to clear error log', 'error');
    }
}

// Wallet resync — force an immediate GET /accounts so the balance reflects a
// manual demo top-up done on the IG web platform (IG has no REST reset endpoint).
async function resyncWallet(btn) {
    if (btn) { btn.classList.add('spinning'); btn.disabled = true; }
    try {
        const res  = await fetch('/api/wallet/resync', { method: 'POST' });
        const data = await res.json().catch(function() { return {}; });
        if (res.ok) {
            const val = (typeof data.available === 'number')
                ? data.available.toLocaleString('fr-FR', { minimumFractionDigits: 2, maximumFractionDigits: 2 }) + '€'
                : '—';
            showToast('Wallet resynced', 'Available: ' + val, 'success');
        } else {
            showToast('Wallet resync failed', data.error || 'Unknown error', 'error');
        }
    } catch (e) {
        console.error('Wallet resync failed', e);
        showToast('Wallet resync failed', 'Network error', 'error');
    } finally {
        // The KPI fragment re-renders on the next 1 s poll and replaces this
        // button, so clearing the spin state here is only for the no-poll case.
        if (btn) { btn.classList.remove('spinning'); btn.disabled = false; }
    }
}

// Daily History resync — rebuild the last 30 days of the Day summary table from
// IG's authoritative realized P&L (GET /history/transactions per day). Awaited,
// so it can take a few seconds while it walks each day that had trades.
async function resyncDayHistory(btn) {
    if (btn) { btn.classList.add('spinning'); btn.disabled = true; }
    try {
        const res  = await fetch('/api/day-history/resync', { method: 'POST' });
        const data = await res.json().catch(function() { return {}; });
        if (res.ok) {
            const total = (typeof data.total === 'number')
                ? data.total.toLocaleString('fr-FR', { minimumFractionDigits: 2, maximumFractionDigits: 2 }) + '€'
                : '—';
            showToast(
                'Daily history resynced',
                (data.days || 0) + ' day(s), ' + (data.updated || 0) + ' position(s) corrected · total ' + total,
                'success'
            );
        } else {
            showToast('Resync failed', data.error || 'Unknown error', 'error');
        }
    } catch (e) {
        console.error('Daily history resync failed', e);
        showToast('Resync failed', 'Network error', 'error');
    } finally {
        // The button lives in the static section header (not the polled
        // fragment), so restore its state here once the request settles.
        if (btn) { btn.classList.remove('spinning'); btn.disabled = false; }
    }
}

async function clearQueueErrors() {
    try {
        await fetch('/api/queue/errors/clear', { method: 'POST' });
        document.getElementById('queue-err-tbody').innerHTML =
            '<tr><td colspan="7" class="err-empty">No queue errors recorded this session.</td></tr>';
        showToast('Queue error log cleared', null, 'info');
    } catch (e) {
        console.error('Clear queue errors failed', e);
        showToast('Error', 'Failed to clear queue error log', 'error');
    }
}

// ── KPI refresh buttons ─────────────────────────────────────────────────────
async function runKpiAction(action, btn) {
    btn.disabled = true;
    btn.innerHTML = '<i data-lucide="loader-circle" class="lc-icon lc-spin"></i>';
    lucide.createIcons();
    try {
        const res = await fetch('/api/actions/' + action, { method: 'POST' });
        if (res.ok) {
            btn.textContent = '✓';
            showToast(action.replace(/_/g, ' '), 'Task triggered successfully', 'success');
        } else {
            btn.textContent = '✗';
            showToast(action.replace(/_/g, ' '), 'Task failed (HTTP ' + res.status + ')', 'error');
        }
    } catch (e) {
        btn.textContent = '✗';
        showToast(action.replace(/_/g, ' '), 'Network error', 'error');
    } finally {
        setTimeout(() => {
            btn.innerHTML = '<i data-lucide="refresh-cw" class="lc-icon"></i>';
            lucide.createIcons();
            btn.disabled = false;
        }, 3000);
    }
}

// ── Manual actions ──────────────────────────────────────────────────────────
async function runAction(action, btn, needsConfirm) {
    if (needsConfirm && !confirm('Run "' + action + '"? This action may affect live positions or data.')) return;
    const card   = btn.closest('.action-card');
    const status = card.querySelector('.action-status');
    btn.disabled = true;
    status.className = 'action-status running';
    status.innerHTML = '<i data-lucide="loader-circle" class="lc-icon lc-spin"></i> running…';
    lucide.createIcons();
    try {
        const res  = await fetch('/api/actions/' + action, { method: 'POST' });
        const data = await res.json();
        if (res.ok) {
            status.className = 'action-status ok';
            status.textContent = '✓ triggered';
            showToast(action.replace(/_/g, ' '), 'Task triggered successfully', 'success');
        } else {
            const errMsg = data.error || 'error';
            status.className = 'action-status err';
            status.textContent = '✗ ' + errMsg;
            showToast(action.replace(/_/g, ' '), errMsg, 'error');
        }
    } catch (e) {
        status.className = 'action-status err';
        status.textContent = '✗ network error';
        showToast(action.replace(/_/g, ' '), 'Network error', 'error');
    } finally {
        btn.disabled = false;
        setTimeout(() => {
            status.className = 'action-status';
            status.textContent = '';
        }, 6000);
    }
}

// ── Truncated text modal ────────────────────────────────────────────────────
function showModal(el) {
    const full = el.dataset.full;
    if (!full) return;
    let modal = document.getElementById('text-modal');
    if (!modal) {
        modal = document.createElement('div');
        modal.id = 'text-modal';
        modal.style.cssText = 'position:fixed;inset:0;background:rgba(0,0,0,0.7);z-index:9000;display:flex;align-items:center;justify-content:center;';
        modal.innerHTML = '<div style="background:#1e293b;border:1px solid #334155;border-radius:6px;padding:1.2rem 1.5rem;max-width:680px;width:90%;max-height:60vh;overflow:auto;">'
            + '<div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:0.8rem;">'
            + '<span style="color:#94a3b8;font-size:0.75rem;text-transform:uppercase;letter-spacing:1px;">Full value</span>'
            + '<button onclick="document.getElementById(\'text-modal\').remove()" style="background:none;border:none;color:#94a3b8;cursor:pointer;font-size:1.1rem;">✕</button>'
            + '</div>'
            + '<pre id="text-modal-body" style="white-space:pre-wrap;word-break:break-all;color:#e2e8f0;font-family:monospace;font-size:0.82rem;margin:0;"></pre>'
            + '</div>';
        modal.addEventListener('click', function(e) {
            if (e.target === modal) modal.remove();
        });
        document.body.appendChild(modal);
    }
    document.getElementById('text-modal-body').textContent = full;
    document.getElementById('text-modal').style.display = 'flex';
}

// ── Queue modal ──────────────────────────────────────────────────────────────
function openQueueModal() {
    document.getElementById('queue-modal').style.display = 'block';
}
function closeQueueModal() {
    document.getElementById('queue-modal').style.display = 'none';
}

// ── Epic List modal ───────────────────────────────────────────────────────────
function openEpicsModal() {
    document.getElementById('epics-modal').style.display = 'block';
}
function closeEpicsModal() {
    document.getElementById('epics-modal').style.display = 'none';
}

// Client-side filter over the epic table inside the Epic List modal.
function filterEpicsModal(q) {
    const tbody = document.getElementById('epic-modal-tbody');
    if (!tbody) return;
    const ql = q.toLowerCase();
    let shown = 0;
    tbody.querySelectorAll('tr').forEach(function(tr) {
        const hide = ql && !tr.textContent.toLowerCase().includes(ql);
        tr.classList.toggle('hidden', hide);
        if (!hide) shown++;
    });
    const counter = document.getElementById('epic-modal-count');
    if (counter) counter.textContent = shown + ' shown';
}

// ── Open Positions modal ──────────────────────────────────────────────────────
function openPositionsModal() {
    document.getElementById('positions-modal').style.display = 'block';
}
function closePositionsModal() {
    document.getElementById('positions-modal').style.display = 'none';
}

// ── Closed Positions modal ────────────────────────────────────────────────────
function openClosedModal() {
    document.getElementById('closed-modal').style.display = 'block';
}
function closeClosedModal() {
    document.getElementById('closed-modal').style.display = 'none';
}

// ── Result per epic (today) / Configuration modal ─────────────────────────────
function openEpicResultModal() {
    document.getElementById('epic-result-modal').style.display = 'block';
}
function closeEpicResultModal() {
    document.getElementById('epic-result-modal').style.display = 'none';
}

// ── Buy Confirmation Modal ────────────────────────────────────────────────────
let _buyConfirmResolve = null;

function openBuyConfirmModal(epic) {
    return new Promise(function(resolve) {
        _buyConfirmResolve = resolve;
        document.getElementById('buy-confirm-epic').textContent = epic;
        document.getElementById('buy-confirm-modal').style.display = 'flex';
    });
}

function closeBuyConfirmModal(confirmed) {
    document.getElementById('buy-confirm-modal').style.display = 'none';
    if (_buyConfirmResolve) {
        _buyConfirmResolve(confirmed);
        _buyConfirmResolve = null;
    }
}

// ── Sell (short) Confirmation Modal ──────────────────────────────────────────
let _sellConfirmResolve = null;

function openSellConfirmModal(epic) {
    return new Promise(function(resolve) {
        _sellConfirmResolve = resolve;
        document.getElementById('sell-confirm-epic').textContent = epic;
        document.getElementById('sell-confirm-modal').style.display = 'flex';
    });
}

function closeSellConfirmModal(confirmed) {
    document.getElementById('sell-confirm-modal').style.display = 'none';
    if (_sellConfirmResolve) {
        _sellConfirmResolve(confirmed);
        _sellConfirmResolve = null;
    }
}

// ── Close Position Confirmation Modal ────────────────────────────────────────
let _closeConfirmResolve = null;

function openCloseConfirmModal(epic) {
    return new Promise(function(resolve) {
        _closeConfirmResolve = resolve;
        document.getElementById('close-confirm-epic').textContent = epic;
        document.getElementById('close-confirm-modal').style.display = 'flex';
    });
}

function closeCloseConfirmModal(confirmed) {
    document.getElementById('close-confirm-modal').style.display = 'none';
    if (_closeConfirmResolve) {
        _closeConfirmResolve(confirmed);
        _closeConfirmResolve = null;
    }
}

document.addEventListener('keydown', function(e) {
    // Arrow keys step the chart carousel while the chart modal is open.
    const chartOpen = document.getElementById('chart-modal').style.display !== 'none';
    if (chartOpen && (e.key === 'ArrowLeft' || e.key === 'ArrowRight')) {
        if (e.key === 'ArrowLeft')  chartNavPrev();
        if (e.key === 'ArrowRight') chartNavNext();
        return;
    }
    if (e.key === 'Escape') {
        if (chartOpen) { closeChartModal(); return; }
        if (document.getElementById('buy-confirm-modal').style.display !== 'none') closeBuyConfirmModal(false);
        if (document.getElementById('sell-confirm-modal').style.display !== 'none') closeSellConfirmModal(false);
        if (document.getElementById('close-confirm-modal').style.display !== 'none') closeCloseConfirmModal(false);
        if (document.getElementById('epics-modal').style.display !== 'none') closeEpicsModal();
        if (document.getElementById('positions-modal').style.display !== 'none') closePositionsModal();
        if (document.getElementById('closed-modal').style.display !== 'none') closeClosedModal();
        if (document.getElementById('epic-result-modal').style.display !== 'none') closeEpicResultModal();
    }
});

// ── Open position (manual BUY or SELL from dashboard) ─────────────────────────
async function openPosition(epic, btn, direction) {
    direction = (direction || 'BUY').toUpperCase();
    const isSell = direction === 'SELL';
    const confirmed = isSell ? await openSellConfirmModal(epic) : await openBuyConfirmModal(epic);
    if (!confirmed) return;
    const origText  = btn.textContent;
    const origBg    = btn.style.background;
    const origColor = btn.style.color;
    const origTitle = 'Open ' + direction + (isSell ? ' (short)' : '') + ' position at minimum size';
    btn.disabled = true;
    btn.textContent = '…';
    try {
        const res  = await fetch('/api/positions/open/' + encodeURIComponent(epic), {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ direction: direction }),
        });
        const data = await res.json();
        if (res.ok) {
            btn.textContent      = '✓';
            btn.style.background = '#16803c';
            btn.style.color      = '#f0fdf4';
            btn.title = 'Opened ' + direction + ' @ ' + data.level + ' qty=' + data.quantity;
            showToast('Position opened', direction + ' ' + epic + ' @ ' + data.level + ' — qty ' + data.quantity, 'success');
        } else {
            btn.textContent      = '✗';
            btn.style.background = '#991b1b';
            btn.style.color      = '#fef2f2';
            btn.title = data.error || 'Error';
            showToast('Order failed', data.error || 'Could not open position', 'error');
        }
    } catch(e) {
        btn.textContent      = '✗';
        btn.style.background = '#991b1b';
        btn.style.color      = '#fef2f2';
        btn.title = e.message;
        showToast('Order failed', e.message, 'error');
    } finally {
        setTimeout(function() {
            btn.textContent      = origText;
            btn.style.background = origBg;
            btn.style.color      = origColor;
            btn.title            = origTitle;
            btn.disabled         = false;
        }, 5000);
    }
}

// ── BUY funds tooltip (margin required, on hover) ────────────────────────────
// Shows the cash needed to open a minimum-size position before the user commits,
// so an underfunded BUY never reaches IG (and never returns "insufficient funds").
// Results are cached per epic for a few seconds — hovering across the table does
// not spam the API.
const _FUNDS_CACHE_TTL = 8000; // ms
let _fundsCache   = {};        // epic -> { at, data }
let _fundsTip     = null;
let _fundsReqId   = 0;

function _ensureFundsTip() {
    if (_fundsTip) return _fundsTip;
    _fundsTip = document.createElement('div');
    _fundsTip.id = 'funds-tooltip';
    _fundsTip.style.display = 'none';
    document.body.appendChild(_fundsTip);
    return _fundsTip;
}

function _positionFundsTip(target) {
    const tip = _ensureFundsTip();
    const r = target.getBoundingClientRect();
    // Anchor above the button, horizontally centered, clamped to the viewport.
    // Flip below the button when there is no room above (e.g. the chart modal
    // header sits at the top of the screen), then clamp to the viewport.
    tip.style.display = 'block';
    const tw = tip.offsetWidth;
    const th = tip.offsetHeight;
    let left = r.left + r.width / 2 - tw / 2;
    left = Math.max(8, Math.min(left, window.innerWidth - tw - 8));
    let top = r.top - th - 8;
    if (top < 8) top = r.bottom + 8;
    top = Math.max(8, Math.min(top, window.innerHeight - th - 8));
    tip.style.left = left + 'px';
    tip.style.top  = top + 'px';
}

function _renderFundsTip(target, data) {
    const tip = _ensureFundsTip();
    if (data.error) {
        tip.innerHTML = '<span class="ft-muted">' + data.error + '</span>';
    } else if (data.margin_eur == null) {
        tip.innerHTML = '<span class="ft-muted">Funds needed: unknown</span>';
    } else {
        const need = data.margin_eur.toFixed(2);
        const avail = data.available_eur == null ? '—' : data.available_eur.toFixed(2);
        const cls = data.sufficient ? 'ft-ok' : 'ft-low';
        const mark = data.sufficient ? '✓' : '✗';
        tip.innerHTML =
              '<div class="ft-row"><span>Funds needed</span><strong>' + need + '€</strong></div>'
            + '<div class="ft-row"><span>Available</span><strong>' + avail + '€</strong></div>'
            + '<div class="ft-verdict ' + cls + '">' + mark + ' '
            + (data.sufficient ? 'Sufficient' : 'Insufficient') + '</div>';
    }
    _positionFundsTip(target);
}

async function showFundsTooltip(evt, epic) {
    const target = evt.currentTarget;
    const reqId = ++_fundsReqId;
    const cached = _fundsCache[epic];
    if (cached && (Date.now() - cached.at) < _FUNDS_CACHE_TTL) {
        _renderFundsTip(target, cached.data);
        return;
    }
    const tip = _ensureFundsTip();
    tip.innerHTML = '<span class="ft-muted">Computing…</span>';
    _positionFundsTip(target);
    try {
        const res  = await fetch('/api/positions/funds/' + encodeURIComponent(epic));
        const data = await res.json();
        _fundsCache[epic] = { at: Date.now(), data: data };
        // Ignore if the user already hovered elsewhere / left the button.
        if (reqId === _fundsReqId) _renderFundsTip(target, data);
    } catch(e) {
        if (reqId === _fundsReqId) _renderFundsTip(target, { error: e.message });
    }
}

function hideFundsTooltip() {
    _fundsReqId++;
    if (_fundsTip) _fundsTip.style.display = 'none';
}

// ── Close position (manual SELL from positions modal) ────────────────────────
async function closePosition(positionId, epic, btn) {
    const confirmed = await openCloseConfirmModal(epic);
    if (!confirmed) return;
    const origText  = btn.textContent;
    btn.disabled = true;
    btn.textContent = '…';
    try {
        const res  = await fetch('/api/positions/close/' + positionId, { method: 'POST' });
        const data = await res.json();
        if (res.ok) {
            btn.textContent      = '✓';
            btn.style.background = '#16803c';
            btn.style.color      = '#f0fdf4';
            const pnlStr = data.pnl !== undefined ? ' P&L ' + (data.pnl >= 0 ? '+' : '') + data.pnl.toFixed(2) + '€' : '';
            showToast('Position closed', epic + ' @ ' + data.level + pnlStr, 'success');
            // Disable the row to prevent double-close (no row when the close was
            // triggered from the chart modal's header button).
            const row = btn.closest('tr');
            if (row) row.style.opacity = '0.45';
        } else {
            btn.textContent      = '✗';
            btn.style.background = '#991b1b';
            btn.style.color      = '#fef2f2';
            showToast('Close failed', data.error || 'Could not close position', 'error');
            setTimeout(function() {
                btn.textContent      = origText;
                btn.style.background = '';
                btn.style.color      = '';
                btn.disabled         = false;
            }, 5000);
        }
    } catch(e) {
        btn.textContent      = '✗';
        btn.style.background = '#991b1b';
        btn.style.color      = '#fef2f2';
        showToast('Close failed', e.message, 'error');
        setTimeout(function() {
            btn.textContent      = origText;
            btn.style.background = '';
            btn.style.color      = '';
            btn.disabled         = false;
        }, 5000);
    }
}

// ── Chart modal ──────────────────────────────────────────────────────────────

// Epic currently shown in the chart modal — read by the modal's Buy button so
// it opens a position on the right market without re-passing the epic.
let _chartModalEpic = null;

// Carousel state: the ordered list of epics from the table the chart was opened
// from, and our position in it. The left/right arrows step through this list so
// the user can browse every row's curve without closing the modal. Rebuilt from
// the source table on each fresh open (see _buildChartEpicList).
let _chartEpicList  = [];
let _chartEpicIndex = -1;

// The open trade currently shown (or null) and the chart's data-range bounds
// [lo, hi] captured on the last paint. Together they let the right-edge stop
// buttons map a %-of-scale back to an absolute price to POST.
let _chartOpenTrade = null;
let _chartLo    = 0;
let _chartRange = 0;

// True while the user has manually zoomed/panned the chart. The auto-refresh
// repaints with Plotly.react and a fresh (auto-ranged) layout, which would snap
// the view back to full-day; freezing the refresh while zoomed keeps the user's
// selected window stable until they double-click to reset (autorange).
let _chartZoomed = false;

// Auto-refresh handle for the open chart. The 2 s fragment poll only swaps
// dashboard section HTML — it never touches an open chart — so without this the
// curve would freeze at the moment the modal was opened and never show new bids.
let _chartRefreshTimer = null;
// Candles stream in (and are persisted) roughly once per minute, but the latest
// candle's bid moves intra-bar; refresh a few seconds apart so new ticks land
// promptly without hammering the whole-day chart endpoint.
const CHART_REFRESH_MS = 3000;

// Convert a UTC ISO string (e.g. "2026-06-08T08:30:00+00:00") to a naive local
// datetime string in Europe/Paris (e.g. "2026-06-08T10:30:00") so that Plotly
// displays the correct French hour without applying any extra offset.
function _toParisNaive(utcISOStr) {
    try {
        const d = new Date(utcISOStr);
        const parts = new Intl.DateTimeFormat('en-CA', {
            timeZone: 'Europe/Paris',
            year: 'numeric', month: '2-digit', day: '2-digit',
            hour: '2-digit', minute: '2-digit', second: '2-digit',
            hour12: false,
        }).formatToParts(d);
        const p = {};
        parts.forEach(function({type, value}) { p[type] = value; });
        return p.year + '-' + p.month + '-' + p.day + 'T' + p.hour + ':' + p.minute + ':' + p.second;
    } catch (_) {
        return utcISOStr;
    }
}

// openChartModal(epic) renders the whole-day price curve for an epic and overlays
// EVERY trade taken on it today. Data comes from /api/chart/{epic}:
//   { candles: [{t, bid}], trades: [{ id, open, zero, stop, target, close,
//                                     openTime, closeTime, pnl }] }
// Each trade draws its break-even (zero)/stop/target reference lines plus a
// labelled entry and exit vertical marker (with the Paris time), so multiple
// open/close cycles on the same epic are all visible at once.
async function openChartModal(epic, evt) {
    const modal = document.getElementById('chart-modal');
    // Snapshot the source table's epics for the carousel before painting.
    _buildChartEpicList(epic, evt);
    _showChartEpic(epic);
    modal.style.display = 'block';
    if (_chartRefreshTimer) { clearInterval(_chartRefreshTimer); _chartRefreshTimer = null; }
    await _loadChart(epic, true);
    // Keep the open chart live: re-fetch and repaint in place so new bids show
    // up without the user closing and reopening the modal — but hold still while
    // the user is zoomed in, so the refresh doesn't reset their selected window.
    _chartRefreshTimer = setInterval(function() {
        if (_chartModalEpic && !_chartZoomed) _loadChart(_chartModalEpic, false);
    }, CHART_REFRESH_MS);
}

// Paint the title/loading state for ``epic`` and reset the zoom freeze. Shared
// by the initial open and by carousel navigation (which reuses the live timer).
function _showChartEpic(epic) {
    const titleEl   = document.getElementById('chart-modal-title');
    const container = document.getElementById('chart-container');
    _chartModalEpic = epic;
    _chartOpenTrade = null;
    _clearStopButtons();  // drop the previous epic's buttons until the new load
    _setChartZoomed(false);
    // The epic identifier is only a placeholder title until the load brings the
    // instrument name back; it always shows as the footnote under the curve.
    _setChartTitle(epic);
    _setChartEpicLabel(epic);
    container.innerHTML = '<div style="color:#64748b;padding:3rem;text-align:center;">Loading…</div>';
    const pnlEl = document.getElementById('chart-modal-pnl');
    if (pnlEl) pnlEl.style.display = 'none';
    const spreadEl = document.getElementById('chart-modal-spread');
    if (spreadEl) spreadEl.style.display = 'none';
    ['chart-modal-shape', 'chart-modal-market-close', 'chart-modal-noise', 'chart-modal-armed'].forEach(
        function(id) {
            const badge = document.getElementById(id);
            if (badge) badge.style.display = 'none';
        }
    );
    _updateChartCloseControls();  // hides it until the new epic's trade is known
    _updateChartNav();
}

// Paint the modal title: the human-readable market name, which is what the user
// actually recognises. Set with textContent so an instrument description can
// never inject markup. Skipped when the text is unchanged — the 3 s chart
// refresh calls this on every repaint, and rebuilding the header would re-run
// the whole-document lucide icon scan for nothing.
let _chartTitleText = null;

function _setChartTitle(text) {
    const el = document.getElementById('chart-modal-title');
    const label = text || '';
    if (!el || label === _chartTitleText) return;
    el.innerHTML = '<i data-lucide="trending-up" class="lc-icon"></i> <span></span>';
    el.querySelector('span').textContent = label;
    _chartTitleText = label;
    lucide.createIcons();
}

// Paint the discreet epic-identifier footnote under the curve (the IG code the
// title no longer carries).
function _setChartEpicLabel(epic) {
    const el = document.getElementById('chart-modal-epic');
    if (el) el.textContent = epic || '';
}

// ── Chart carousel ────────────────────────────────────────────────────────────
// Rebuild the ordered epic list from the table the chart was opened from, so the
// arrows browse exactly the rows the user sees (skipping filter-hidden ones).
function _buildChartEpicList(epic, evt) {
    _chartEpicList = [];
    const src   = evt && (evt.currentTarget || evt.target);
    const scope = src && src.closest ? src.closest('table') : null;
    if (scope) {
        scope.querySelectorAll('tr.clickable-row').forEach(function(tr) {
            if (tr.classList.contains('hidden')) return;  // respect active filter
            const m = /openChartModal\('([^']+)'/.exec(tr.getAttribute('onclick') || '');
            if (m) _chartEpicList.push(m[1]);
        });
    }
    _chartEpicIndex = _chartEpicList.indexOf(epic);
    // Fallback (opened outside a table, or epic not found): a single-item list.
    if (_chartEpicIndex < 0) { _chartEpicList = [epic]; _chartEpicIndex = 0; }
}

// Show/hide the arrows (only when there is more than one epic to browse).
function _updateChartNav() {
    const many = _chartEpicList.length > 1;
    ['chart-nav-prev', 'chart-nav-next'].forEach(function(id) {
        const b = document.getElementById(id);
        if (b) b.style.display = many ? 'flex' : 'none';
    });
}

// Step ``delta`` positions through the carousel, wrapping around at the ends.
function chartNavStep(delta) {
    if (_chartEpicList.length < 2) return;
    const n = _chartEpicList.length;
    _chartEpicIndex = (_chartEpicIndex + delta + n) % n;
    const epic = _chartEpicList[_chartEpicIndex];
    _showChartEpic(epic);
    _loadChart(epic, true);  // the live timer keeps refreshing the new epic
}
function chartNavPrev() { chartNavStep(-1); }
function chartNavNext() { chartNavStep(1); }

// ── Chart zoom freeze ───────────────────────────────────────────────────────
function _setChartZoomed(zoomed) {
    _chartZoomed = zoomed;
    const badge = document.getElementById('chart-paused-badge');
    if (badge) badge.style.display = zoomed ? 'block' : 'none';
    // The stop buttons are aligned to the default (auto-ranged) y-axis; hide
    // them while zoomed since a custom range would misplace them.
    const strip = document.getElementById('chart-stop-buttons');
    if (strip) strip.style.display = zoomed ? 'none' : '';
}

// ── Chart stop buttons (move the stop to any mark on the scale) ───────────────
// A column of buttons every 5 % of the chart's price scale, shown only when the
// epic has an OPEN position. Clicking one moves the software + broker stop to the
// price at that mark (POST /api/positions/stop/{id}) — up or down, for a long or
// a short, as long as it stays on the safe side of the bid; the stop then holds
// until the bid changes zone (server-side). The vertical placement mirrors the
// Plotly layout (margins t:22 / b:50 and the yaxis range [-3, 103]) so each
// button sits at the pixel of its price on the plotted scale.
const _STOP_BTN_TOP = 22;
const _STOP_BTN_BOTTOM = 50;
const _STOP_BTN_AXIS_LO = -3;
const _STOP_BTN_AXIS_HI = 103;

function _clearStopButtons() {
    const el = document.getElementById('chart-stop-buttons');
    if (el) el.remove();
}

function _renderStopButtons(container, trade, lo, range) {
    _clearStopButtons();
    if (!trade || trade.state !== 'open') return;
    if (!isFinite(lo) || !isFinite(range) || range <= 0) return;
    const wrap = container.parentNode;
    if (!wrap) return;
    const H = container.clientHeight || container.offsetHeight || 0;
    const plotH = Math.max(H - _STOP_BTN_TOP - _STOP_BTN_BOTTOM, 1);
    const axisSpan = _STOP_BTN_AXIS_HI - _STOP_BTN_AXIS_LO;

    const strip = document.createElement('div');
    strip.id = 'chart-stop-buttons';
    strip.style.display = _chartZoomed ? 'none' : '';
    for (let p = 100; p >= 0; p -= 5) {
        const price = lo + (p / 100) * range;
        const frac  = 1 - (p - _STOP_BTN_AXIS_LO) / axisSpan;  // 0 = top of plot
        const btn = document.createElement('button');
        btn.className = 'chart-stop-btn';
        btn.type = 'button';
        btn.style.top = (_STOP_BTN_TOP + frac * plotH) + 'px';
        btn.textContent = p + '%';
        btn.title = 'Set stop to ' + price.toFixed(5);
        btn.onclick = function() { _setStop(trade, price, btn); };
        strip.appendChild(btn);
    }
    wrap.appendChild(strip);
}

async function _setStop(trade, price, btn) {
    const orig = btn.textContent;
    btn.disabled = true;
    btn.textContent = '…';
    // Immediate acknowledgment: tell the user the request was taken into account
    // and is going through the API queue, before the (queued) round-trip returns.
    showToast('Stop change requested', 'Sent to the API queue @ ' + price.toFixed(5), 'info');
    try {
        const res = await fetch('/api/positions/stop/' + trade.id, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ level: price }),
        });
        const data = await res.json().catch(function() { return {}; });
        if (res.ok) {
            const lvl = (typeof data.level === 'number') ? data.level.toFixed(5) : price.toFixed(5);
            // ``detail`` is "ok" when IG confirmed the broker push; otherwise the
            // software stop is set but the broker update was not confirmed.
            const confirmed = !data.detail || data.detail === 'ok';
            showToast(
                'Stop set',
                'New stop @ ' + lvl + (confirmed ? '' : ' — ' + data.detail),
                confirmed ? 'success' : 'warning'
            );
            // Repaint so the new Follower/Loose step shows immediately.
            if (_chartModalEpic) _loadChart(_chartModalEpic, false);
        } else {
            showToast('Stop not changed', data.error || 'Rejected', 'error');
        }
    } catch (e) {
        showToast('Stop not changed', e.message, 'error');
    } finally {
        // The right-edge buttons are rebuilt by the repaint anyway; the header
        // "Stop @ x" button is not, so always hand it back in its idle state.
        btn.disabled = false;
        btn.textContent = orig;
    }
}

// Header "Stop @ x €": move the stop beyond what the right-edge buttons reach.
// Those span only the chart's 0-100 % scale, so with the price at the top (a
// short) or the bottom (a long) there is no button left to widen the stop. The
// user types the euro P&L the stop should realise ("-30" caps the loss at 30 €),
// converted to a price with the same math as the euro axis and the stop-line
// labels (open level, side, €/point). The server still refuses a stop on the
// wrong side of the price.
function setChartStopPrompt(btn) {
    const t = _chartOpenTrade;
    if (!t || t.state !== 'open') return;
    const epp = t.euroPerPoint;
    if (typeof epp !== 'number' || !epp || typeof t.open !== 'number') {
        showToast('Stop not changed', 'No €/point known for this position yet', 'error');
        return;
    }
    const sell = (t.direction || '').toUpperCase() === 'SELL';
    // Prefill with the euro value of the live follower stop: the last step of
    // its ratchet path, else the flat initial level.
    const steps = t.stopsFollower || [];
    const last = steps.length ? steps[steps.length - 1].level : t.stopFollower;
    const preset = typeof last === 'number' && isFinite(last)
        ? Math.round((sell ? (t.open - last) : (last - t.open)) * epp)
        : '';
    const raw = window.prompt(
        'Stop ' + (_chartModalEpic || 'this position')
            + ' at a P&L of… (€, e.g. -30)',
        String(preset)
    );
    if (raw === null) return;
    const euro = parseFloat(String(raw).replace(',', '.').trim());
    if (!isFinite(euro)) {
        showToast('Stop not changed', 'Enter a euro figure, e.g. -30', 'error');
        return;
    }
    const move = euro / epp;
    const price = sell ? t.open - move : t.open + move;
    if (!isFinite(price) || price <= 0) {
        showToast('Stop not changed', 'That loss puts the stop below zero', 'error');
        return;
    }
    _setStop(t, price, btn);
}

// Plotly relayout handler: a manual zoom/pan sets an explicit x-range (freeze);
// a double-click restores autorange (resume). Pure resize/autosize events carry
// neither key and are ignored.
function _onChartRelayout(ev) {
    if (!ev) return;
    // Double-click reset restores autorange → resume. A user zoom/pan sets the
    // bracket-notation range keys → freeze. (The full ``xaxis.range`` array key
    // is deliberately not treated as a zoom: it also appears on programmatic
    // autorange/resize, which would falsely freeze the refresh.)
    if (ev['xaxis.autorange'] === true) {
        _setChartZoomed(false);
    } else if (ev['xaxis.range[0]'] !== undefined || ev['xaxis.range[1]'] !== undefined) {
        _setChartZoomed(true);
    }
}

// Attach (idempotently) the zoom listener to a freshly-plotted chart div.
function _attachChartZoomListener(container) {
    if (!container || typeof container.on !== 'function') return;
    if (typeof container.removeAllListeners === 'function') {
        container.removeAllListeners('plotly_relayout');
    }
    container.on('plotly_relayout', _onChartRelayout);
}

// Direction chip for a trade: "BUY ▲" green / "SELL ▼" red. The modal header's
// Buy/Sell buttons are ACTIONS (open a new position), so without this the chart
// gave no clue which way an existing position was actually taken — and a fading
// strategy (open_fade) legitimately buys a falling market, which reads as a bug
// unless the side is stated. Empty string when the direction is unknown.
function _directionChip(direction) {
    const dir = (direction || '').toUpperCase();
    if (dir !== 'BUY' && dir !== 'SELL') return '';
    const isBuy = dir === 'BUY';
    return '<span style="color:' + (isBuy ? '#4ade80' : '#ef4444')
        + ';font-weight:700;letter-spacing:0.03em;">'
        + dir + ' ' + (isBuy ? '▲' : '▼') + '</span>';
}

// Paint the P&L badge overlaid on the chart: one entry per trade on the epic,
// prefixed by its BUY/SELL direction chip, green/red by sign, tagged "en cours"
// while the position is open (running P&L) or "validé" once it is closed
// (realised P&L). Hidden when no trade has a P&L.
function _renderChartPnl(trades) {
    const el = document.getElementById('chart-modal-pnl');
    if (!el) return;
    const parts = (trades || [])
        .filter(function(t) { return typeof t.pnl === 'number' && isFinite(t.pnl); })
        .map(function(t) {
            const running = t.state === 'open';
            const sign = t.pnl >= 0 ? '+' : '';
            const color = t.pnl >= 0 ? '#4ade80' : '#ef4444';
            const tag = running ? 'en cours' : 'validé';
            const chip = _directionChip(t.direction);
            return (chip ? chip + '<span style="color:#475569;"> · </span>' : '')
                + '<span style="color:' + color + ';font-weight:600;">P&amp;L '
                + sign + t.pnl.toFixed(2) + ' €</span>'
                + ' <span style="color:#94a3b8;">(' + tag + ')</span>';
        });
    if (parts.length) {
        el.innerHTML = parts.join('<span style="color:#475569;"> · </span>');
        el.style.display = 'block';
    } else {
        el.style.display = 'none';
    }
}

// Paint the dealing-spread badge: what one round trip on this market costs at
// minimum deal size (same figure as the market table's "Spread (€)" column).
// Only the euro cost is shown — the raw offer − bid point distance means nothing
// on its own across instruments. Hidden when the spread cache has nothing for
// the epic yet (it fills in on a later refresh).
function _renderChartSpread(spread) {
    const el = document.getElementById('chart-modal-spread');
    if (!el) return;
    const euro = spread && typeof spread.euro === 'number' ? spread.euro : null;
    if (euro === null) {
        el.style.display = 'none';
        return;
    }
    el.innerHTML = '<span style="color:#94a3b8;">Spread</span> '
        + '<span style="color:#f59e0b;font-weight:600;">' + euro.toFixed(2) + ' €</span>';
    el.style.display = 'block';
}

// ── Market shape badge (regime + trend arrows) ───────────────────────────────
// Colours mirror the reading panel's tones, so the same regime reads the same
// way in both views.
const _REGIME_COLOR = {
    TREND_UP: '#4ade80',
    TREND_DOWN: '#ef4444',
    RANGE: '#f59e0b',
    VOLATILE: '#ef4444',
    UNKNOWN: '#64748b',
};
const _TREND_GLYPH = { UP: '▲', DOWN: '▼', FLAT: '▬' };
const _TREND_COLOR = { UP: '#4ade80', DOWN: '#ef4444', FLAT: '#64748b' };
// Arrow size per horizon, newest (5 min) to oldest (60 min).
const _TREND_SIZES = [1.05, 0.88, 0.74, 0.62];

// Paint the shape badge at the top of the chart: the regime (range, trend up, …)
// and, next to it, one arrow per trend horizon in increasing order (5, 15, 30,
// 60 min) — so the curve is read together with the context the entry gates see.
// Hidden when the epic has no buffered history to read yet.
function _renderChartShape(shape) {
    const el = document.getElementById('chart-modal-shape');
    if (!el) return;
    const regime = shape && shape.regime ? String(shape.regime).toUpperCase() : '';
    if (!regime) {
        el.style.display = 'none';
        return;
    }
    // Most recent horizon first (5 → 60 min) and drawn biggest: what the market
    // is doing right now weighs more than what it did over the last hour, so the
    // arrows shrink as they go back in time.
    const trends = (shape.trends || []).slice().sort(function(a, b) {
        return (a.minutes || 0) - (b.minutes || 0);
    });
    const arrows = trends.map(function(t, i) {
        const dir = String(t.direction || 'FLAT').toUpperCase();
        const size = _TREND_SIZES[Math.min(i, _TREND_SIZES.length - 1)];
        return '<span title="' + t.minutes + ' min · ' + dir.toLowerCase() + '"'
            + ' style="color:' + (_TREND_COLOR[dir] || '#64748b')
            + ';font-size:' + size + 'rem;line-height:1;vertical-align:middle;">'
            + (_TREND_GLYPH[dir] || '▬') + '</span>';
    });
    let html = '<span style="color:' + (_REGIME_COLOR[regime] || '#64748b')
        + ';font-weight:700;letter-spacing:0.04em;">'
        + regime.replace(/_/g, ' ') + '</span>';
    if (arrows.length) {
        html += '<span style="color:#475569;"> · </span>'
            + '<span title="Trend 5 / 15 / 30 / 60 min" style="letter-spacing:0.14em;">'
            + arrows.join('') + '</span>';
    }
    el.innerHTML = html;
    el.style.display = 'block';
}

// ── Market close badge ───────────────────────────────────────────────────────
// Paint when this market closes next — the last moment a position on it can
// still be closed or have its stop lifted today. The text, the word introducing
// it ("Closes", "Open" for a market trading through the night, "Market" once it
// is closed), its colour (grey, amber within the hour, red within 15 min or once
// closed) and the tooltip naming the source are built server-side, from the
// hours IG publishes or, failing that, from the candle history. Hidden when no
// hours are known for the market.
function _renderChartMarketClose(close) {
    const el = document.getElementById('chart-modal-market-close');
    if (!el) return;
    if (!close || !close.text) {
        el.style.display = 'none';
        return;
    }
    el.textContent = '';
    const label = document.createElement('span');
    label.style.color = '#94a3b8';
    label.textContent = (close.lead || 'Closes') + ' ';
    const value = document.createElement('span');
    value.style.color = close.tone || '#94a3b8';
    value.style.fontWeight = '600';
    value.textContent = close.text;
    el.appendChild(label);
    el.appendChild(value);
    el.title = close.title || '';
    el.style.display = 'block';
}

// ── Noise vs spread dial ─────────────────────────────────────────────────────
// Two concentric discs on the same scale: the market's adverse tick-noise band
// (the same one drawn under the bid — what a stop has to survive) and the
// dealing spread (what a round trip costs). One glance answers the only question
// that matters before placing a stop: is the noise bigger than the spread?
const _NOISE_COLOR  = '#60a5fa';
const _SPREAD_COLOR = '#f59e0b';

// Price distances span forex (0.00012) to indices (12.5), so keep enough
// decimals to stay readable without printing float noise.
function _fmtPoints(value) {
    const abs = Math.abs(value);
    const dp = abs >= 10 ? 1 : abs >= 1 ? 2 : abs >= 0.1 ? 3 : 5;
    return value.toFixed(dp);
}

// ``candle`` is the last plotted candle (its ``noise`` is the band in price
// points, server-computed) and ``spread`` the cached dealing spread. Hidden
// unless both figures are known — a single disc compares nothing.
function _renderChartNoise(candle, spread) {
    const el = document.getElementById('chart-modal-noise');
    if (!el) return;
    const noise  = candle && typeof candle.noise === 'number' && isFinite(candle.noise)
        ? candle.noise : null;
    const points = spread && typeof spread.points === 'number' && isFinite(spread.points)
        ? spread.points : null;
    if (noise === null || points === null || (noise <= 0 && points <= 0)) {
        el.style.display = 'none';
        return;
    }
    // Radius by value on a shared scale, so the two discs are directly
    // comparable; a floor keeps the smaller one visible when the ratio is wild.
    const max = Math.max(noise, points);
    const R = function(v) { return 3 + 9 * (max > 0 ? Math.max(0, v) / max : 0); };
    const discs = [
        { r: R(points), color: _SPREAD_COLOR },
        { r: R(noise),  color: _NOISE_COLOR },
    ].sort(function(a, b) { return b.r - a.r; });  // biggest behind
    const svg = '<svg width="26" height="26" viewBox="0 0 26 26" aria-hidden="true">'
        + discs.map(function(d) {
            return '<circle cx="13" cy="13" r="' + d.r.toFixed(2) + '" fill="'
                + d.color + '" fill-opacity="0.28" stroke="' + d.color
                + '" stroke-width="1"></circle>';
        }).join('')
        + '</svg>';
    // The ratio is the actionable number: above 1 the tick noise alone can trip
    // a stop placed one spread away.
    const ratio = points > 0 ? noise / points : null;
    const ratioColor = ratio === null ? '#94a3b8' : (ratio > 1 ? '#ef4444' : '#4ade80');
    el.innerHTML = svg
        + '<span style="color:#94a3b8;">Noise</span>'
        + (ratio === null ? '' : ' <span style="color:' + ratioColor
            + ';font-weight:600;">×' + ratio.toFixed(2) + '</span>');
    el.title = 'Noise band ' + _fmtPoints(noise) + ' vs spread '
        + _fmtPoints(points) + ' (price points) — '
        + (ratio !== null && ratio > 1
            ? 'tick noise alone is wider than the spread'
            : 'the spread is wider than the tick noise');
    el.style.display = 'flex';
}

// Show the header exit controls — close now, and the two queued closes — only
// while the epic on screen has an OPEN trade. The immediate Close appears
// whatever the sign of the running P&L: banking a gain and cutting a loss are
// both legitimate manual calls. Its label carries the (signed) P&L that would be
// realised by clicking it, red in the red so the loss is never clicked blind.
function _updateChartCloseControls() {
    const t = _chartOpenTrade;
    const open = !!t && t.state === 'open';
    ['chart-arm-zero-btn', 'chart-arm-custom-btn', 'chart-stop-custom-btn'].forEach(function(id) {
        const b = document.getElementById(id);
        if (b) b.style.display = open ? '' : 'none';
    });
    _renderChartArmed(open ? t : null);

    const btn = document.getElementById('chart-close-btn');
    if (!btn) return;
    // A close is being confirmed / sent: leave the button exactly as the close
    // flow left it, so the 3 s chart refresh can't wipe its in-flight state.
    if (btn.dataset.busy === '1') return;
    if (!open) {
        btn.style.display = 'none';
        return;
    }
    const pnl = typeof t.pnl === 'number' && isFinite(t.pnl) ? t.pnl : null;
    btn.style.display = '';
    btn.disabled = false;
    // Clear any ✓/✗ feedback colours left by a previous close attempt.
    btn.style.background = '';
    btn.style.color = '';
    if (pnl === null) {
        btn.textContent = 'Close';
        return;
    }
    btn.style.color = pnl >= 0 ? '#4ade80' : '#ef4444';
    btn.textContent = 'Close ' + (pnl >= 0 ? '+' : '') + pnl.toFixed(2) + ' €';
}

// ── Queued close (armed euro target) ─────────────────────────────────────────
// Paint the badge stating the standing order: what the monitor is waiting for,
// and a click to cancel it. Hidden when nothing is armed.
function _renderChartArmed(trade) {
    const el = document.getElementById('chart-modal-armed');
    if (!el) return;
    const target = trade && typeof trade.euroTarget === 'number'
        && isFinite(trade.euroTarget) ? trade.euroTarget : null;
    if (target === null) {
        el.style.display = 'none';
        return;
    }
    el.innerHTML = '<span style="color:#94a3b8;">⏳ Closes above</span> '
        + '<span style="color:#60a5fa;font-weight:600;">'
        + (target >= 0 ? '+' : '') + target.toFixed(2) + ' €</span> '
        + '<button onclick="disarmChartEuroTarget(this)" '
        + 'title="Cancel this queued close" '
        + 'style="background:none;border:none;color:#ef4444;cursor:pointer;'
        + 'font-size:0.82rem;padding:0 2px;">✕</button>';
    el.style.display = 'block';
}

// Arm (``euro`` a number) or disarm (``euro`` null) the queued close on the
// trade currently shown. Nothing reaches IG: the order is a standing instruction
// the monitor honours on the tick the running P&L clears the threshold.
async function armChartEuroTarget(btn, euro) {
    const t = _chartOpenTrade;
    if (!t) return;
    const orig = btn ? btn.textContent : '';
    if (btn) { btn.disabled = true; btn.textContent = '…'; }
    try {
        const res = await fetch('/api/positions/euro-target/' + t.id, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ euro: euro }),
        });
        const data = await res.json().catch(function() { return {}; });
        if (res.ok) {
            if (euro === null) {
                showToast('Queued close cancelled', _chartModalEpic || '', 'info');
            } else {
                showToast(
                    'Queued close armed',
                    'Closes as soon as the P&L is above ' + euro.toFixed(2) + ' €',
                    'success'
                );
            }
            t.euroTarget = euro;
            _renderChartArmed(t);
            if (_chartModalEpic) _loadChart(_chartModalEpic, false);
        } else {
            showToast('Not armed', data.error || 'Rejected', 'error');
        }
    } catch (e) {
        showToast('Not armed', e.message, 'error');
    } finally {
        if (btn) { btn.disabled = false; btn.textContent = orig; }
    }
}

// Ask for the threshold, then arm. Pre-filled with the armed value if any, else
// the running P&L rounded down to the euro — the figure the user is looking at.
function armChartEuroTargetPrompt(btn) {
    const t = _chartOpenTrade;
    if (!t) return;
    const armed = typeof t.euroTarget === 'number' && isFinite(t.euroTarget)
        ? t.euroTarget : null;
    const pnl = typeof t.pnl === 'number' && isFinite(t.pnl) ? t.pnl : 0;
    const preset = armed !== null ? armed : Math.floor(pnl);
    const raw = window.prompt(
        'Close ' + (_chartModalEpic || 'this position')
            + ' as soon as its P&L is above… (€, e.g. -20)',
        String(preset)
    );
    if (raw === null) return;
    const euro = parseFloat(String(raw).replace(',', '.').trim());
    if (!isFinite(euro)) {
        showToast('Not armed', 'Enter a euro figure, e.g. -20', 'error');
        return;
    }
    armChartEuroTarget(btn, euro);
}

function disarmChartEuroTarget(btn) { armChartEuroTarget(btn, null); }

// ── Basket book target (OPEN tile) ───────────────────────────────────────────
// Replace the automatic +1 ATR15 target of the basket close (``euro`` a number)
// or restore it (``euro`` null). Written on every open leg; nothing reaches IG.
async function setBasketTarget(btn, euro) {
    const orig = btn ? btn.textContent : '';
    if (btn) { btn.disabled = true; btn.textContent = '…'; }
    try {
        const res = await fetch('/api/basket/target', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ euro: euro }),
        });
        const data = await res.json().catch(function() { return {}; });
        if (res.ok) {
            showToast(
                euro === null ? 'Basket target: automatic' : 'Basket target set',
                euro === null
                    ? 'Back to +1 ATR15'
                    : 'Closes the book as soon as it is above '
                        + (euro >= 0 ? '+' : '') + euro.toFixed(2) + ' €',
                'success'
            );
        } else {
            showToast('Target not set', data.error || 'Rejected', 'error');
        }
    } catch (e) {
        showToast('Target not set', e.message, 'error');
    } finally {
        if (btn) { btn.disabled = false; btn.textContent = orig; }
    }
}

function editBasketTarget(btn, current) {
    const raw = window.prompt(
        'Close the whole basket as soon as the book is above… (€, e.g. 10)',
        String(current)
    );
    if (raw === null) return;
    const euro = parseFloat(String(raw).replace(',', '.').trim());
    if (!isFinite(euro)) {
        showToast('Target not set', 'Enter a euro figure, e.g. 10', 'error');
        return;
    }
    setBasketTarget(btn, euro);
}

function resetBasketTarget(btn) { setBasketTarget(btn, null); }

// Manual exit of the position currently shown on the chart, reusing the same
// confirm + toast flow as the positions table.
async function closeChartPosition(btn) {
    if (!_chartOpenTrade || !_chartModalEpic) return;
    btn.dataset.busy = '1';
    try {
        await closePosition(_chartOpenTrade.id, _chartModalEpic, btn);
    } finally {
        delete btn.dataset.busy;
    }
}

// ── Euro P&L on the price scale ──────────────────────────────────────────────
// The y-axis is a %-of-range scale; each 5 % tick also states the euro P&L the
// bid reaching that price would realise, so risk and potential gain read at a
// glance. Reference position:
//   - the OPEN trade, when there is one (its open level, side and €/point — the
//     same math as the stop-line suffixes and the running P&L badge);
//   - otherwise a hypothetical minimum-size BUY opened now on the last offer
//     (€/point from the spread cache, the quantity a real open takes). Filled on
//     the offer, exited on the bid: the spread is already counted, so "+0 €" is
//     break-even.
// Returns null when no €/point is known yet (plain % ticks are drawn instead).
function _euroAxisRef(openTrade, spread, lastOffer) {
    if (openTrade) {
        const epp = openTrade.euroPerPoint;
        if (typeof epp !== 'number' || !epp || typeof openTrade.open !== 'number') return null;
        return { open: openTrade.open, epp: epp, sell: openTrade.direction === 'SELL', live: true };
    }
    const epp = spread && typeof spread.euroPerPoint === 'number' ? spread.euroPerPoint : null;
    if (!epp || typeof lastOffer !== 'number' || !isFinite(lastOffer)) return null;
    return { open: lastOffer, epp: epp, sell: false, live: false };
}

function _fmtEuroTick(pnl) {
    const abs = Math.abs(pnl);
    const digits = abs >= 10 ? 0 : (abs >= 1 ? 1 : 2);
    const shown = abs.toFixed(digits);
    if (Number(shown) === 0) return '<span style="color:#cbd5e1;">0 €</span>';
    const color = pnl > 0 ? '#4ade80' : '#ef4444';
    return '<span style="color:' + color + ';">' + (pnl > 0 ? '+' : '−') + shown + ' €</span>';
}

// Tick values/labels for the %-scale: "85%  +5 €" (green gain, red loss).
function _euroAxisTicks(lo, range, ref) {
    const vals = [], text = [];
    for (let p = 0; p <= 100; p += 5) {
        vals.push(p);
        const price = lo + (p / 100) * range;
        const move = ref.sell ? (ref.open - price) : (price - ref.open);
        text.push(p + '%  ' + _fmtEuroTick(move * ref.epp));
    }
    return { vals: vals, text: text };
}

// Fetch the whole-day curve for ``epic`` and (re)draw it. ``initial`` paints the
// "Loading…"/error placeholders and uses Plotly.newPlot; a refresh keeps the
// current chart visible and uses Plotly.react for a flicker-free in-place update.
async function _loadChart(epic, initial) {
    const container = document.getElementById('chart-container');
    try {
        const res = await fetch('/api/chart/' + encodeURIComponent(epic));
        if (!res.ok) throw new Error('HTTP ' + res.status);
        const data = await res.json();
        // A slow response that lands after the modal was closed or switched to
        // another epic must not paint over the current view.
        if (_chartModalEpic !== epic) return;
        const candles = data.candles || [];
        if (!candles.length) {
            if (initial) {
                container.innerHTML = '<div style="color:#64748b;padding:3rem;text-align:center;">No price data available yet.</div>';
            }
            return;
        }
        const trades = data.trades || [];
        // Pre-open projection (break-even / margin / profit as if a BUY opened
        // now). Present only on trade-less "global" charts; drawn very discreetly.
        const projection = (!trades.length && data.projection) ? data.projection : null;
        _setChartTitle(data.name || epic);
        _setChartEpicLabel(epic);
        _renderChartPnl(trades);
        _renderChartSpread(data.spread);
        _renderChartShape(data.shape);
        _renderChartMarketClose(data.marketClose);
        _renderChartNoise(candles[candles.length - 1], data.spread);
        const rawBids = candles.map(function(c) { return c.bid; });
        // Offer (ask) curve. A long is filled on the offer, so level_open/zero sit
        // on this curve, not the bid one; without it the entry marker floats a
        // spread above the only visible line. Fall back to bid when absent.
        const rawOffers = candles.map(function(c) {
            return (typeof c.offer === 'number') ? c.offer : c.bid;
        });
        // Convert UTC → Paris naive strings so Plotly displays the correct local hour.
        const timestamps = candles.map(function(c) { return _toParisNaive(c.t); });

        // Normalisation bounds: include both curves and every trade's price levels
        // so their lines stay inside the [0, 100]% view even when stop/target sit
        // outside the recent bid range.
        // Noise-adjusted bid: the raw bid minus the per-candle adverse tick-noise
        // band the zone gates test against (server-computed, in price points). Sits
        // just under the bid; where IT clears break-even / margin is where the
        // updaters treat the bid as genuinely in the band / profit zone (not mere
        // bid/offer churn). Falls back to the raw bid when the band is absent.
        const rawNoiseBid = candles.map(function(c) {
            return (typeof c.noise === 'number' && isFinite(c.noise)) ? c.bid - c.noise : c.bid;
        });
        let lo = Math.min(Math.min.apply(null, rawBids), Math.min.apply(null, rawOffers),
                          Math.min.apply(null, rawNoiseBid));
        let hi = Math.max(Math.max.apply(null, rawBids), Math.max.apply(null, rawOffers));
        trades.forEach(function(t) {
            ['open', 'openBid', 'zero', 'margin', 'profitTrigger', 'profit10', 'stopLoose', 'stopFollower', 'target', 'close'].forEach(function(k) {
                const v = t[k];
                if (typeof v === 'number' && isFinite(v)) {
                    if (v < lo) lo = v;
                    if (v > hi) hi = v;
                }
            });
            // Either stop (follower / loose) can ratchet above the initial level,
            // so fold both whole stepped trajectories into the bounds too — else a
            // high stop would be clipped at the top of the view.
            (t.stopsFollower || []).concat(t.stopsLoose || []).forEach(function(pt) {
                const v = pt.level;
                if (typeof v === 'number' && isFinite(v)) {
                    if (v < lo) lo = v;
                    if (v > hi) hi = v;
                }
            });
        });
        // Fold the projected levels in too so the discreet break-even / margin /
        // profit lines stay inside the view (they sit at/above the current price).
        if (projection) {
            ['zero', 'margin', 'profitTrigger'].forEach(function(k) {
                const v = projection[k];
                if (typeof v === 'number' && isFinite(v)) {
                    if (v < lo) lo = v;
                    if (v > hi) hi = v;
                }
            });
        }
        const range = hi - lo;
        const toPct = function(v) { return range === 0 ? 50 : (v - lo) / range * 100; };
        // Remember the scale so the right-edge stop buttons can map a %-mark back
        // to an absolute price, and the open trade they act on (if any).
        _chartLo = lo;
        _chartRange = range;
        _chartOpenTrade = trades.find(function(t) { return t.state === 'open'; }) || null;
        _updateChartCloseControls();

        // Candle timestamps as epoch ms (parsed in the browser's local tz; all
        // values use the same convention so differences and round-trips are
        // consistent regardless of which tz that is).
        const candleMs = timestamps.map(function(t) { return new Date(t).getTime(); });
        const _pad2 = function(n) { return String(n).padStart(2, '0'); };
        const _msToParisNaive = function(ms) {
            const d = new Date(ms);
            return d.getFullYear() + '-' + _pad2(d.getMonth() + 1) + '-' + _pad2(d.getDate()) +
                'T' + _pad2(d.getHours()) + ':' + _pad2(d.getMinutes()) + ':' + _pad2(d.getSeconds());
        };

        // Gaps in the 1-minute tick stream: the livestream records one bid per
        // minute, so two consecutive candles more than ~1.5 min apart mean the
        // bot/stream was offline and minutes are missing. Each such hole is (a)
        // broken out of the curves — a null point is inserted so no straight line
        // is drawn across a period with no data — and (b) shaded with a grey band
        // so the outage is visible rather than silently interpolated.
        const GAP_MS = 90 * 1000;  // > 1.5 × the 60 s expected cadence
        const gapAfter = {};       // index i ⇒ a gap sits between candle i and i+1
        const gapRects = [];       // shaded-band shapes, one per gap
        for (let i = 1; i < candleMs.length; i++) {
            if (candleMs[i] - candleMs[i - 1] > GAP_MS) {
                gapAfter[i - 1] = true;
                gapRects.push({
                    type: 'rect', xref: 'x', yref: 'paper',
                    x0: timestamps[i - 1], x1: timestamps[i], y0: 0, y1: 1,
                    fillcolor: 'rgba(148,163,184,0.14)', line: { width: 0 },
                    layer: 'below'
                });
            }
        }

        // Trailing gap — the feed has gone silent up to NOW. The x-axis auto-ranges
        // to the last candle, so a dead subscription (or a market that closed mid
        // session) otherwise renders as a chart that simply ends: visually
        // indistinguishable from one that is up to date. Extend the view to now and
        // shade the silent stretch with the same grey band as the internal gaps, so
        // the outage reads at a glance instead of hiding at the right edge.
        // ``now`` goes through the same Paris-naive → local-parse convention as the
        // candle timestamps, so the two are directly comparable.
        const nowParis = _toParisNaive(new Date().toISOString());
        const nowMs = new Date(nowParis).getTime();
        const lastCandleMs = candleMs.length ? candleMs[candleMs.length - 1] : null;
        const silenceMs = lastCandleMs === null ? 0 : nowMs - lastCandleMs;
        const feedSilent = silenceMs > GAP_MS;
        if (feedSilent) {
            gapRects.push({
                type: 'rect', xref: 'x', yref: 'paper',
                x0: timestamps[timestamps.length - 1], x1: nowParis, y0: 0, y1: 1,
                fillcolor: 'rgba(148,163,184,0.14)', line: { width: 0 },
                layer: 'below'
            });
        }

        // Silence duration, as "42 min" / "2 h 07".
        const _fmtSilence = function(ms) {
            const mins = Math.round(ms / 60000);
            return mins < 60
                ? mins + ' min'
                : Math.floor(mins / 60) + ' h ' + _pad2(mins % 60);
        };

        // Rebuild a trace's parallel (x, y, customdata) arrays with a null point
        // inserted mid-gap, so Plotly breaks the line there (markers skip nulls).
        function breakGaps(ys, cds) {
            const x = [], y = [], cd = [];
            for (let i = 0; i < ys.length; i++) {
                x.push(timestamps[i]); y.push(ys[i]); cd.push(cds[i]);
                if (gapAfter[i]) {
                    x.push(_msToParisNaive((candleMs[i] + candleMs[i + 1]) / 2));
                    y.push(null); cd.push(null);
                }
            }
            return { x: x, y: y, customdata: cd };
        }

        const bidCurve = breakGaps(rawBids.map(toPct), rawBids);
        const noiseCurve = breakGaps(rawNoiseBid.map(toPct), rawNoiseBid);

        const traces = [{
            x: bidCurve.x,
            y: bidCurve.y,
            customdata: bidCurve.customdata,
            type: 'scatter',
            // A bold round marker on every candle so each recorded tick is
            // visible as a point on the orange bid curve, not just a line.
            mode: 'lines+markers',
            connectgaps: false,
            line: { color: '#E07B39', width: 1.5 },
            marker: { color: '#E07B39', size: 5, symbol: 'circle' },
            name: 'Bid close',
            // Hover shows the tick's reading time (HH:MM:SS) instead of the
            // meaningless normalised %-of-range value, plus the bid price.
            hovertemplate: '%{x|%H:%M:%S}<br>Bid: %{customdata:.4f}<extra></extra>'
        }, {
            // Noise-adjusted bid (bid − adverse tick-noise band): a dim orange line
            // just below the bid. When this trace — not the raw bid — clears the
            // Break-even / Margin lines is when the zone updaters stop reading the
            // move as churn, so it explains why a stop does (or does not) ratchet.
            x: noiseCurve.x,
            y: noiseCurve.y,
            customdata: noiseCurve.customdata,
            type: 'scatter',
            mode: 'lines',
            connectgaps: false,
            line: { color: 'rgba(224,123,57,0.4)', width: 1, dash: 'dot' },
            name: 'Bid − noise',
            hovertemplate: '%{x|%H:%M:%S}<br>Bid − noise: %{customdata:.4f}<extra></extra>'
        }];
        // Grey bands over the offline gaps sit under everything else.
        const shapes = gapRects.slice();
        const annotations = [];

        // Make the trailing silence visible: an invisible anchor point at ``now``
        // pulls the auto-ranged x-axis out to it (a shape alone does not extend the
        // range, and keeping autorange is what preserves double-click zoom reset),
        // and a label inside the grey band states how long the feed has been mute.
        if (feedSilent) {
            traces.push({
                x: [nowParis], y: [50],
                type: 'scatter', mode: 'markers',
                marker: { color: 'rgba(0,0,0,0)', size: 1 },
                hoverinfo: 'skip', showlegend: false,
                name: 'now'
            });
            annotations.push({
                xref: 'x', x: nowParis, xanchor: 'right',
                yref: 'paper', y: 0.5, yanchor: 'middle',
                text: 'no data · ' + _fmtSilence(silenceMs) + '  ',
                showarrow: false,
                font: { color: '#94a3b8', size: 10 },
                bgcolor: 'rgba(28,23,20,0.7)'
            });
        }

        // Potential-loss suffix for a stop line: the euro P&L the OPEN trade
        // ``t`` would realise if the bid reached ``level``. Mirrors the server's
        // _euro_pnl — (level − open) × €/point for a long, the reverse for a short
        // — so the figure matches the running P&L badge. Empty string unless the
        // trade is open and its €/point is known (so closed/historical stop lines
        // and pre-open charts carry no misleading loss figure).
        function _euroSuffix(t, level) {
            if (!t || t.state !== 'open') return '';
            const epp = t.euroPerPoint;
            if (typeof epp !== 'number' || !epp || typeof t.open !== 'number') return '';
            if (typeof level !== 'number' || !isFinite(level)) return '';
            const move = (t.direction === 'SELL') ? (t.open - level) : (level - t.open);
            const pnl  = move * epp;
            const sign = pnl >= 0 ? '+' : '−';
            return '  (' + sign + Math.abs(pnl).toFixed(2) + ' €)';
        }

        // Horizontal reference line + right-anchored price label for one level.
        // De-duplicated so trades sharing a level don't stack identical lines.
        // ``euroTrade`` (optional): when given, the label also shows the euro P&L
        // that trade would realise at ``value`` (used on the stop lines).
        const _seenLevels = {};
        function addLevelLine(value, color, dash, label, euroTrade) {
            if (typeof value !== 'number' || !isFinite(value)) return;
            const key = label + ':' + value.toFixed(4);
            if (_seenLevels[key]) return;
            _seenLevels[key] = true;
            const y = toPct(value);
            shapes.push({
                type: 'line', xref: 'paper', x0: 0, x1: 1, yref: 'y', y0: y, y1: y,
                line: { color: color, width: 1.2, dash: dash }
            });
            annotations.push({
                xref: 'paper', x: 1, xanchor: 'right', yref: 'y', y: y, yanchor: 'bottom',
                text: label + ' ' + value.toFixed(4) + _euroSuffix(euroTrade, value),
                showarrow: false,
                font: { color: color, size: 10 }, bgcolor: 'rgba(28,23,20,0.7)'
            });
        }

        // Discreet projected reference line for a pre-open chart: a faint, thin,
        // dotted line + a small left-anchored "(proj.)" label. Shows where a level
        // WOULD sit if a BUY opened now, without the visual weight of a real
        // position's indicator. Never drawn once a trade exists on the epic.
        function addProjectionLine(value, color, label) {
            if (typeof value !== 'number' || !isFinite(value)) return;
            const y = toPct(value);
            shapes.push({
                type: 'line', xref: 'paper', x0: 0, x1: 1, yref: 'y', y0: y, y1: y,
                line: { color: color, width: 1, dash: 'dot' }
            });
            annotations.push({
                xref: 'paper', x: 0, xanchor: 'left', yref: 'y', y: y, yanchor: 'bottom',
                text: label + ' (proj.)', showarrow: false,
                font: { color: color, size: 9 }, bgcolor: 'rgba(28,23,20,0.45)'
            });
        }

        // Time at which the bid curve crosses ``target``, nearest to ``refMs``.
        // Markers carry a real price (the open bid / the close fill), but the
        // recorded execution time can sit a candle off during a fast move, leaving
        // the diamond hanging above/below the bid line. We keep the price and slide
        // the marker along X to where the bid actually equals it, dropping the
        // diamond onto the curve (the vertical line shifts with it). Capped to a
        // few minutes so a price that only recurs far away never yanks the marker
        // across the chart. Returns null when no nearby crossing exists.
        const _SNAP_CAP_MS = 6 * 60 * 1000;
        function _snapMsToBid(target, refMs) {
            if (typeof target !== 'number' || !isFinite(target) || candleMs.length < 2) return null;
            let best = null, bestDist = Infinity;
            for (let i = 1; i < rawBids.length; i++) {
                const a = rawBids[i - 1], b = rawBids[i];
                if (target < Math.min(a, b) || target > Math.max(a, b)) continue;
                const f = (b === a) ? 0 : (target - a) / (b - a);
                const tCross = candleMs[i - 1] + f * (candleMs[i] - candleMs[i - 1]);
                const dist = Math.abs(tCross - refMs);
                if (dist < bestDist) { bestDist = dist; best = tCross; }
            }
            return (best !== null && bestDist <= _SNAP_CAP_MS) ? best : null;
        }

        // Vertical time marker + diamond point + top time label for an event.
        // ``value`` is the real bid-side price (openBid = bid at open, one spread
        // below Break-even; level_close = the sell fill at exit). We snap the
        // marker's X to where the bid curve equals that price so the diamond lands
        // on the curve; the visible label keeps the broker's true execution time.
        // ``estimated`` = the level/time were derived (position closed outside the
        // bot, not a captured fill): drawn as a hollow marker with an "(est.)"
        // tag so it is not mistaken for a real stop/limit execution.
        // ``symbol`` overrides the default diamond — the entry marker passes a
        // triangle pointing the way the position was taken (up = BUY, down =
        // SELL), so the trade's side is readable straight off the curve.
        function addEventMarker(timeStr, value, color, label, estimated, symbol) {
            if (!timeStr || typeof value !== 'number' || !isFinite(value)) return;
            const realHhmm = _toParisNaive(timeStr).slice(11, 16);
            const refMs = new Date(_toParisNaive(timeStr)).getTime();
            const snapped = _snapMsToBid(value, refMs);
            const xParis = snapped !== null ? _msToParisNaive(snapped) : _toParisNaive(timeStr);
            const tag = estimated ? ' (est.)' : '';
            const sym = symbol || 'diamond';
            shapes.push({
                type: 'line', xref: 'x', x0: xParis, x1: xParis, yref: 'paper', y0: 0, y1: 1,
                line: { color: color, width: 1, dash: 'dash' }
            });
            annotations.push({
                xref: 'x', x: xParis, yref: 'paper', y: 1, yanchor: 'bottom',
                text: label + ' ' + realHhmm + tag, showarrow: false,
                font: { color: color, size: 10 }, bgcolor: 'rgba(28,23,20,0.7)'
            });
            traces.push({
                x: [xParis], y: [toPct(value)], customdata: [value],
                type: 'scatter', mode: 'markers', name: label,
                marker: estimated
                    ? { color: 'rgba(0,0,0,0)', size: 10, symbol: sym + '-open',
                        line: { color: color, width: 2 } }
                    : { color: color, size: sym === 'diamond' ? 9 : 12, symbol: sym,
                        line: { color: '#1c1714', width: 1 } },
                hovertemplate: label + ' ' + realHhmm + tag + ': %{customdata:.4f}<extra></extra>'
            });
        }

        // Stepped stop trajectory: one protective stop's real path over the trade
        // — the initial level plus every ratchet update. Each point holds until
        // the next update (Plotly 'hv' = step-after); the last level is carried to
        // the exit (or last candle for a still-open trade) so the line spans the
        // whole trade. Drawn once per stop (the bot software stop and the IG
        // broker stop), each in its own colour/label, replacing the old single
        // flat line that only showed the frozen initial level and never matched
        // the live stop at exit once it had ratcheted up. Returns true when a
        // stepped line was drawn, false to let the caller fall back to a flat one.
        function addStopStep(stops, closeTimeStr, color, label, dash, euroTrade) {
            if (!Array.isArray(stops) || !stops.length) return false;
            const xs = [], ys = [];
            stops.forEach(function(pt) {
                if (typeof pt.level !== 'number' || !isFinite(pt.level)) return;
                xs.push(_toParisNaive(pt.t));
                ys.push(toPct(pt.level));
            });
            if (!xs.length) return false;
            // Carry the last level to the exit so the step spans the trade.
            const endX = closeTimeStr
                ? _toParisNaive(closeTimeStr)
                : timestamps[timestamps.length - 1];
            xs.push(endX);
            ys.push(ys[ys.length - 1]);
            const last = stops[stops.length - 1].level;
            traces.push({
                x: xs, y: ys,
                type: 'scatter', mode: 'lines', name: label,
                line: { color: color, width: 1.2, shape: 'hv', dash: dash || 'solid' },
                hoverinfo: 'skip'
            });
            annotations.push({
                xref: 'paper', x: 1, xanchor: 'right', yref: 'y',
                y: toPct(last), yanchor: 'bottom',
                text: label + ' ' + last.toFixed(4) + _euroSuffix(euroTrade, last),
                showarrow: false,
                font: { color: color, size: 10 }, bgcolor: 'rgba(28,23,20,0.7)'
            });
            return true;
        }

        // Close reasons whose exit level/time were derived (the position vanished
        // from IG), not captured from a real fill — flagged as estimated.
        const _ESTIMATED_CLOSE = { closed_externally: 1, not_found_in_ig: 1 };

        // Draw every trade's levels and entry/exit markers.
        trades.forEach(function(t) {
            addLevelLine(t.target, '#4ade80', 'solid', 'Target');
            // Break-even line = the open offer (level_zero) = the bid at open
            // plus the spread. For a long this MUST sit one spread above the
            // entry: you buy on the offer, so the bid has to climb back through
            // the spread before the trade is flat. The Entry diamond is drawn on
            // the bid (openBid = level_zero - spread), so the gap up to this line
            // is exactly the spread; the bid curve reaching it = break-even.
            addLevelLine(t.zero, '#cbd5e1', 'solid', 'Break-even');
            // Margin line = break-even + noise margin (frozen at open): the
            // boundary between the break-even band (zone 2, CLOSE_ZONEMARGE) and
            // the secure zone (zone 3, CLOSE_ZONESECURE). Cyan, dashed, sitting
            // visually between break-even and the profit trailing.
            addLevelLine(t.margin, '#22d3ee', 'dash', 'Margin');
            // Profit trigger = margin + one more noise margin (frozen at open):
            // the boundary between the secure zone (zone 3, CLOSE_ZONESECURE) and
            // real profit (zone 4, CLOSE_ZONEPROFIT). Above it the stop trails
            // progressively. Teal, dashed, sitting just above the Margin line.
            addLevelLine(t.profitTrigger, '#2dd4bf', 'dash', 'Profit');
            // Two protective stops, each its own line. Prefer the real stepped
            // path; fall back to a flat line at the scalar level for positions
            // opened before the history was captured.
            //   - Follower (red, solid): the application-side trailing stop that
            //     ratchets up with the market past break-even + margin — the level
            //     a close is actually decided on between two bid polls.
            //   - Loose (violet, dashed): the protective stop resting at the
            //     broker (the gap-safety net). It can sit BELOW the follower (IG's
            //     min-distance rule widened it at open), which is why a close can
            //     fire on the follower while this line is still untouched.
            // For an OPEN trade both stop lines also show the euro P&L the
            // position would realise if the bid reached them (the potential loss
            // the user watches); ``_euroSuffix`` is a no-op for closed trades.
            if (!addStopStep(t.stopsFollower, t.closeTime, '#ef4444', 'Follower', 'solid', t)) {
                addLevelLine(t.stopFollower, '#ef4444', 'solid', 'Follower', t);
            }
            if (!addStopStep(t.stopsLoose, t.closeTime, '#a78bfa', 'Loose', 'dot', t)) {
                addLevelLine(t.stopLoose, '#a78bfa', 'dot', 'Loose', t);
            }
            // Entry marker: the label states the side ("Entry BUY" / "Entry SELL")
            // and the marker is a triangle pointing that way. Mandatory now that
            // the live opener (open_fade) is two-sided — the geometry alone is
            // ambiguous, and the header's Buy/Sell buttons are actions, not state.
            const dir = (t.direction || '').toUpperCase();
            const entryLabel = (dir === 'BUY' || dir === 'SELL') ? 'Entry ' + dir : 'Entry';
            const entrySymbol = dir === 'SELL' ? 'triangle-down'
                              : dir === 'BUY' ? 'triangle-up' : 'diamond';
            addEventMarker(t.openTime, t.openBid, '#E0B341', entryLabel, false, entrySymbol);
            addEventMarker(t.closeTime, t.close, '#60a5fa', 'Exit',
                !!_ESTIMATED_CLOSE[t.closeReason]);
        });

        // Pre-open chart only: draw the discreet projected break-even / margin /
        // profit lines. Faint, dotted, low-weight — a hint of the levels a fresh
        // BUY would need to reach, never the bold indicators a real position gets.
        if (projection) {
            addProjectionLine(projection.zero, 'rgba(203,213,225,0.45)', 'Break-even');
            addProjectionLine(projection.margin, 'rgba(34,211,238,0.45)', 'Margin');
            addProjectionLine(projection.profitTrigger, 'rgba(45,212,191,0.45)', 'Profit');
        }
        const xIsDate = true;

        // Euro P&L next to each %-tick (open trade, else a fresh min-size BUY).
        const euroRef = (range > 0)
            ? _euroAxisRef(_chartOpenTrade, data.spread, rawOffers[rawOffers.length - 1])
            : null;
        const euroTicks = euroRef ? _euroAxisTicks(lo, range, euroRef) : null;
        const yaxis = {
            gridcolor: '#2d2319',
            zerolinecolor: '#2d2319',
            ticksuffix: '%',
            range: [-3, 103],
            title: ''
        };
        if (euroTicks) {
            yaxis.tickmode = 'array';
            yaxis.tickvals = euroTicks.vals;
            yaxis.ticktext = euroTicks.text;
            yaxis.ticksuffix = '';
            // States which position the euro figures refer to.
            yaxis.title = {
                text: euroRef.live ? '€ P&L of the open trade' : '€ P&L if BUY now (min size)',
                font: { size: 10, color: '#64748b' },
                standoff: 4
            };
        }

        const layout = {
            paper_bgcolor: '#1c1714',
            plot_bgcolor: '#1c1714',
            font: { color: '#94a3b8', size: 11 },
            // Widen the right margin into a gutter for the stop buttons when the
            // epic has an open position; the price-level labels (anchored at the
            // plot's right edge) then sit just left of that gutter.
            // The left margin widens to fit the euro P&L next to each %-tick.
            margin: { l: euroTicks ? 125 : 55, r: _chartOpenTrade ? 52 : 20, t: 22, b: 50 },
            showlegend: false,
            shapes: shapes,
            annotations: annotations,
            xaxis: {
                gridcolor: '#2d2319',
                zerolinecolor: '#2d2319',
                type: xIsDate ? 'date' : 'linear',
                tickformat: xIsDate ? '%H:%M' : '',
                title: ''
            },
            yaxis: yaxis,
        };
        const config = { responsive: true, displayModeBar: false };
        // newPlot for the first paint (clears the Loading placeholder); react for
        // refreshes so the chart updates in place without flicker or reset zoom.
        if (initial) {
            Plotly.newPlot(container, traces, layout, config);
            // Freeze the live refresh while the user zooms/pans this fresh plot.
            _attachChartZoomListener(container);
        } else {
            Plotly.react(container, traces, layout, config);
        }
        // Right-edge stop buttons — only when this epic has an open position.
        _renderStopButtons(container, _chartOpenTrade, lo, range);
    } catch(e) {
        // Only blank the chart on an initial-load failure; a transient refresh
        // error should leave the last good chart on screen.
        if (initial) {
            container.innerHTML = '<div style="color:#ef4444;padding:3rem;text-align:center;">Failed to load data: ' + e.message + '</div>';
        }
    }
}

function closeChartModal() {
    if (_chartRefreshTimer) { clearInterval(_chartRefreshTimer); _chartRefreshTimer = null; }
    _chartModalEpic = null;
    _chartEpicList  = [];
    _chartEpicIndex = -1;
    _chartOpenTrade = null;
    _clearStopButtons();
    _updateChartCloseControls();
    _setChartZoomed(false);
    document.getElementById('chart-modal').style.display = 'none';
    Plotly.purge(document.getElementById('chart-container'));
}

// ── Server log filter ─────────────────────────────────────────────────────────
let _currentLogFilter = 'all';

function filterLogs(level, _btn) {
    _currentLogFilter = level;
    _reapplyLogFilter();
}

function _reapplyLogFilter() {
    document.querySelectorAll('.log-filter-btn').forEach(function(btn) {
        btn.classList.toggle('active', btn.dataset.level === _currentLogFilter);
    });
    document.querySelectorAll('.log-row').forEach(function(row) {
        const show = _currentLogFilter === 'all' || row.dataset.level === _currentLogFilter;
        row.style.display = show ? '' : 'none';
    });
}

lucide.createIcons();
