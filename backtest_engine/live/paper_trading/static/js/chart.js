import { getCandles, getPerformanceMetrics, getTransactions } from './api.js';
import { formatCurrency, formatPercent, showError } from './ui.js';

let currentChart = null;
let candleSeries = null;
let equitySeries = null;
let bhSeries = null;
let currentAsset = null;
let chartHasRenderedData = false;

// Local caching for chart transactions indexed by canonical asset
const cachedTransactionsByAsset = new Map();
let chartRequestId = 0;

const CHART_BACKGROUND_COLOR = '#070a13';
const CHART_BORDER_COLOR = 'rgba(255, 255, 255, 0.08)';

export function invalidateChartCache() {
    cachedTransactionsByAsset.clear();
}

function destroyChart() {
    if (currentChart) {
        try {
            currentChart.remove();
        } catch (e) {
            console.error("Error destroying chart", e);
        }
    }
    currentChart = null;
    candleSeries = null;
    equitySeries = null;
    bhSeries = null;
    currentAsset = null;
    chartHasRenderedData = false;
}

function showChartPlaceholder({ title = null, description, error = false }) {
    const placeholder = document.getElementById('chart-placeholder');
    const chartContainer = document.getElementById('price-chart');
    const analyticsGrid = document.getElementById('analytics-grid');

    if (chartContainer) chartContainer.style.display = 'none';
    if (error && analyticsGrid) analyticsGrid.style.display = 'none';
    if (!placeholder) return;

    placeholder.replaceChildren();
    placeholder.style.display = 'flex';

    const svgEl = document.createElement('span');
    svgEl.innerHTML = error
        ? `
            <svg viewBox="0 0 24 24" width="48" height="48" stroke="var(--danger)" stroke-width="1.5" fill="none"><path d="M3 3v18h18"></path><path d="M18.7 8l-5.1 5.2-2.8-2.7L7 14.3"></path></svg>
        `
        : `
            <svg viewBox="0 0 24 24" width="48" height="48" stroke="var(--text-muted)" stroke-width="1.5" fill="none"><path d="M3 3v18h18"></path><path d="M18.7 8l-5.1 5.2-2.8-2.7L7 14.3"></path></svg>
        `;
    placeholder.appendChild(svgEl);

    if (title) {
        const pTitle = document.createElement('p');
        pTitle.style.cssText = error
            ? 'color: var(--danger); font-weight: bold; margin-top: 10px;'
            : 'font-weight: bold; margin-top: 10px;';
        pTitle.textContent = title;
        placeholder.appendChild(pTitle);
    }

    const pDesc = document.createElement('p');
    pDesc.style.cssText = 'font-size: 13px; max-width: 400px; text-align: center;';
    pDesc.textContent = description;
    placeholder.appendChild(pDesc);
}

function isValidCandle(candle) {
    return Boolean(
        candle &&
        typeof candle === 'object' &&
        Number.isFinite(candle.time) &&
        Number.isFinite(candle.open) &&
        Number.isFinite(candle.high) &&
        Number.isFinite(candle.low) &&
        Number.isFinite(candle.close)
    );
}

function isValidCurvePoint(point) {
    return Boolean(
        point &&
        typeof point === 'object' &&
        Number.isFinite(point.time) &&
        Number.isFinite(point.value)
    );
}

function validateChartPayload(candlesData, perfData) {
    if (!Array.isArray(candlesData) || !candlesData.every(isValidCandle)) {
        throw new Error('Invalid candle data payload');
    }
    if (!Array.isArray(perfData.strategy_curve) || !perfData.strategy_curve.every(isValidCurvePoint)) {
        throw new Error('Invalid strategy curve payload');
    }
    if (!Array.isArray(perfData.buy_hold_curve) || !perfData.buy_hold_curve.every(isValidCurvePoint)) {
        throw new Error('Invalid buy & hold curve payload');
    }
}

function createChart(chartContainer, ticker) {
    currentChart = LightweightCharts.createChart(chartContainer, {
        autoSize: true,
        layout: {
            background: {
                type: (LightweightCharts.ColorType && LightweightCharts.ColorType.Solid) || 'solid',
                color: CHART_BACKGROUND_COLOR,
            },
            textColor: '#64748b',
            fontSize: 11,
            fontFamily: 'Inter, sans-serif',
        },
        grid: {
            vertLines: { color: 'rgba(255, 255, 255, 0.02)' },
            horzLines: { color: 'rgba(255, 255, 255, 0.02)' },
        },
        crosshair: {
            mode: LightweightCharts.CrosshairMode.Normal,
        },
        leftPriceScale: {
            visible: true,
            autoScale: true,
            borderColor: CHART_BORDER_COLOR,
        },
        rightPriceScale: {
            borderColor: CHART_BORDER_COLOR,
            autoScale: true,
        },
        timeScale: {
            borderColor: CHART_BORDER_COLOR,
            timeVisible: true,
            secondsVisible: false,
        },
    });

    // Candle series on the right price scale
    candleSeries = currentChart.addCandlestickSeries({
        upColor: '#10b981',
        downColor: '#ef4444',
        borderUpColor: '#10b981',
        borderDownColor: '#ef4444',
        wickUpColor: '#10b981',
        wickDownColor: '#ef4444',
    });

    // Account equity curves on the visible left price scale
    equitySeries = currentChart.addLineSeries({
        color: '#3b82f6',
        lineWidth: 2,
        priceScaleId: 'left',
        title: 'Strategy NAV',
    });

    bhSeries = currentChart.addLineSeries({
        color: '#8b5cf6',
        lineWidth: 1.5,
        priceScaleId: 'left',
        title: 'Buy & Hold NAV',
    });

    currentAsset = ticker;
    chartHasRenderedData = false;
}

export async function loadChart(ticker, forceRefresh = false) {
    if (typeof LightweightCharts === 'undefined') {
        destroyChart();
        showChartPlaceholder({
            title: 'Lightweight Charts Unavailable',
            description: 'Chart library failed to load. The local vendor bundle may be missing or corrupted.',
            error: true,
        });
        const selector = document.getElementById('asset-selector');
        if (selector) selector.disabled = true;
        showError("Chart library failed to load (vendor bundle missing).");
        return;
    }

    const requestId = ++chartRequestId;
    const chartContainer = document.getElementById('price-chart');
    if (chartContainer) chartContainer.classList.remove('outdated');

    if (!ticker) {
        destroyChart();
        showChartPlaceholder({
            description: 'Select an asset from the list above to view price chart, trades history, and equity curve comparison.',
        });
        return;
    }

    // Recreate chart when asset changes or a refresh is forced.
    if (currentChart && (currentAsset !== ticker || forceRefresh)) {
        destroyChart();
    }

    let loadStage = 'candles';
    try {
        const candlesData = await getCandles(ticker);
        if (requestId !== chartRequestId) return;

        if (candlesData.length === 0) {
            console.warn("No candle data fetched for active asset", ticker);
            destroyChart();
            showChartPlaceholder({
                title: 'Stale Market Data',
                description: 'No price candles available for ' + ticker + '. The feed may be inactive or offline.',
                error: true,
            });
            return;
        }

        // Fetch Transactions for marker overlays (isolated & cached per asset)
        loadStage = 'transactions';
        const normalizedTicker = ticker.toLowerCase();
        let txData;
        if (cachedTransactionsByAsset.has(normalizedTicker) && !forceRefresh) {
            txData = cachedTransactionsByAsset.get(normalizedTicker);
        } else {
            try {
                // Correct signature: limit=5000, offset=0, cursorTimestamp=null, cursorId=null, asset=normalizedTicker
                const rawTx = await getTransactions(5000, 0, null, null, normalizedTicker);
                if (requestId !== chartRequestId) return;

                if (Array.isArray(rawTx)) {
                    txData = rawTx;
                    cachedTransactionsByAsset.set(normalizedTicker, txData);
                } else {
                    console.warn(`[Chart] Expected array from getTransactions for ${normalizedTicker}, received:`, rawTx);
                    txData = [];
                }
            } catch (txErr) {
                if (requestId !== chartRequestId) return;
                console.warn(`[Chart] Failed to fetch transactions for ${normalizedTicker} (markers skipped):`, txErr);
                txData = [];
            }
        }

        // Fetch performance metrics from backend API
        loadStage = 'metrics';
        const perfData = await getPerformanceMetrics(ticker);
        if (requestId !== chartRequestId) return;

        validateChartPayload(candlesData, perfData);

        const placeholder = document.getElementById('chart-placeholder');
        if (placeholder) placeholder.style.display = 'none';
        if (chartContainer) chartContainer.style.display = 'block';
        const analyticsGrid = document.getElementById('analytics-grid');
        if (analyticsGrid) analyticsGrid.style.display = 'grid';

        if (!currentChart) {
            createChart(chartContainer, ticker);
        }

        let candleStart = candlesData[0].time;
        let candleEnd = candlesData[0].time;
        for (const candle of candlesData) {
            if (candle.time < candleStart) candleStart = candle.time;
            if (candle.time > candleEnd) candleEnd = candle.time;
        }
        const alignCurve = (curve) => curve.filter(
            (point) => point.time >= candleStart && point.time <= candleEnd
        );

        candleSeries.setData(candlesData);
        equitySeries.setData(alignCurve(perfData.strategy_curve));
        bhSeries.setData(alignCurve(perfData.buy_hold_curve));
        chartHasRenderedData = true;

        // Render KPI metrics cards
        document.getElementById('analytic-winrate').textContent = formatPercent(perfData.win_rate);

        const pf = perfData.profit_factor;
        document.getElementById('analytic-profitfactor').textContent =
            (pf === null || pf === undefined || pf === 'Infinity' || pf === Infinity) ? '∞' : Number(pf).toFixed(2);

        document.getElementById('analytic-maxdd').textContent = perfData.max_drawdown.toFixed(2) + '%';
        document.getElementById('analytic-currentdd').textContent = perfData.current_drawdown.toFixed(2) + '%';

        const totalProfitEl = document.getElementById('analytic-totalprofit');
        totalProfitEl.textContent = formatCurrency(perfData.net_profit);
        totalProfitEl.className = 'kpi-value ' + (perfData.net_profit >= 0 ? 'positive' : 'negative');

        const totalTrades = perfData.total_trades;
        document.getElementById('analytic-tradescount').textContent = totalTrades;

        // Render markers defensively
        loadStage = 'rendering';
        const safeTxs = Array.isArray(txData) ? txData : [];
        const sortedTxs = [...safeTxs].sort((a, b) => new Date(a.timestamp) - new Date(b.timestamp));

        // Add BUY / SELL Markers to chart
        const markers = [];
        sortedTxs.forEach(tx => {
            if (!tx || !tx.timestamp || !tx.action) return;
            const txTimeSecs = Math.floor(new Date(tx.timestamp).getTime() / 1000);
            if (!Number.isFinite(txTimeSecs)) return;
            const candleMinSecs = Math.floor(txTimeSecs / 60) * 60; // align to minute candle
            if (candleMinSecs < candleStart || candleMinSecs > candleEnd) return;

            if (tx.action === 'BUY') {
                markers.push({
                    time: candleMinSecs,
                    position: 'belowBar',
                    color: '#10b981',
                    shape: 'arrowUp',
                    text: 'BUY'
                });
            } else if (tx.action === 'SELL') {
                markers.push({
                    time: candleMinSecs,
                    position: 'aboveBar',
                    color: '#ef4444',
                    shape: 'arrowDown',
                    text: 'SELL'
                });
            }
        });

        markers.sort((a, b) => a.time - b.time);

        // Lightweight Charts v4 supports multiple sorted markers at the same timestamp.
        candleSeries.setMarkers(markers);
    } catch (e) {
        if (requestId !== chartRequestId) return;
        console.error(`[Chart] Error in stage '${loadStage}' for ${ticker}:`, e);
        if (!chartHasRenderedData || !currentChart) {
            destroyChart();
            showChartPlaceholder({
                title: 'Error Loading Data',
                description: 'Failed to load data for ' + ticker + '. Please check console or network connection.',
                error: true,
            });
        } else if (chartContainer) {
            chartContainer.classList.add('outdated');
        }

        if (!(e && e.userNotified)) {
            if (loadStage === 'candles') {
                showError("Failed to load candle data for " + ticker);
            } else if (loadStage === 'metrics') {
                showError("Failed to load financial metrics for " + ticker);
            } else {
                showError("Failed to load chart data for " + ticker);
            }
        }
        return;
    }
}
