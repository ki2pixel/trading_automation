import { 
    getPortfolio,
    getPortfolioPerformance,
    getPositions, 
    getHeartbeat, 
    getKillSwitchStatus,
    executePanic,
    resumeTrading
} from '../api.js';

import { 
    formatCurrency, 
    formatPercent, 
    formatSignedPercentValue,
    normalizeFinancialValue,
    showToast, 
    showError, 
    setButtonLoading 
} from '../ui.js';

import { 
    loadChart, 
    invalidateChartCache 
} from '../chart.js';

let lastTransactionTime = null;
let lastEvaluationTime = null;
let lastPriceTime = null;

const PERFORMANCE_MIN_DATE = '2026-07-26';
const PERFORMANCE_STORAGE_KEY = 'paperTraderPerformanceSince';
const PERFORMANCE_TIME_ZONE = 'Europe/Paris';
const PARIS_DATE_FORMATTER = new Intl.DateTimeFormat('en-US', {
    timeZone: PERFORMANCE_TIME_ZONE,
    year: 'numeric',
    month: '2-digit',
    day: '2-digit'
});

const todayIsoDate = () => {
    const parts = PARIS_DATE_FORMATTER.formatToParts(new Date());
    const year = parts.find((part) => part.type === 'year')?.value;
    const month = parts.find((part) => part.type === 'month')?.value;
    const day = parts.find((part) => part.type === 'day')?.value;
    return `${year}-${month}-${day}`;
};

const isValidPerformanceDate = (value) => {
    if (!/^\d{4}-\d{2}-\d{2}$/.test(value)) return false;
    const [year, month, day] = value.split('-').map(Number);
    const parsed = new Date(Date.UTC(year, month - 1, day));
    if (
        parsed.getUTCFullYear() !== year ||
        parsed.getUTCMonth() !== month - 1 ||
        parsed.getUTCDate() !== day
    ) {
        return false;
    }
    return value >= PERFORMANCE_MIN_DATE && value <= todayIsoDate();
};

let performanceSince = null;
try {
    const storedSince = window.localStorage.getItem(PERFORMANCE_STORAGE_KEY);
    if (storedSince && isValidPerformanceDate(storedSince)) {
        performanceSince = storedSince;
    }
} catch (e) {
    console.error('Error reading stored performance date', e);
}

const restoreModalFocus = (modal) => {
    if (modal && typeof modal.restoreFocus === 'function') {
        modal.restoreFocus();
        return;
    }
    if (modal && modal.triggerElement && typeof modal.triggerElement.focus === 'function') {
        modal.triggerElement.focus();
    }
};

// Modal Accessibility Helper
export const setupModalAccessibility = (modal, closeSelectors, firstFocusSelector) => {
    if (!modal) return;
    
    modal.setAttribute('role', 'dialog');
    modal.setAttribute('aria-modal', 'true');

    const isModalOpen = () => Boolean(modal.style.display && modal.style.display !== 'none');

    const closeModal = () => {
        modal.style.display = 'none';
        restoreModalFocus(modal);
    };
    
    const closeBtns = modal.querySelectorAll(closeSelectors);
    closeBtns.forEach(btn => {
        btn.setAttribute('aria-label', 'Close modal');
        btn.addEventListener('click', closeModal);
    });

    modal.addEventListener('click', (e) => {
        if (e.target === modal) {
            closeModal();
        }
    });

    document.addEventListener('keydown', (e) => {
        if (e.key === 'Escape' && isModalOpen()) {
            e.preventDefault();
            closeModal();
        }
    });

    modal.addEventListener('keydown', (e) => {
        if (e.key === 'Tab') {
            const focusableElements = modal.querySelectorAll(
                'button, [href], input, select, textarea, [tabindex]:not([tabindex="-1"])'
            );
            const activeElements = Array.from(focusableElements).filter(el => el.tabIndex !== -1 && !el.disabled);
            if (activeElements.length === 0) return;
            
            const firstElement = activeElements[0];
            const lastElement = activeElements[activeElements.length - 1];
            
            if (e.shiftKey) { // Shift + Tab
                if (document.activeElement === firstElement) {
                    lastElement.focus();
                    e.preventDefault();
                }
            } else { // Tab
                if (document.activeElement === lastElement) {
                    firstElement.focus();
                    e.preventDefault();
                }
            }
        }
    });
};

const setSignedCurrency = (elementId, value) => {
    const el = document.getElementById(elementId);
    if (!el) return;
    const normalized = normalizeFinancialValue(value);
    el.textContent = formatCurrency(normalized);
    el.classList.remove('positive', 'negative');
    if (normalized !== null && normalized > 0) el.classList.add('positive');
    else if (normalized !== null && normalized < 0) el.classList.add('negative');
};

const setSignedPercent = (elementId, value) => {
    const el = document.getElementById(elementId);
    if (!el) return;
    const { text, normalized } = formatSignedPercentValue(value);
    el.textContent = text;
    el.classList.remove('positive', 'negative');
    if (normalized !== null && normalized > 0) el.classList.add('positive');
    else if (normalized !== null && normalized < 0) el.classList.add('negative');
};

const renderPortfolioPerformance = (performance) => {
    if (!performance) return;
    const realized = Number(performance.realized_pnl) || 0;
    const open = Number(performance.open_pnl) || 0;
    const total = Number(performance.total_pnl) || 0;
    const pct = Number(performance.performance_pct) || 0;

    setSignedCurrency('kpi-t212-realized-pnl', realized);
    setSignedCurrency('kpi-t212-total-pnl', total);
    setSignedCurrency('kpi-t212-pnl', performance.open_pnl);
    setSignedPercent('kpi-t212-performance', pct);

    const totalDetail = document.getElementById('kpi-t212-total-pnl-detail');
    if (totalDetail) {
        totalDetail.textContent = `Realized ${formatCurrency(realized)} / Open ${formatCurrency(open)}`;
    }
    const perfDetail = document.getElementById('kpi-t212-performance-detail');
    if (perfDetail) {
        const since = typeof performance.reference_since === 'string'
            ? performance.reference_since.slice(0, 10)
            : '';
        const base = formatCurrency(Number(performance.reference_capital) || 0);
        perfDetail.textContent = `Since ${since} — base ${base}`;
    }
};

let portfolioRequestId = 0;

export const initPerformanceDatePicker = () => {
    const input = document.getElementById('performance-since');
    if (!input) return;

    const refreshMaxDate = () => {
        const today = todayIsoDate();
        if (input.max !== today) input.max = today;
        return today;
    };

    input.min = PERFORMANCE_MIN_DATE;
    refreshMaxDate();
    input.value = performanceSince || PERFORMANCE_MIN_DATE;

    let midnightTimerId = null;
    const scheduleMidnightRefresh = () => {
        if (midnightTimerId !== null) clearTimeout(midnightTimerId);
        const now = new Date();
        const parts = new Intl.DateTimeFormat('en-US', {
            timeZone: PERFORMANCE_TIME_ZONE,
            hour: '2-digit',
            minute: '2-digit',
            second: '2-digit',
            hourCycle: 'h23'
        }).formatToParts(now);
        const hour = Number(parts.find((part) => part.type === 'hour')?.value || 0);
        const minute = Number(parts.find((part) => part.type === 'minute')?.value || 0);
        const second = Number(parts.find((part) => part.type === 'second')?.value || 0);
        const elapsedMs = ((hour * 60 + minute) * 60 + second) * 1000;
        const delayMs = Math.min(Math.max(1000, 86400000 - elapsedMs + 1000), 2147483647);
        midnightTimerId = setTimeout(() => {
            refreshMaxDate();
            scheduleMidnightRefresh();
        }, delayMs);
    };

    input.addEventListener('focus', refreshMaxDate);
    document.addEventListener('visibilitychange', () => {
        if (!document.hidden) refreshMaxDate();
    });
    scheduleMidnightRefresh();

    input.addEventListener('change', async () => {
        const value = input.value;
        refreshMaxDate();
        if (!value) {
            performanceSince = null;
            try {
                window.localStorage.removeItem(PERFORMANCE_STORAGE_KEY);
            } catch (e) {
                console.error('Error clearing stored performance date', e);
            }
            input.value = PERFORMANCE_MIN_DATE;
            await fetchPortfolio();
            return;
        }

        if (!isValidPerformanceDate(value)) {
            showError(
                'Invalid performance date.',
                `Choose a date between ${PERFORMANCE_MIN_DATE} and ${todayIsoDate()}.`
            );
            input.value = performanceSince || PERFORMANCE_MIN_DATE;
            return;
        }

        performanceSince = value;
        try {
            window.localStorage.setItem(PERFORMANCE_STORAGE_KEY, value);
        } catch (e) {
            console.error('Error storing performance date', e);
        }
        await fetchPortfolio();
    });
};

export const fetchPortfolio = async () => {
    const requestId = ++portfolioRequestId;
    try {
        const [data, performance] = await Promise.all([
            getPortfolio(),
            getPortfolioPerformance(performanceSince).catch((perfErr) => {
                console.error('Error fetching portfolio performance', perfErr);
                return null;
            })
        ]);
        if (requestId !== portfolioRequestId) return;
        
        // Stocks (Trading 212)
        const t212 = data.trading212 || { total_nav: 0, cash_balance: 0, allocated_balance: 0 };
        const navEl = document.getElementById('kpi-t212-nav');
        const cashEl = document.getElementById('kpi-t212-cash');
        const allocatedEl = document.getElementById('kpi-t212-allocated');
        if (navEl) navEl.textContent = formatCurrency(t212.total_nav);
        if (cashEl) cashEl.textContent = formatCurrency(t212.cash_balance);
        if (allocatedEl) allocatedEl.textContent = formatCurrency(t212.allocated_balance);

        renderPortfolioPerformance(performance);
    } catch (e) {
        if (requestId === portfolioRequestId) {
            console.error('Error rendering portfolio', e);
        }
    }
};

export const fetchPositions = async () => {
    try {
        const data = await getPositions();
        const tbody = document.getElementById('positions-body');
        if (!tbody) return;
        tbody.innerHTML = '';

        if (data.length === 0) {
            const tr = document.createElement('tr');
            const td = document.createElement('td');
            td.colSpan = 6;
            td.style.textAlign = 'center';
            td.style.color = 'var(--text-muted)';
            td.textContent = 'No open positions';
            tr.appendChild(td);
            tbody.appendChild(tr);
        } else {
            data.forEach(pos => {
                const pnlStr = formatCurrency(pos.pnl);
                const normalizedPnl = normalizeFinancialValue(pos.pnl);
                const pnlClass = normalizedPnl === null || normalizedPnl >= 0 ? 'positive' : 'negative';
                
                const tr = document.createElement('tr');
                
                const tdAsset = document.createElement('td');
                const strongAsset = document.createElement('strong');
                strongAsset.textContent = pos.asset;
                tdAsset.appendChild(strongAsset);
                tr.appendChild(tdAsset);

                const tdStrat = document.createElement('td');
                tdStrat.textContent = pos.strategy_name;
                tr.appendChild(tdStrat);

                const tdQty = document.createElement('td');
                tdQty.textContent = pos.qty;
                tr.appendChild(tdQty);

                const tdEntry = document.createElement('td');
                tdEntry.textContent = formatCurrency(pos.entry_price);
                tr.appendChild(tdEntry);

                const tdCurrent = document.createElement('td');
                tdCurrent.textContent = formatCurrency(pos.current_price);
                tr.appendChild(tdCurrent);

                const tdPnl = document.createElement('td');
                tdPnl.className = pnlClass;
                tdPnl.textContent = pnlStr;
                tr.appendChild(tdPnl);

                tbody.appendChild(tr);
            });
        }
    } catch (e) { console.error('Error rendering positions', e); }
};

export const fetchHeartbeat = async () => {
    const systemStatus = document.querySelector('.system-status');
    const statusIndicator = document.querySelector('.status-indicator');
    const statusText = systemStatus ? systemStatus.querySelector('span') : null;

    try {
        const data = await getHeartbeat({ suppressErrorToast: true });
        
        if (systemStatus && statusIndicator && statusText) {
            systemStatus.classList.remove('offline');
            statusIndicator.classList.remove('offline');
            statusText.textContent = 'Engine Online';
        }
        
        ['trading212'].forEach(source => {
            const hbDot = document.getElementById(`hb-${source}`);
            if (hbDot) {
                const status = data[source] ? data[source].status : 'offline';
                const lastUpdate = data[source] ? data[source].last_update : null;
                const secondsAgo = data[source] ? data[source].seconds_ago : null;
                
                hbDot.className = `heartbeat-dot ${status}`;
                
                // Update tooltip text
                const container = document.getElementById(`hb-${source}-container`);
                if (container) {
                    if (status === 'offline') {
                        container.title = `${source.toUpperCase()} Price Feed: OFFLINE`;
                    } else {
                        const timeStr = lastUpdate ? new Date(lastUpdate).toLocaleTimeString('fr-FR') : '-';
                        container.title = `${source.toUpperCase()} Feed: ${status.toUpperCase()}\nLast Tick: ${timeStr} (${Math.round(secondsAgo)}s ago)`;
                    }
                }
            }
        });

        // Return dirty flags comparing timestamps
        const changed = {
            transactions: data.last_transaction_time !== lastTransactionTime,
            evaluations: data.last_evaluation_time !== lastEvaluationTime,
            price: data.last_price_time !== lastPriceTime
        };

        // Update cache timestamps
        lastTransactionTime = data.last_transaction_time;
        lastEvaluationTime = data.last_evaluation_time;
        lastPriceTime = data.last_price_time;

        return { ok: true, ...changed };
    } catch(e) {
        console.error("Error fetching heartbeat status", e);
        if (systemStatus && statusIndicator && statusText) {
            systemStatus.classList.add('offline');
            statusIndicator.classList.add('offline');
            statusText.textContent = 'Engine Offline';
        }
        ['trading212'].forEach(source => {
            const hbDot = document.getElementById(`hb-${source}`);
            if (hbDot) hbDot.className = 'heartbeat-dot offline';
            const container = document.getElementById(`hb-${source}-container`);
            if (container) container.title = `${source.toUpperCase()} Price Feed: OFFLINE`;
        });
        return {
            ok: false,
            transactions: false,
            evaluations: false,
            price: false,
            status: e && e.status ? e.status : null,
            retryAfterSeconds: e && e.retryAfterSeconds ? e.retryAfterSeconds : null
        };
    }
};

export const renderKillSwitchStatus = (data) => {
    const container = document.getElementById('kill-switch-status');
    const label = document.getElementById('kill-switch-status-text');
    const resumeBtn = document.getElementById('resume-btn');
    if (!container || !label || !resumeBtn) return;

    const suspended = data.status === 'suspended';
    const healthy = data.healthy === true;
    const reason = data.reason || 'No reason supplied';

    container.classList.toggle('suspended', suspended);
    container.classList.toggle('degraded', !healthy);
    resumeBtn.disabled = !suspended || !healthy;

    if (!healthy) {
        label.textContent = `Trading Suspended — ${reason}`;
        container.title = 'Kill Switch state cannot be safely synchronized.';
        return;
    }

    if (suspended) {
        label.textContent = 'Trading Suspended';
        container.title = reason;
        return;
    }

    label.textContent = 'Trading Active';
    container.title = 'Kill Switch state is active.';
};

export const fetchKillSwitchStatus = async () => {
    try {
        const data = await getKillSwitchStatus({ suppressErrorToast: true });
        renderKillSwitchStatus(data);
        return data;
    } catch (err) {
        renderKillSwitchStatus({
            status: 'suspended',
            healthy: false,
            reason: 'Status unavailable'
        });
        console.error('Error fetching Kill Switch status', err);
        return null;
    }
};

const setModalError = (elementId, message) => {
    const el = document.getElementById(elementId);
    if (!el) return;
    if (message) {
        el.textContent = message;
        el.style.display = 'block';
    } else {
        el.textContent = '';
        el.style.display = 'none';
    }
};

const formatPanicFailureMessage = (data, status) => {
    const detail =
        (data && (data.detail || data.error || data.message)) ||
        `Status code: ${status}`;
    const failedPositions = data && Array.isArray(data.failed_positions) ? data.failed_positions : [];
    if (failedPositions.length === 0) {
        return String(detail);
    }
    const rendered = failedPositions.map((position) => {
        if (typeof position === 'string') return position;
        if (!position || typeof position !== 'object') return 'Unknown position';
        const asset = position.asset || 'Unknown asset';
        const strategy = position.strategy_name ? ` (${position.strategy_name})` : '';
        const reason = position.error || position.status || 'not liquidated';
        return `${asset}${strategy}: ${reason}`;
    });
    return `${detail} — Non-liquidated positions: ${rendered.join('; ')}`;
};

const refreshCriticalState = async () => {
    await Promise.all([
        fetchKillSwitchStatus(),
        fetchPositions(),
        fetchPortfolio()
    ]);
};

export const initResumeButton = () => {
    const resumeBtn = document.getElementById('resume-btn');
    const resumeModal = document.getElementById('resume-modal');
    const cancelBtn = document.getElementById('cancel-resume-btn');
    const executeBtn = document.getElementById('execute-resume-btn');
    const confirm = document.getElementById('resume-confirm');
    if (!resumeBtn || !resumeModal || !cancelBtn || !executeBtn || !confirm) return;

    setupModalAccessibility(resumeModal, '.close-modal, #cancel-resume-btn', '#cancel-resume-btn');
    let resumeInFlight = false;

    const closeModal = () => {
        resumeModal.style.display = 'none';
        if (resumeModal.triggerElement) {
            resumeModal.triggerElement.focus();
        }
    };

    const updateConfirmation = () => {
        executeBtn.disabled = !confirm.checked;
    };

    resumeBtn.addEventListener('click', () => {
        resumeModal.triggerElement = resumeBtn;
        resumeModal.style.display = 'flex';
        setModalError('resume-error', '');
        confirm.checked = false;
        updateConfirmation();
        setTimeout(() => {
            cancelBtn.focus();
        }, 50);
    });

    confirm.addEventListener('change', updateConfirmation);

    executeBtn.addEventListener('click', async () => {
        if (resumeInFlight) return;
        resumeInFlight = true;
        setModalError('resume-error', '');
        setButtonLoading(executeBtn, true, 'RESUMING...');
        let resumed = false;

        try {
            const res = await resumeTrading();
            let data = null;
            try {
                data = await res.json();
            } catch (_) {
                data = null;
            }
            if (!res.ok) {
                const message = (data && (data.detail || data.error || data.message)) || `Status code: ${res.status}`;
                setModalError('resume-error', `Trading could not be resumed: ${message}`);
                return;
            }

            closeModal();
            showToast('Trading resumed after Kill Switch reconciliation.', 'success');
            resumed = true;
        } catch (err) {
            const message = err && err.name === 'AbortError'
                ? 'Resume request timed out. The server may still be processing.'
                : 'An error occurred while resuming trading.';
            setModalError('resume-error', message);
        } finally {
            await fetchKillSwitchStatus();
            resumeInFlight = false;
            setButtonLoading(executeBtn, false);
            updateConfirmation();
        }
    });
};

export const initPanicButton = (onPanicSuccess) => {
    const panicBtn = document.getElementById('panic-btn');
    const panicModal = document.getElementById('panic-modal');
    const cancelBtn = document.getElementById('cancel-panic-btn');
    const executeBtn = document.getElementById('execute-panic-btn');
    const confirm1 = document.getElementById('panic-confirm-1');
    const confirm2 = document.getElementById('panic-confirm-2');
    
    if (!panicBtn || !panicModal || !cancelBtn || !executeBtn || !confirm1 || !confirm2) return;
    
    setupModalAccessibility(panicModal, '.close-modal, #cancel-panic-btn', '#cancel-panic-btn');
    let panicInFlight = false;
    
    panicBtn.addEventListener('click', () => {
        panicModal.triggerElement = panicBtn;
        panicModal.style.display = 'flex';
        setModalError('panic-error', '');
        confirm1.checked = false;
        confirm2.checked = false;
        executeBtn.disabled = true;
        setTimeout(() => {
            cancelBtn.focus();
        }, 50);
    });
    
    const checkConfirmation = () => {
        executeBtn.disabled = !(confirm1.checked && confirm2.checked);
    };
    
    confirm1.addEventListener('change', checkConfirmation);
    confirm2.addEventListener('change', checkConfirmation);
    
    const closeModal = () => {
        panicModal.style.display = 'none';
        if (panicModal.triggerElement) {
            panicModal.triggerElement.focus();
        }
    };
    
    executeBtn.addEventListener('click', async () => {
        if (panicInFlight) return;
        panicInFlight = true;
        setModalError('panic-error', '');
        setButtonLoading(executeBtn, true, 'LIQUIDATING...');
        let succeeded = false;
        
        try {
            const res = await executePanic();
            let data = null;
            try {
                data = await res.json();
            } catch (_) {
                data = null;
            }

            if (res.ok && data && data.status !== 'partial_failure' && data.status !== 'failure') {
                const closedCount = Number.isFinite(Number(data.closed_positions_count))
                    ? Number(data.closed_positions_count)
                    : 0;
                showToast(`Emergency liquidation successful! ${closedCount} positions closed.`, 'success');
                closeModal();
                invalidateChartCache();
                await refreshCriticalState();
                succeeded = true;
                if (onPanicSuccess) {
                    await onPanicSuccess();
                }
            } else {
                setModalError('panic-error', formatPanicFailureMessage(data, res.status));
            }
        } catch (err) {
            if (err && err.name === 'AbortError') {
                setModalError(
                    'panic-error',
                    'Emergency liquidation request timed out. The server may still be processing; refreshing status.'
                );
            } else {
                const message = err && err.message ? err.message : 'An error occurred during emergency liquidation.';
                setModalError('panic-error', message);
            }
        } finally {
            if (!succeeded) {
                await refreshCriticalState();
            }
            panicInFlight = false;
            setButtonLoading(executeBtn, false);
            checkConfirmation();
        }
    });
};
