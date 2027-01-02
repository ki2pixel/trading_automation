import { 
    fetchPortfolio, 
    fetchPositions, 
    fetchHeartbeat, 
    fetchKillSwitchStatus,
    initPanicButton,
    initResumeButton,
    initPerformanceDatePicker
} from './js/modules/dashboard.js';

import { 
    fetchConfigs, 
    initConfigsModule,
    invalidateConfigsCache
} from './js/modules/configs.js';

import { 
    fetchTransactions, 
    fetchEvaluations, 
    initLogsSSE,
    resetTxPagination,
    goNextTxPage,
    goPrevTxPage,
    goNextEvalPage,
    goPrevEvalPage
} from './js/modules/logs.js';

import { 
    loadChart, 
    invalidateChartCache 
} from './js/chart.js';

const BASE_POLLING_INTERVAL_MS = 10000;
const MAX_POLLING_BACKOFF_MS = 120000;
const CHART_REFRESH_MIN_INTERVAL_MS = 30000;
let pollingTimerId = null;
let pollingFailures = 0;
let lastChartRefreshAt = 0;
let isLoading = false;

document.addEventListener('DOMContentLoaded', () => {
    // Navigation Logic
    const navItems = document.querySelectorAll('.nav-item');
    const sections = document.querySelectorAll('.view-section');

    let tabDebounceTimer = null;
    navItems.forEach(item => {
        item.addEventListener('click', (e) => {
            const targetId = item.getAttribute('data-target');
            if (!targetId) return; // Allow normal link behavior (e.g. Logout)
            
            e.preventDefault();
            
            navItems.forEach(nav => nav.classList.remove('active'));
            item.classList.add('active');

            sections.forEach(sec => sec.classList.remove('active'));
            const targetSection = document.getElementById(targetId);
            if (targetSection) {
                targetSection.classList.add('active');
            }

            // Debounce fetch by 200ms
            if (tabDebounceTimer) clearTimeout(tabDebounceTimer);
            tabDebounceTimer = setTimeout(() => {
                if (targetId === 'dashboard') {
                    fetchPortfolio();
                    fetchPositions();
                } else if (targetId === 'configs') {
                    fetchConfigs();
                } else if (targetId === 'transactions') {
                    fetchTransactions();
                } else if (targetId === 'evaluations') {
                    fetchEvaluations();
                }
            }, 200);
        });
    });

    // Initialize Modules
    initConfigsModule();
    initLogsSSE();
    initResumeButton();
    initPerformanceDatePicker();
    
    initPanicButton(async () => {
        // Callback on panic success; critical state was already refreshed by the handler.
        resetTxPagination();
        invalidateConfigsCache();

        // Priority 2: Historical data (serialized after critical state)
        await fetchTransactions();
        const selector = document.getElementById('asset-selector');
        if (selector && selector.value) {
            await loadChart(selector.value, true);
        }
    });

    // Bind Logout Button
    const logoutBtn = document.getElementById('btn-logout');
    if (logoutBtn) {
        logoutBtn.addEventListener('click', async () => {
            try {
                const response = await fetch('/api/logout', {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: '{}'
                });
                if (response.redirected) {
                    window.location.href = response.url;
                } else {
                    window.location.href = '/login.html';
                }
            } catch (e) {
                console.error("Logout failed", e);
                window.location.href = '/login.html';
            }
        });
    }
    
    // Dropdown Asset Selection event
    const selector = document.getElementById('asset-selector');
    if (selector) {
        selector.addEventListener('change', (e) => {
            loadChart(e.target.value, true);
        });
    }

    // Bind Pagination Button Clicks
    const txPrev = document.getElementById('btn-tx-prev');
    const txNext = document.getElementById('btn-tx-next');
    const evalPrev = document.getElementById('btn-eval-prev');
    const evalNext = document.getElementById('btn-eval-next');
    
    if (txPrev) {
        txPrev.addEventListener('click', () => {
            goPrevTxPage();
            fetchTransactions();
        });
    }
    if (txNext) {
        txNext.addEventListener('click', () => {
            goNextTxPage();
            fetchTransactions();
        });
    }
    if (evalPrev) {
        evalPrev.addEventListener('click', () => {
            goPrevEvalPage();
            fetchEvaluations();
        });
    }
    if (evalNext) {
        evalNext.addEventListener('click', () => {
            goNextEvalPage();
            fetchEvaluations();
        });
    }

    // Initialize Dashboard data
    const init = () => {
        fetchPortfolio();
        fetchPositions();
        fetchConfigs();
        fetchTransactions();
        fetchEvaluations();
        fetchHeartbeat();
        fetchKillSwitchStatus();
    };

    init();
    startPolling();
});

const isViewActive = (viewId) => {
    const section = document.getElementById(viewId);
    return Boolean(section && section.classList.contains('active'));
};

const scheduleNextPolling = (delayMs) => {
    stopPolling();
    pollingTimerId = setTimeout(() => {
        pollingTimerId = null;
        runPollingCycle();
    }, Math.max(0, delayMs));
};

const startPolling = (delayMs = BASE_POLLING_INTERVAL_MS) => {
    scheduleNextPolling(delayMs);
};

const stopPolling = () => {
    if (pollingTimerId !== null) {
        clearTimeout(pollingTimerId);
        pollingTimerId = null;
    }
};

const computePollingDelay = (failureCount, retryAfterSeconds = null) => {
    const exponent = Math.max(0, failureCount - 1);
    const backoff = Math.min(
        BASE_POLLING_INTERVAL_MS * Math.pow(2, exponent),
        MAX_POLLING_BACKOFF_MS
    );
    const retryAfterMs =
        Number.isFinite(retryAfterSeconds) && retryAfterSeconds > 0
            ? retryAfterSeconds * 1000
            : 0;
    return Math.max(backoff, retryAfterMs);
};

const runPollingCycle = async () => {
    if (document.hidden) {
        return;
    }
    if (isLoading) {
        scheduleNextPolling(BASE_POLLING_INTERVAL_MS);
        return;
    }
    isLoading = true;
    let nextDelay = BASE_POLLING_INTERVAL_MS;
    try {
        const changed = await fetchHeartbeat();
        if (!changed || changed.ok === false) {
            pollingFailures += 1;
            nextDelay = computePollingDelay(
                pollingFailures,
                changed ? changed.retryAfterSeconds : null
            );
            // Heartbeat failure: do not cascade into data/chart requests.
            // The Kill Switch status is still refreshed with a single request.
            await fetchKillSwitchStatus();
            return;
        }
        pollingFailures = 0;

        await fetchKillSwitchStatus();

        // Refresh configs only if the configs view is active
        if (isViewActive('configs')) {
            await fetchConfigs(true);
        }

        const dashboardActive = isViewActive('dashboard');
        if (dashboardActive && (changed.price || changed.transactions)) {
            await fetchPortfolio();
            await fetchPositions();
        }

        // Refresh evaluations only if the evaluations view is active
        if (changed.evaluations && isViewActive('evaluations')) {
            await fetchEvaluations();
        }

        // Refresh transactions if transactions view is active
        if (changed.transactions) {
            invalidateChartCache();
            if (isViewActive('transactions')) {
                await fetchTransactions();
            }
        }

        // If the dashboard is visible and an asset is selected, refresh chart/metrics
        // while throttling the 3 chart calls to stay under the API rate-limit quota.
        const selector = document.getElementById('asset-selector');
        if (dashboardActive && selector && selector.value) {
            if (changed.price || changed.transactions) {
                const now = Date.now();
                if (now - lastChartRefreshAt >= CHART_REFRESH_MIN_INTERVAL_MS) {
                    lastChartRefreshAt = now;
                    await loadChart(selector.value, false);
                }
            }
        }
    } catch (e) {
        console.error("Error in polling cycle", e);
        pollingFailures += 1;
        nextDelay = computePollingDelay(
            pollingFailures,
            e && e.retryAfterSeconds ? e.retryAfterSeconds : null
        );
    } finally {
        isLoading = false;
        if (!document.hidden) {
            scheduleNextPolling(nextDelay);
        }
    }
};

const triggerImmediateRefresh = async () => {
    if (isLoading) {
        startPolling(BASE_POLLING_INTERVAL_MS);
        return;
    }
    await runPollingCycle();
};

document.addEventListener('visibilitychange', () => {
    if (document.hidden) {
        stopPolling();
    } else {
        pollingFailures = 0;
        triggerImmediateRefresh();
    }
});
