// API Client Module with Fetch Interceptor and CSRF Management
import { showError } from './ui.js';

let cachedCsrfToken = null;
let csrfPromise = null;

// Global fetch reference for interceptor
const originalFetch = window.fetch;

const FETCH_TIMEOUT_MS = 15000;
export const PANIC_TIMEOUT_MS = 90000;
const NOTIFIED_STATUSES = new Set([401, 403, 422, 429, 500, 503]);

// Helper to verify same-origin destinations
function isSameOrigin(url) {
    if (typeof url !== 'string') {
        return false;
    }
    // Relative URLs are always same-origin
    if (!url.startsWith('http://') && !url.startsWith('https://') && !url.startsWith('//')) {
        return true;
    }
    try {
        const targetUrl = new URL(url, window.location.href);
        return targetUrl.origin === window.location.origin;
    } catch (e) {
        return false;
    }
}

function getPathname(url) {
    try {
        return new URL(String(url), window.location.href).pathname;
    } catch (e) {
        return String(url).split('?')[0];
    }
}

function setRequestHeader(options, name, value) {
    if (!options.headers) {
        options.headers = {};
    }
    if (typeof Headers !== 'undefined' && options.headers instanceof Headers) {
        options.headers.set(name, value);
    } else {
        options.headers = { ...options.headers, [name]: value };
    }
}

function parseRetryAfterHeader(value) {
    if (value === null || value === undefined) return null;
    const raw = String(value).trim();
    if (!raw) return null;
    if (/^\d+$/.test(raw)) {
        return Number(raw);
    }
    const parsedDate = Date.parse(raw);
    if (Number.isFinite(parsedDate)) {
        return Math.max(0, Math.ceil((parsedDate - Date.now()) / 1000));
    }
    return null;
}

// Helper to get or retrieve CSRF token asynchronously — memoized to avoid parallel fetches
export async function ensureCsrfToken() {
    if (cachedCsrfToken) return cachedCsrfToken;
    if (csrfPromise) return csrfPromise;
    csrfPromise = (async () => {
        try {
            const response = await originalFetch('/api/csrf-token');
            if (response.status === 401) {
                cachedCsrfToken = null;
                window.location.href = '/login.html';
                return '';
            }
            if (response.ok) {
                const data = await response.json();
                if (data && typeof data.csrf_token === 'string' && data.csrf_token.length > 0) {
                    cachedCsrfToken = data.csrf_token;
                } else {
                    cachedCsrfToken = null;
                }
            }
        } catch (e) {
            console.error("Failed to fetch CSRF token", e);
        } finally {
            csrfPromise = null;
        }
        return cachedCsrfToken || '';
    })();
    return csrfPromise;
}

async function performFetch(url, options = {}, isCsrfRetry = false) {
    const method = (options.method || 'GET').toUpperCase();
    const pathname = getPathname(url);
    const sameOrigin = isSameOrigin(url);
    const mutating = ['POST', 'PUT', 'DELETE', 'PATCH'].includes(method);
    const suppressErrorToast = options.suppressErrorToast === true;
    const timeoutMs =
        Number.isFinite(options.timeoutMs) && options.timeoutMs > 0
            ? options.timeoutMs
            : FETCH_TIMEOUT_MS;

    const requestOptions = { ...options };
    if (requestOptions.headers) {
        if (typeof Headers !== 'undefined' && requestOptions.headers instanceof Headers) {
            requestOptions.headers = new Headers(requestOptions.headers);
        } else {
            requestOptions.headers = { ...requestOptions.headers };
        }
    }
    delete requestOptions.timeoutMs;
    delete requestOptions.suppressErrorToast;
    delete requestOptions._csrfRetried;

    const skipCsrf =
        pathname === '/api/csrf-token' ||
        pathname === '/api/login' ||
        url === '/api/csrf-token' ||
        url === '/api/login';

    if (mutating && !skipCsrf && sameOrigin) {
        const csrf = await ensureCsrfToken();
        if (!csrf) {
            if (!suppressErrorToast) {
                showError("Security token unavailable. Please refresh the page.");
            }
            const err = new Error("CSRF token unavailable");
            err.userNotified = !suppressErrorToast;
            throw err;
        }
        setRequestHeader(requestOptions, 'X-CSRFToken', csrf);
    }

    // Inject AbortController with timeout (skip for SSE/stream endpoints)
    let timeoutId = null;
    const sendOptions = { ...requestOptions };
    if (!sendOptions.signal && !String(url).includes('/logs/stream')) {
        const controller = new AbortController();
        sendOptions.signal = controller.signal;
        timeoutId = setTimeout(() => controller.abort(), timeoutMs);
    }

    let response;
    try {
        response = await originalFetch(url, sendOptions);
    } catch (netError) {
        if (netError && netError.name === 'AbortError') {
            if (!suppressErrorToast) {
                showError("Request timed out. The server may be unreachable.");
            }
        } else if (!suppressErrorToast) {
            showError("Unable to contact the server. Please check your network connection.", netError);
        }
        if (netError && typeof netError === 'object') {
            netError.userNotified = !suppressErrorToast;
        }
        throw netError;
    } finally {
        if (timeoutId) clearTimeout(timeoutId);
    }

    if (response.status === 403 && mutating && !isCsrfRetry && sameOrigin) {
        cachedCsrfToken = null;
        const refreshed = await ensureCsrfToken();
        if (!refreshed) {
            if (!suppressErrorToast) {
                showError("Access denied or CSRF token invalid/expired (403). Please refresh the page.");
            }
            return response;
        }
        const retryOptions = { ...options, _csrfRetried: true };
        if (retryOptions.headers) {
            if (typeof Headers !== 'undefined' && retryOptions.headers instanceof Headers) {
                retryOptions.headers = new Headers(retryOptions.headers);
            } else {
                retryOptions.headers = { ...retryOptions.headers };
            }
        }
        setRequestHeader(retryOptions, 'X-CSRFToken', refreshed);
        return performFetch(url, retryOptions, true);
    }

    if (response.status === 401) {
        window.location.href = '/login.html';
    } else if (!suppressErrorToast && response.status === 403) {
        showError("Access denied or CSRF token invalid/expired (403). Please refresh the page.");
    } else if (!suppressErrorToast && response.status === 422) {
        try {
            const errData = await response.clone().json();
            let errMsg = "Data validation error (422).";
            if (errData && errData.detail) {
                if (typeof errData.detail === 'string') {
                    errMsg += ` Detail: ${errData.detail}`;
                } else if (Array.isArray(errData.detail)) {
                    const details = errData.detail.map(d => `${d.loc.join('.')}: ${d.msg}`).join(', ');
                    errMsg += ` Details: ${details}`;
                }
            }
            showError(errMsg);
        } catch (e) {
            showError("Data validation error (422).");
        }
    } else if (!suppressErrorToast && response.status === 500) {
        showError("An internal server error occurred (500).");
    } else if (!suppressErrorToast && response.status === 503) {
        showError("The service is temporarily unavailable (503).");
    } else if (!suppressErrorToast && response.status === 429) {
        showError("Too many requests. Please wait a moment before retrying (429).");
    }

    return response;
}

// Global fetch interceptor to handle session expiration (401), network errors, 500/503 and CSRF tokens
window.fetch = async function(url, options = {}) {
    return performFetch(url, options, Boolean(options && options._csrfRetried));
};

export function isErrorStatusAlreadyNotified(status) {
    return NOTIFIED_STATUSES.has(status);
}

async function fetchJsonOk(url, options = {}) {
    const res = await fetch(url, options);
    if (!res.ok) {
        const err = new Error(`HTTP ${res.status} for ${url}`);
        err.status = res.status;
        err.userNotified = NOTIFIED_STATUSES.has(res.status) && !(options && options.suppressErrorToast === true);
        err.retryAfterSeconds = parseRetryAfterHeader(
            res.headers && typeof res.headers.get === 'function' ? res.headers.get('Retry-After') : null
        );
        throw err;
    }
    return await res.json();
}

// API Fetching Functions
export async function getPortfolio() {
    return await fetchJsonOk('/api/portfolio');
}

export async function getPortfolioPerformance(since = null) {
    let url = '/api/portfolio/performance';
    if (since) {
        url += `?since=${encodeURIComponent(since)}`;
    }
    return await fetchJsonOk(url);
}

export async function getPositions() {
    return await fetchJsonOk('/api/positions');
}

export async function getConfigs() {
    return await fetchJsonOk('/api/configs');
}

export async function updateConfig(id, payload) {
    return await fetch(`/api/configs/${encodeURIComponent(id)}`, {
        method: 'PUT',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(payload)
    });
}

export async function toggleConfig(id, is_active) {
    return await fetch(`/api/configs/${encodeURIComponent(id)}/toggle`, {
        method: 'PUT',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ is_active })
    });
}

export async function getTransactions(limit = 50, offset = 0, cursorTimestamp = null, cursorId = null, asset = null) {
    let url = `/api/transactions?limit=${encodeURIComponent(limit)}&offset=${encodeURIComponent(offset)}`;
    if (cursorTimestamp) {
        url += `&cursor_timestamp=${encodeURIComponent(cursorTimestamp)}`;
    }
    // Defense-in-depth: only pass cursor_id if it parses to a valid integer
    if (cursorId !== null && cursorId !== undefined && cursorId !== '') {
        const parsedId = Number(cursorId);
        if (Number.isInteger(parsedId)) {
            url += `&cursor_id=${encodeURIComponent(parsedId)}`;
        } else {
            console.warn(`[API] Ignored invalid cursorId '${cursorId}' (integer required)`);
        }
    }
    if (asset) {
        url += `&asset=${encodeURIComponent(asset.toLowerCase())}`;
    }
    return await fetchJsonOk(url);
}

export async function getEvaluations(limit = 100, offset = 0, cursorTimestamp = null, cursorId = null) {
    let url = `/api/evaluations?limit=${encodeURIComponent(limit)}&offset=${encodeURIComponent(offset)}`;
    if (cursorTimestamp) {
        url += `&cursor_timestamp=${encodeURIComponent(cursorTimestamp)}`;
    }
    if (cursorId !== null && cursorId !== undefined && cursorId !== '') {
        const parsedId = Number(cursorId);
        if (Number.isInteger(parsedId)) {
            url += `&cursor_id=${encodeURIComponent(parsedId)}`;
        } else {
            console.warn(`[API] Ignored invalid cursorId '${cursorId}' (integer required)`);
        }
    }
    return await fetchJsonOk(url);
}

export async function getHeartbeat(options = {}) {
    return await fetchJsonOk('/api/status/heartbeat', options);
}

export async function getKillSwitchStatus(options = {}) {
    return await fetchJsonOk('/api/status/kill-switch', options);
}

export async function executePanic() {
    return await fetch('/api/control/panic', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: '{}',
        timeoutMs: PANIC_TIMEOUT_MS,
        suppressErrorToast: true
    });
}

export async function resumeTrading() {
    return await fetch('/api/control/resume', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: '{}',
        suppressErrorToast: true
    });
}

export async function getPerformanceMetrics(ticker) {
    const data = await fetchJsonOk(`/api/performance/metrics?ticker=${encodeURIComponent(ticker)}`);
    if (
        !data ||
        typeof data !== 'object' ||
        !Array.isArray(data.strategy_curve) ||
        !Array.isArray(data.buy_hold_curve)
    ) {
        throw new Error('Invalid performance metrics payload');
    }
    for (const field of ['win_rate', 'max_drawdown', 'current_drawdown', 'net_profit', 'total_trades']) {
        if (typeof data[field] !== 'number' || !Number.isFinite(data[field])) {
            throw new Error(`Invalid performance metrics field: ${field}`);
        }
    }
    return data;
}

export async function getCandles(ticker, limit = 5000) {
    const safeLimit = Number.isInteger(limit) && limit > 0 ? limit : 5000;
    const data = await fetchJsonOk(
        `/api/candles?ticker=${encodeURIComponent(ticker)}&limit=${encodeURIComponent(safeLimit)}`
    );
    if (!Array.isArray(data)) {
        throw new Error('Invalid candles payload');
    }
    return data;
}
