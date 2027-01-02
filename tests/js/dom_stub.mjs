// Minimal DOM/browser stubs for deterministic Node tests of the dashboard ES modules.

export class FakeClassList {
    constructor(element, initial = []) {
        this.element = element;
        this.set = new Set(initial);
    }
    add(...classes) {
        for (const c of classes) if (c) this.set.add(c);
    }
    remove(...classes) {
        for (const c of classes) this.set.delete(c);
    }
    contains(c) {
        return this.set.has(c);
    }
    toggle(c, force) {
        if (force === undefined) {
            if (this.set.has(c)) {
                this.set.delete(c);
                return false;
            }
            this.set.add(c);
            return true;
        }
        if (force) {
            this.set.add(c);
            return true;
        }
        this.set.delete(c);
        return false;
    }
    toString() {
        return Array.from(this.set).join(' ');
    }
}

export class FakeElement {
    constructor(tag = 'div', id = '') {
        this.tagName = String(tag).toUpperCase();
        this.id = id;
        this.style = {};
        this.classList = new FakeClassList(this);
        this.children = [];
        this.parentNode = null;
        this.listeners = {};
        this.attributes = {};
        this.dataset = {};
        this.options = [];
        this._textContent = '';
        this._innerHTML = '';
        this._innerText = '';
        this.value = '';
        this.checked = false;
        this.disabled = false;
        this.scrollTop = 0;
        this.scrollHeight = 0;
        this.title = '';
        this.onclick = null;
    }
    get className() {
        return this.classList.toString();
    }
    set className(value) {
        this.classList = new FakeClassList(this, String(value || '').split(/\s+/).filter(Boolean));
    }
    get textContent() {
        if (this.children.length > 0) {
            return this.children.map((c) => c.textContent || '').join('');
        }
        return this._textContent;
    }
    set textContent(value) {
        this.children = [];
        this._textContent = String(value ?? '');
    }
    get innerText() {
        return this.textContent;
    }
    set innerText(value) {
        this.textContent = value;
    }
    get innerHTML() {
        return this._innerHTML;
    }
    set innerHTML(value) {
        this._innerHTML = String(value ?? '');
    }
    get firstElementChild() {
        return this.children[0] || null;
    }
    appendChild(child) {
        if (child && typeof child === 'object') {
            child.parentNode = this;
        }
        this.children.push(child);
        return child;
    }
    removeChild(child) {
        const index = this.children.indexOf(child);
        if (index >= 0) {
            this.children.splice(index, 1);
        }
        if (child && typeof child === 'object') child.parentNode = null;
        return child;
    }
    replaceChildren(...nodes) {
        for (const child of this.children) {
            if (child && typeof child === 'object') child.parentNode = null;
        }
        this.children = [];
        for (const node of nodes) this.appendChild(node);
    }
    remove() {
        if (this.parentNode) this.parentNode.removeChild(this);
    }
    addEventListener(type, handler) {
        if (!this.listeners[type]) this.listeners[type] = [];
        this.listeners[type].push(handler);
    }
    dispatchEvent(type, event = {}) {
        const evt = {
            type,
            target: this,
            currentTarget: this,
            preventDefault() {},
            ...event,
        };
        for (const handler of this.listeners[type] || []) {
            handler(evt);
        }
        if (type === 'click' && typeof this.onclick === 'function') {
            this.onclick(evt);
        }
        return evt;
    }
    click() {
        this.dispatchEvent('click', { target: this, currentTarget: this });
    }
    setAttribute(name, value) {
        this.attributes[name] = String(value);
    }
    getAttribute(name) {
        return Object.prototype.hasOwnProperty.call(this.attributes, name)
            ? this.attributes[name]
            : null;
    }
    querySelectorAll() {
        return [];
    }
    querySelector() {
        return null;
    }
    focus() {
        this._focused = true;
    }
    select() {}
    scrollTo() {}
}

export function createDom(initialElements = {}) {
    const elements = new Map();
    const documentListeners = {};
    const createElement = (tag = 'div', id = '') => new FakeElement(tag, id);

    for (const [id, config] of Object.entries(initialElements)) {
        const element = config instanceof FakeElement ? config : createElement(config?.tag || 'div', id);
        if (config && !(config instanceof FakeElement)) {
            Object.assign(element, config);
            if (config.className) element.className = config.className;
            if (config.checked !== undefined) element.checked = config.checked;
        }
        elements.set(id, element);
    }

    const document = {
        hidden: false,
        listeners: documentListeners,
        createElement,
        createTextNode(text) {
            return { nodeType: 3, textContent: String(text) };
        },
        getElementById(id) {
            return elements.has(id) ? elements.get(id) : null;
        },
        querySelectorAll() {
            return [];
        },
        querySelector() {
            return null;
        },
        addEventListener(type, handler) {
            if (!documentListeners[type]) documentListeners[type] = [];
            documentListeners[type].push(handler);
        },
        dispatchEvent(type, event = {}) {
            for (const handler of documentListeners[type] || []) {
                handler({ type, target: document, ...event });
            }
        },
    };

    return {
        document,
        elements,
        ensure(id, tag = 'div') {
            if (!elements.has(id)) {
                elements.set(id, createElement(tag, id));
            }
            return elements.get(id);
        },
    };
}

export function fakeResponse(body = {}, { status = 200, headers = {} } = {}) {
    const normalizedHeaders = {};
    for (const [key, value] of Object.entries(headers)) {
        normalizedHeaders[key.toLowerCase()] = String(value);
    }
    const make = () => ({
        ok: status >= 200 && status < 300,
        status,
        redirected: false,
        url: '',
        headers: {
            get(name) {
                return normalizedHeaders[String(name).toLowerCase()] ?? null;
            },
        },
        async json() {
            if (typeof body === 'function') return body();
            return body;
        },
        clone() {
            return make();
        },
        text: async () => (typeof body === 'string' ? body : JSON.stringify(body)),
    });
    return make();
}

export function installWindow(originalFetch, locationHref = '/') {
    const url = new URL(locationHref, 'http://localhost');
    const listeners = {};
    const window = {
        fetch: originalFetch,
        location: {
            href: url.href,
            origin: url.origin,
            pathname: url.pathname,
            search: url.search,
        },
        localStorage: {
            getItem() {
                return null;
            },
            setItem() {},
            removeItem() {},
        },
        addEventListener(type, handler) {
            if (!listeners[type]) listeners[type] = [];
            listeners[type].push(handler);
        },
        dispatchEvent(type, event = {}) {
            for (const handler of listeners[type] || []) {
                handler({ type, target: window, ...event });
            }
        },
        listeners,
    };
    globalThis.window = window;
    globalThis.fetch = (...args) => globalThis.window.fetch(...args);
    return window;
}
