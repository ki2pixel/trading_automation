// Accessible portal tooltip for table badges and evaluation details.
let tooltipCounter = 0;
let portal = null;
let listenersAttached = false;

const ensurePortal = () => {
    if (typeof document === 'undefined') return null;
    if (!portal) {
        portal = document.getElementById('global-tooltip');
        if (!portal) {
            portal = document.createElement('div');
            portal.id = 'global-tooltip';
            portal.className = 'global-tooltip';
            portal.setAttribute('role', 'tooltip');
            portal.hidden = true;
            const mount = document.body || document.documentElement;
            if (mount && typeof mount.appendChild === 'function') {
                mount.appendChild(portal);
            }
        }
    }
    if (!listenersAttached) {
        listenersAttached = true;
        if (typeof document !== 'undefined' && typeof document.addEventListener === 'function') {
            document.addEventListener('keydown', (event) => {
                if (event.key === 'Escape') hideTooltip();
            });
        }
        if (typeof window !== 'undefined' && typeof window.addEventListener === 'function') {
            window.addEventListener('scroll', hideTooltip, true);
            window.addEventListener('resize', hideTooltip);
        }
    }
    return portal;
};

export const hideTooltip = () => {
    if (portal) {
        portal.hidden = true;
        portal.textContent = '';
    }
};

const showTooltip = (trigger, text) => {
    const tooltip = ensurePortal();
    if (!tooltip) return;
    tooltip.textContent = text;
    tooltip.hidden = false;

    if (typeof trigger.getBoundingClientRect === 'function') {
        const rect = trigger.getBoundingClientRect();
        const viewportWidth = (typeof window !== 'undefined' && window.innerWidth) || 1024;
        const halfWidth = Math.min(180, Math.max(0, (viewportWidth - 24) / 2));
        const center = rect.left + rect.width / 2;
        const clampedLeft = Math.min(Math.max(center, halfWidth), viewportWidth - halfWidth);
        const placeAbove = rect.top > 90;
        tooltip.style.left = `${clampedLeft}px`;
        tooltip.style.top = `${placeAbove ? rect.top - 8 : rect.bottom + 8}px`;
        tooltip.style.transform = placeAbove ? 'translate(-50%, -100%)' : 'translate(-50%, 0)';
    }
};

export const enhanceTooltips = (root = document) => {
    if (!root || typeof root.querySelectorAll !== 'function') return;
    const triggers = root.querySelectorAll('.has-tooltip, .has-tooltip-detail');
    triggers.forEach((trigger) => {
        if (!trigger || typeof trigger.querySelector !== 'function') return;
        if (trigger.getAttribute('data-tooltip-enhanced') === 'true') return;
        const source = trigger.querySelector('.tooltip');
        if (!source) return;
        const text = source.textContent;
        if (!text) return;

        tooltipCounter += 1;
        const describedById = `tooltip-text-${tooltipCounter}`;
        source.id = describedById;
        trigger.setAttribute('tabindex', '0');
        trigger.setAttribute('data-tooltip-enhanced', 'true');
        trigger.setAttribute('aria-describedby', 'global-tooltip');

        const show = () => showTooltip(trigger, text);
        const hide = () => hideTooltip();
        trigger.addEventListener('mouseenter', show);
        trigger.addEventListener('mouseleave', hide);
        trigger.addEventListener('focus', show);
        trigger.addEventListener('blur', hide);
        trigger.addEventListener('keydown', (event) => {
            if (event.key === 'Escape') hideTooltip();
        });
    });
};
