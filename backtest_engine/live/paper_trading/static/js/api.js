// API Client Module with Fetch Interceptor and CSRF Management
import { showError } from './ui.js';

let cachedCsrfToken = null;
let csrfPromise = null;

// Global fetch reference for interceptor
const originalFetch = window.fetch;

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

// Helper to get or retrieve CSRF token asynchronously — memoized to avoid parallel fetches
export async function ensureCsrfToken() {
    if (cachedCsrfToken) return cachedCsrfToken;
    if (csrfPromise) return csrfPromise;
    csrfPromise = (async () => {
        try {
            const response = await originalFetch('/api/csrf-token');
            if (response.ok) {
                const data = await response.json();
                cachedCsrfToken = data.csrf_token;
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

const FETCH_TIMEOUT_MS = 15000;

// Global fetch interceptor to handle session expiration (401), network errors, 500/503 and CSRF tokens
window.fetch = async function(url, options = {}) {
    const method = (options.method || 'GET').toUpperCase();
    if (['POST', 'PUT', 'DELETE', 'PATCH'].includes(method) && url !== '/api/csrf-token' && isSameOrigin(url)) {
        const csrf = await ensureCsrfToken();
        options.headers = options.headers || {};
        if (options.headers instanceof Headers) {
            options.headers.set('X-CSRFToken', csrf);
        } else {
            options.headers['X-CSRFToken'] = csrf;
        }
    }
    
    // Inject AbortController with timeout (skip for SSE/stream endpoints)
    let timeoutId;
    if (!options.signal && !String(url).includes('/logs/stream')) {
        const controller = new AbortController();
        options.signal = controller.signal;
        timeoutId = setTimeout(() => controller.abort(), FETCH_TIMEOUT_MS);
    }

    let response;
    try {
        response = await originalFetch(url, options);
    } catch (netError) {
        if (timeoutId) clearTimeout(timeoutId);
        if (netError.name === 'AbortError') {
            showError("Request timed out. The server may be unreachable.");
            throw netError;
        }
        showError("Unable to contact the server. Please check your network connection.", netError);
        throw netError;
    }
    if (timeoutId) clearTimeout(timeoutId);
    
    if (response.status === 401) {
        window.location.href = '/login.html';
    } else if (response.status === 403) {
        if (method !== 'GET' && !options._csrfRetried) {
            cachedCsrfToken = null;
            await ensureCsrfToken();
            options._csrfRetried = true;
            if (options.headers instanceof Headers) {
                options.headers.set('X-CSRFToken', cachedCsrfToken);
            } else if (options.headers) {
                options.headers['X-CSRFToken'] = cachedCsrfToken;
            }
            delete options.signal;
            return window.fetch(url, options);
        }
        showError("Access denied or CSRF token invalid/expired (403). Please refresh the page.");
    } else if (response.status === 422) {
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
    } else if (response.status === 500) {
        showError("An internal server error occurred (500).");
    } else if (response.status === 503) {
        showError("The service is temporarily unavailable (503).");
    } else if (response.status === 429) {
        showError("Too many requests. Please wait a moment before retrying (429).");
    }
    
    return response;
};

async function fetchJsonOk(url) {
    const res = await fetch(url);
    if (!res.ok) {
        throw new Error(`HTTP ${res.status} for ${url}`);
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
    if (cursorId !== null && cursorId !== undefined) {
        url += `&cursor_id=${encodeURIComponent(cursorId)}`;
    }
    return await fetchJsonOk(url);
}

export async function getHeartbeat() {
    return await fetchJsonOk('/api/status/heartbeat');
}

export async function getKillSwitchStatus() {
    return await fetchJsonOk('/api/status/kill-switch');
}

export async function executePanic() {
    return await fetch('/api/control/panic', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' }
    });
}

export async function resumeTrading() {
    return await fetch('/api/control/resume', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' }
    });
}

export async function getPerformanceMetrics(ticker) {
    const res = await fetch(`/api/performance/metrics?ticker=${encodeURIComponent(ticker)}`);
    return await res.json();
}

export async function getCandles(ticker) {
    const res = await fetch(`/api/candles?ticker=${encodeURIComponent(ticker)}`);
    return await res.json();
}
