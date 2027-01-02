import { 
    getConfigs, 
    updateConfig, 
    toggleConfig,
    isErrorStatusAlreadyNotified
} from '../api.js';

import { 
    formatCurrency,
    showToast, 
    showError, 
    setButtonLoading 
} from '../ui.js';

import { setupModalAccessibility } from './dashboard.js';
import { enhanceTooltips } from '../tooltip.js';

export let cachedConfigs = null;
let editOriginalParams = {};
let editConfigId = null;
const togglesInFlight = new Set();

const focusConfigTrigger = (configId) => {
    if (configId === null || configId === undefined) return false;
    const buttons = document.querySelectorAll('.btn-edit');
    for (const button of buttons) {
        if (
            button &&
            typeof button.getAttribute === 'function' &&
            button.getAttribute('data-config-id') === String(configId)
        ) {
            if (typeof button.focus === 'function') button.focus();
            return true;
        }
    }
    return false;
};

const parseIndicatorParamsObject = (rawValue) => {
    const raw = String(rawValue || '').trim();
    const parsed = raw ? JSON.parse(raw) : {};
    if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) {
        throw new Error('Indicator parameters must be a JSON object');
    }
    return parsed;
};

const buildIndicatorParamsDiff = (originalParams, incomingParams) => {
    const original = originalParams && typeof originalParams === 'object' ? originalParams : {};
    const incoming = incomingParams && typeof incomingParams === 'object' ? incomingParams : {};
    const diff = {};
    for (const key of Object.keys(original)) {
        if (!Object.prototype.hasOwnProperty.call(incoming, key)) {
            diff[key] = null;
        }
    }
    for (const [key, value] of Object.entries(incoming)) {
        if (
            !Object.prototype.hasOwnProperty.call(original, key) ||
            JSON.stringify(original[key]) !== JSON.stringify(value)
        ) {
            diff[key] = value;
        }
    }
    return diff;
};

const parseConfigAmount = (inputId) => {
    const raw = document.getElementById(inputId)?.value;
    const value = Number(raw);
    if (!Number.isFinite(value) || value <= 0 || value > 1e12) return null;
    return value;
};

export const invalidateConfigsCache = () => {
    cachedConfigs = null;
};

export const fetchConfigs = async (forceRefresh = false) => {
    try {
        let data;
        if (cachedConfigs && !forceRefresh) {
            data = cachedConfigs;
        } else {
            data = await getConfigs();
            cachedConfigs = data;
        }
        
        const tbody = document.getElementById('configs-body');
        if (!tbody) return;
        tbody.innerHTML = '';

        data.forEach(conf => {
            const tr = document.createElement('tr');
            
            // Column 1: ID
            const tdId = document.createElement('td');
            tdId.textContent = conf.id;
            tr.appendChild(tdId);

            // Column 2: Strategy Name
            const tdStrat = document.createElement('td');
            const strongStrat = document.createElement('strong');
            strongStrat.textContent = conf.strategy_name;
            tdStrat.appendChild(strongStrat);
            tr.appendChild(tdStrat);

            // Column 3: Asset & Market Status
            const tdAsset = document.createElement('td');
            tdAsset.textContent = conf.asset + ' ';
            const spanMarket = document.createElement('span');
            if (conf.market_open) {
                spanMarket.className = 'market-status open';
                spanMarket.title = 'Market Open';
            } else {
                spanMarket.className = 'market-status closed';
                spanMarket.title = 'Market Closed';
            }
            spanMarket.textContent = '●';
            tdAsset.appendChild(spanMarket);
            tr.appendChild(tdAsset);

            // Column 4: Timeframe
            const tdTimeframe = document.createElement('td');
            tdTimeframe.textContent = conf.timeframe;
            tr.appendChild(tdTimeframe);

            // Column 5: Initial Capital
            const tdInitCap = document.createElement('td');
            tdInitCap.textContent = formatCurrency(conf.initial_capital);
            tr.appendChild(tdInitCap);

            // Column 6: Initial Capital Bucket
            const tdInitBucket = document.createElement('td');
            tdInitBucket.textContent = formatCurrency(conf.initial_capital_bucket);
            tr.appendChild(tdInitBucket);

            // Column 7: Max Capital Bucket
            const tdMaxBucket = document.createElement('td');
            tdMaxBucket.textContent = formatCurrency(conf.max_capital_bucket);
            tr.appendChild(tdMaxBucket);

            // Column 8: Max Entry Price
            const tdMaxEntry = document.createElement('td');
            tdMaxEntry.textContent = formatCurrency(conf.max_entry_price);
            tr.appendChild(tdMaxEntry);

            // Column 9: Status Badge
            const tdStatus = document.createElement('td');
            const statusSpan = document.createElement('span');
            if (conf.status === 'active') {
                statusSpan.className = 'badge active';
                statusSpan.textContent = 'Active';
            } else if (conf.status === 'inactive') {
                statusSpan.className = 'badge inactive';
                statusSpan.textContent = 'Inactive';
            } else if (conf.status === 'waiting_data') {
                const wp = conf.warmup_progress;
                if (wp && wp.current_bars !== undefined && wp.required_bars !== undefined) {
                    const pct = wp.progress_pct || 0;
                    const container = document.createElement('div');
                    container.className = 'warmup-progress';
                    const bar = document.createElement('div');
                    bar.className = 'warmup-bar';
                    const fill = document.createElement('div');
                    fill.className = 'warmup-fill';
                    fill.style.width = pct + '%';
                    bar.appendChild(fill);
                    const text = document.createElement('span');
                    text.className = 'warmup-text';
                    text.textContent = wp.current_bars + '/' + wp.required_bars + ' (' + pct + '%)';
                    container.appendChild(bar);
                    container.appendChild(text);
                    tdStatus.appendChild(container);
                } else {
                    statusSpan.className = 'badge warning';
                    statusSpan.textContent = 'Waiting';
                    tdStatus.appendChild(statusSpan);
                }
            } else if (conf.status === 'error') {
                statusSpan.className = 'badge error';
                if (conf.last_error) {
                    statusSpan.classList.add('has-tooltip');
                    statusSpan.textContent = 'Error';
                    const tooltipSpan = document.createElement('span');
                    tooltipSpan.className = 'tooltip';
                    tooltipSpan.textContent = conf.last_error;
                    statusSpan.appendChild(tooltipSpan);
                } else {
                    statusSpan.textContent = 'Error';
                }
            } else {
                statusSpan.className = 'badge inactive';
                statusSpan.textContent = conf.status || 'Inactive';
            }
            tdStatus.appendChild(statusSpan);
            tr.appendChild(tdStatus);

            // Column 10: Strategy Toggle Switch
            const tdToggle = document.createElement('td');
            const labelSwitch = document.createElement('label');
            labelSwitch.className = 'switch';
            labelSwitch.title = 'Pause / Resume Strategy';

            const inputCheckbox = document.createElement('input');
            inputCheckbox.type = 'checkbox';
            inputCheckbox.className = 'toggle-strategy-active';
            inputCheckbox.setAttribute('data-id', conf.id);
            inputCheckbox.checked = conf.is_active;
            inputCheckbox.setAttribute('aria-label', `Enable or disable strategy ${conf.strategy_name} for ${conf.asset}`);

            const spanSlider = document.createElement('span');
            spanSlider.className = 'slider round';

            labelSwitch.appendChild(inputCheckbox);
            labelSwitch.appendChild(spanSlider);
            tdToggle.appendChild(labelSwitch);
            tr.appendChild(tdToggle);

            // Column 11: Edit Button
            const tdEdit = document.createElement('td');
            const btnEdit = document.createElement('button');
            btnEdit.className = 'btn-edit';
            btnEdit.confData = conf;
            btnEdit.textContent = 'Edit';
            btnEdit.setAttribute('data-config-id', String(conf.id));
            btnEdit.setAttribute('aria-label', `Edit configuration for strategy ${conf.strategy_name} for ${conf.asset}`);
            tdEdit.appendChild(btnEdit);
            tr.appendChild(tdEdit);

            tbody.appendChild(tr);
        });
        enhanceTooltips(tbody);

        // Re-populate Asset Select Dropdown, preserving current selection
        const selector = document.getElementById('asset-selector');
        if (selector) {
            const currentValue = selector.value;
            while (selector.options.length > 1) {
                selector.remove(1);
            }
            const assets = [...new Set(data.map(c => c.asset))];
            assets.forEach(asset => {
                const opt = document.createElement('option');
                opt.value = asset;
                opt.textContent = asset;
                selector.appendChild(opt);
            });
            if (currentValue && assets.includes(currentValue)) {
                selector.value = currentValue;
            }
        }

        // Bind strategy toggle switches
        document.querySelectorAll('.toggle-strategy-active').forEach(checkbox => {
            checkbox.addEventListener('change', async (e) => {
                const target = e.target;
                const id = target.getAttribute('data-id');
                if (id === null || togglesInFlight.has(String(id))) return;
                const isActive = target.checked;
                togglesInFlight.add(String(id));
                target.disabled = true;
                
                try {
                    const res = await toggleConfig(id, isActive);
                    if (res.ok) {
                        cachedConfigs = null; // Invalidate cache
                        await fetchConfigs(); // reload statuses
                    } else {
                        if (!isErrorStatusAlreadyNotified(res.status)) {
                            showError('Failed to toggle strategy status.', `Status code: ${res.status}`);
                        }
                        target.checked = !isActive;
                    }
                } catch(err) {
                    if (!(err && err.userNotified)) {
                        showError('An error occurred while toggling strategy status.', err);
                    }
                    target.checked = !isActive;
                } finally {
                    togglesInFlight.delete(String(id));
                    target.disabled = false;
                }
            });
        });

        // Bind edit buttons
        document.querySelectorAll('.btn-edit').forEach(btn => {
            btn.addEventListener('click', (e) => {
                const conf = e.currentTarget.confData;
                openEditModal(conf, e.currentTarget);
            });
        });
    } catch (e) { console.error('Error rendering configs', e); }
};

export const openEditModal = (conf, triggerEl) => {
    const modal = document.getElementById('edit-modal');
    if (!modal) return;
    editConfigId = conf.id;
    editOriginalParams = conf.indicator_params && typeof conf.indicator_params === 'object'
        ? { ...conf.indicator_params }
        : {};
    modal.triggerElement = triggerEl;
    modal.restoreFocus = () => {
        if (!focusConfigTrigger(editConfigId) && triggerEl && typeof triggerEl.focus === 'function') {
            triggerEl.focus();
        }
    };
    document.getElementById('edit-id').value = conf.id;
    document.getElementById('edit-initial-cap').value = conf.initial_capital;
    document.getElementById('edit-initial-bucket').value = conf.initial_capital_bucket;
    document.getElementById('edit-max-bucket').value = conf.max_capital_bucket;
    document.getElementById('edit-max-entry').value = conf.max_entry_price;
    document.getElementById('edit-is-active').checked = conf.is_active;
    document.getElementById('edit-indicator-params').value = JSON.stringify(conf.indicator_params || {}, null, 2);
    modal.style.display = 'flex';
    setTimeout(() => {
        const firstInput = document.getElementById('edit-initial-cap');
        if (firstInput) {
            firstInput.focus();
            firstInput.select();
        }
    }, 50);
};

export const initConfigsModule = () => {
    const modal = document.getElementById('edit-modal');
    const form = document.getElementById('config-form');
    if (!modal || !form) return;

    setupModalAccessibility(modal, '.close-modal', '#edit-initial-cap');

    form.onsubmit = async (e) => {
        e.preventDefault();
        const id = document.getElementById('edit-id').value;
        const submitBtn = form.querySelector('button[type="submit"]');
        
        let indicatorParams = {};
        try {
            indicatorParams = parseIndicatorParamsObject(
                document.getElementById('edit-indicator-params').value
            );
        } catch (err) {
            showToast('Indicator parameters must be a valid JSON object.', 'error');
            return;
        }

        const initialCap = parseConfigAmount('edit-initial-cap');
        const initialBucket = parseConfigAmount('edit-initial-bucket');
        const maxBucket = parseConfigAmount('edit-max-bucket');
        const maxEntry = parseConfigAmount('edit-max-entry');

        if (initialCap === null) {
            showToast('Initial capital must be a finite number greater than 0 and at most 1e12.', 'error');
            return;
        }
        if (initialBucket === null) {
            showToast('Initial capital bucket must be a finite number greater than 0 and at most 1e12.', 'error');
            return;
        }
        if (maxBucket === null) {
            showToast('Maximum capital bucket must be a finite number greater than 0 and at most 1e12.', 'error');
            return;
        }
        if (maxEntry === null) {
            showToast('Maximum entry price must be a finite number greater than 0 and at most 1e12.', 'error');
            return;
        }
        if (initialBucket > maxBucket) {
            showToast('Initial capital bucket cannot exceed maximum bucket.', 'error');
            return;
        }

        const payload = {
            initial_capital: initialCap,
            initial_capital_bucket: initialBucket,
            max_capital_bucket: maxBucket,
            max_entry_price: maxEntry,
            is_active: document.getElementById('edit-is-active').checked,
            indicator_params: buildIndicatorParamsDiff(editOriginalParams, indicatorParams)
        };

        setButtonLoading(submitBtn, true, 'Saving...');

        try {
            const res = await updateConfig(id, payload);
            if (res.ok) {
                modal.style.display = 'none';
                showToast('Configuration updated successfully.', 'success');
                cachedConfigs = null;
                await fetchConfigs();
                if (modal.restoreFocus) {
                    modal.restoreFocus();
                } else if (modal.triggerElement && typeof modal.triggerElement.focus === 'function') {
                    modal.triggerElement.focus();
                }
            } else {
                if (!isErrorStatusAlreadyNotified(res.status)) {
                    showError('Failed to update configuration.', `Status code: ${res.status}`);
                }
            }
        } catch (err) {
            if (!(err && err.userNotified)) {
                showError('An error occurred while updating the configuration.', err);
            }
        } finally {
            setButtonLoading(submitBtn, false);
        }
    };
};
