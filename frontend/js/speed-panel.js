/* Internet speed on the Network page, from the dashboard's own tests (admins
   can run one) and from Speedtest Tracker, each in its own block: the latest
   test, the month's usual, and every test of the last 30 days drawn as two
   lines (down and up) with failed tests marked. Server: backend/api_more.py
   (nativespeed.py, speedtest.py). */

import { getJson } from './api.js';
import { bytes, esc, ago, uptime } from './format.js';
import { isAdmin } from './role.js';
import { send } from './settings-form.js';
import { toast } from './toast.js';

const $ = (id) => document.getElementById(id);
const EVERY = 5 * 60000;
const EVERY_RUNNING = 3000;      // while a test runs
const SVG = 'http://www.w3.org/2000/svg';

const mbps = (bits) => (bits == null ? '—' : bits >= 1e9 ? `${(bits / 1e9).toFixed(2)} Gbps`
    : `${(bits / 1e6).toFixed(bits >= 1e8 ? 0 : 1)} Mbps`);
const fact = (html, tone = '', title = '') =>
    `<span class="qb__fact"${tone ? ` data-tone="${tone}"` : ''}${title ? ` title="${esc(title)}"` : ''}>${html}</span>`;

function headline(el, status, line, tone, hasData) {
    if (status.ok === false) {
        el.dataset.tone = 'crit';
        el.textContent = `Speedtest Tracker is not answering: ${status.error}${hasData ? ' (showing its last report)' : ''}`;
    } else if (status.ok === null) {
        el.dataset.tone = '';
        el.textContent = 'Reading Speedtest Tracker…';
    } else {
        el.dataset.tone = tone;
        el.textContent = `${line} · checked ${ago(Date.now() / 1000 - status.checked)}`;
    }
}

/** Down and up over the 30 days, failed tests as red marks on the floor. */
function chart(root, results, now) {
    const w = root.clientWidth || 800;
    const h = w < 480 ? 160 : 196;
    const pad = { l: 54, r: 10, t: 10, b: 22 };
    const start = now - 30 * 86400;
    const done = results.filter((r) => r.ok && r.down != null);
    const peak = Math.max(10e6, ...done.map((r) => Math.max(r.down, r.up || 0))) * 1.1;
    const x = (t) => pad.l + ((t - start) / (now - start)) * (w - pad.l - pad.r);
    const y = (v) => pad.t + (1 - v / peak) * (h - pad.t - pad.b);
    const el = (name, attrs) => {
        const node = document.createElementNS(SVG, name);
        Object.entries(attrs).forEach(([k, v]) => node.setAttribute(k, v));
        return node;
    };
    const svg = el('svg', { viewBox: `0 0 ${w} ${h}`, width: w, height: h, role: 'img',
        'aria-label': `Download and upload speed of ${results.length} tests over 30 days` });
    for (let i = 0; i <= 3; i++) {
        const v = (peak / 1.1) * (i / 3);
        svg.append(el('line', { x1: pad.l, x2: w - pad.r, y1: y(v), y2: y(v), class: 'speed__grid' }));
        const label = el('text', { x: pad.l - 8, y: y(v) + 4, class: 'speed__axis', 'text-anchor': 'end' });
        label.textContent = v >= 1e9 ? `${(v / 1e9).toFixed(1)}G` : `${Math.round(v / 1e6)}M`;
        svg.append(label);
    }
    for (let d = 0; d <= 30; d += w < 360 ? 14 : 7) {
        const t = now - (30 - d) * 86400;
        const label = el('text', { x: x(t), y: h - 4, class: 'speed__axis', 'text-anchor': 'middle' });
        label.textContent = new Date(t * 1000).toLocaleDateString(undefined, { day: 'numeric', month: 'short' });
        svg.append(label);
    }
    for (const [key, cls] of [['up', 'speed__line speed__line--up'], ['down', 'speed__line']]) {
        const pts = done.filter((r) => r[key] != null).map((r) => `${x(r.at).toFixed(1)},${y(r[key]).toFixed(1)}`);
        if (pts.length) svg.append(el('polyline', { points: pts.join(' '), class: cls }));
        if (pts.length < 40) {
            done.filter((r) => r[key] != null).forEach((r) => svg.append(el('circle', {
                cx: x(r.at), cy: y(r[key]), r: 2.5, class: `${cls} speed__dot` })));
        }
    }
    results.filter((r) => !r.ok).forEach((r) => {
        const mark = el('line', { x1: x(r.at), x2: x(r.at), y1: h - pad.b, y2: h - pad.b - 10, class: 'speed__failed' });
        const tip = el('title', {});
        tip.textContent = `Failed ${new Date(r.at * 1000).toLocaleString()}${r.error ? `: ${r.error}` : ''}`;
        mark.append(tip);
        svg.append(mark);
    });
    root.replaceChildren(svg);
}

const tests = (n) => `${n} test${n === 1 ? '' : 's'}`;

function headlineText(d, last) {
    return last ? `${tests(d.results.length)} in 30 days · latest ${ago(d.now - last.at)}` : 'No tests in the last 30 days';
}

/** The figures under a block's title, and its chart. */
function show(prefix, d) {
    const results = d.results || [];
    const last = results[results.length - 1];
    const s = d.summary;
    const facts = [];
    if (last) {
        facts.push(last.ok
            ? fact(`<i class="fa-solid fa-arrow-down"></i><b>${mbps(last.down)}</b>`, d.problem === 'slow' ? 'warn' : '',
                'Latest download')
            : fact('<i class="fa-solid fa-triangle-exclamation"></i><b>Latest test failed</b>', 'crit', last.error));
        if (last.ok) {
            facts.push(fact(`<i class="fa-solid fa-arrow-up"></i><b>${mbps(last.up)}</b>`, '', 'Latest upload'),
                fact(`<b>${last.ping != null ? last.ping.toFixed(0) : '—'}</b> ms ping`));
            if (last.jitter != null) facts.push(fact(`<b>${last.jitter.toFixed(1)}</b> ms jitter`));
            if (last.loss != null) facts.push(fact(`<b>${last.loss.toFixed(1)}</b>% packets lost`, last.loss >= 1 ? 'warn' : ''));
        }
    }
    if (s) {
        facts.push(fact(`Usual: <b>${mbps(s.down)}</b> down, <b>${mbps(s.up)}</b> up`, '', 'Median of 30 days'));
        if (s.failed) facts.push(fact(`<b>${s.failed}</b> failed`, 'crit'));
    }
    if (last?.server) facts.push(fact(`<i class="fa-solid fa-server"></i>${esc(last.server)}${last.isp ? ` · ${esc(last.isp)}` : ''}`));
    if (d.bytes) facts.push(fact(`<b>${bytes(d.bytes)}</b> used by tests`, '', 'Sent and received by the tests of 30 days'));
    $(`${prefix}-strip`).innerHTML = facts.join('');
    const root = $(`${prefix}-chart`);
    if (results.length) chart(root, results, d.now);
    else root.innerHTML = '';
}

/** Redraw from the last response when the sidebar or viewport changes width. */
function redrawOnResize(prefix, latest) {
    const root = $(`${prefix}-chart`);
    let width = 0;
    new ResizeObserver(([entry]) => {
        if (width === entry.contentRect.width) return;
        width = entry.contentRect.width;
        const d = latest();
        if (width && d?.results?.length) chart(root, d.results, d.now);
    }).observe(root);
}

/** Speedtest Tracker's tests. */
export function startSpeedPanel() {
    let latest = null;
    async function read() {
        let d;
        try {
            d = await getJson('/api/speedtest');
        } catch (err) {
            console.error('Speedtest Tracker request failed:', err);
            return;
        }
        $('speed-block').hidden = !d.status.configured;
        if (!d.status.configured) return;
        const open = $('speed-open');
        open.hidden = !d.url;
        if (d.url) open.href = d.url;
        latest = d;
        const results = d.results || [];
        headline($('speed-status'), d.status, headlineText(d, results[results.length - 1]),
            d.problem ? 'warn' : 'ok', Boolean(d.results));
        show('speed', d);
    }
    read();
    setInterval(read, EVERY);
    redrawOnResize('speed', () => latest);
}

/** The dashboard's own tests. Reading them never starts one: only the button does. */
export function startNativeSpeedPanel() {
    const button = $('nspeed-run');
    let latest = null;
    let timer = null;

    function schedule(d) {
        if (!d.every_hours) return 'no schedule';
        const wait = d.next - d.now;
        return wait < 60 ? 'next test due now' : `next test in ${uptime(wait)}`;
    }

    async function read() {
        clearTimeout(timer);
        let d;
        try {
            d = await getJson('/api/nativespeed');
        } catch (err) {
            console.error('Speed test request failed:', err);
            timer = setTimeout(read, latest?.running ? EVERY_RUNNING : EVERY);
            return;
        }
        timer = setTimeout(read, d.running ? EVERY_RUNNING : EVERY);
        $('nspeed-block').hidden = !d.configured;
        if (!d.configured) return;
        const finished = latest?.running && !d.running;
        latest = d;
        const last = d.results[d.results.length - 1];
        const status = $('nspeed-status');
        status.dataset.tone = d.running ? '' : d.problem ? 'warn' : last ? 'ok' : '';
        status.textContent = d.running ? `Testing with ${d.tool}… ${Math.max(0, Math.round(d.now - d.running))} s`
            : `${headlineText(d, last)} · ${d.tool} · ${schedule(d)}`;
        button.disabled = Boolean(d.running);
        button.textContent = d.running ? 'Testing…' : 'Run a test';
        show('nspeed', d);
        if (finished && isAdmin() && last) {
            toast(last.ok ? `Speed test done: ${mbps(last.down)} down, ${mbps(last.up)} up` : `Speed test failed: ${last.error}`,
                { tone: last.ok ? 'ok' : 'crit' });
        }
    }

    button.addEventListener('click', async () => {
        button.disabled = true;
        try {
            await send('/api/nativespeed/run', 'POST', {});
        } catch (err) {
            toast(err.message);
        }
        button.disabled = false;
        read();
    });
    read();
    redrawOnResize('nspeed', () => latest);
}
