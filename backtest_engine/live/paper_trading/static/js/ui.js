// UI and formatting utilities

const CURRENCY_FORMATTER = new Intl.NumberFormat('en-US', { style: 'currency', currency: 'EUR' });
const PERCENT_FORMATTER = new Intl.NumberFormat('en-US', { style: 'percent', minimumFractionDigits: 2 });
const SIGNED_PERCENT_FORMATTER = new Intl.NumberFormat('en-US', {
    minimumFractionDigits: 2,
    maximumFractionDigits: 2
});

const toFiniteNumber = (val) => {
    if (val === null || val === undefined || val === '' || typeof val === 'boolean') {
        return null;
    }
    const parsed = Number(val);
    return Number.isFinite(parsed) ? parsed : null;
};

export const normalizeFinancialValue = (val, threshold = 0.005) => {
    const numeric = toFiniteNumber(val);
    if (numeric === null) return null;
    return Math.abs(numeric) < threshold ? 0 : numeric;
};

export const formatCurrency = (val) => {
    const normalized = normalizeFinancialValue(val);
    if (normalized === null) return '—';
    return CURRENCY_FORMATTER.format(normalized === 0 ? 0 : normalized);
};

export const formatPercent = (val) => {
    const numeric = toFiniteNumber(val);
    if (numeric === null) return '—';
    const normalized = Math.abs(numeric) < 0.00005 ? 0 : numeric;
    return PERCENT_FORMATTER.format(normalized === 0 ? 0 : normalized);
};

export const formatSignedPercentValue = (val) => {
    const normalized = normalizeFinancialValue(val);
    if (normalized === null) return { text: '—', normalized: null };
    const sign = normalized > 0 ? '+' : normalized < 0 ? '-' : '';
    return {
        text: `${sign}${SIGNED_PERCENT_FORMATTER.format(Math.abs(normalized))}%`,
        normalized
    };
};


// Show toast notification (Glassmorphic Toast)
export function showToast(message, type = 'info') {
    const container = document.getElementById('toast-container');
    if (!container) return;
    
    const toast = document.createElement('div');
    toast.className = `toast toast-${type}`;
    
    const textSpan = document.createElement('span');
    textSpan.innerText = message;
    toast.appendChild(textSpan);
    
    const closeBtn = document.createElement('button');
    closeBtn.type = 'button';
    closeBtn.className = 'toast-close';
    closeBtn.setAttribute('aria-label', 'Dismiss notification');
    closeBtn.innerHTML = '&times;';
    closeBtn.onclick = () => dismissToast(toast);
    toast.appendChild(closeBtn);
    
    container.appendChild(toast);
    
    // Trigger animation
    setTimeout(() => toast.classList.add('show'), 10);
    
    // Auto-remove with hover pause
    let autoRemoveTimer = setTimeout(() => dismissToast(toast), 4000);
    
    toast.addEventListener('mouseenter', () => clearTimeout(autoRemoveTimer));
    toast.addEventListener('mouseleave', () => {
        autoRemoveTimer = setTimeout(() => dismissToast(toast), 2000);
    });
}

function dismissToast(toast) {
    if (toast.parentNode) {
        toast.classList.remove('show');
        setTimeout(() => toast.remove(), 300);
    }
}

// System error handler that prints technical details in console but shows generic messages in UI
export function showError(userMessage, technicalDetails = null) {
    if (technicalDetails) {
        console.error("Technical Details:", technicalDetails);
    }
    showToast(userMessage, 'error');
}

// Manage button loading state with spinner
export function setButtonLoading(btn, isLoading, loadingText = '') {
    if (!btn) return;
    if (isLoading) {
        btn.classList.add('btn-loading');
        btn.disabled = true;
        if (loadingText) {
            btn.dataset.originalText = btn.textContent;
            btn.textContent = loadingText;
        }
    } else {
        btn.classList.remove('btn-loading');
        btn.disabled = false;
        if (btn.dataset.originalText) {
            btn.textContent = btn.dataset.originalText;
            delete btn.dataset.originalText;
        }
    }
}
