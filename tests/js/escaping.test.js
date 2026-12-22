'use strict';
// Data sent by minions must never reach innerHTML unescaped. Runs the real app.js on a minimal DOM
// that records every innerHTML assignment.
const test = require('node:test');
const assert = require('node:assert');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const PAYLOAD = '"><img src=x onerror=alert(1)>';
const sinks = [];

function element() {
    const el = {
        dataset: {}, style: {}, children: [],
        classList: { add() {}, remove() {}, toggle() {}, contains: () => false },
        addEventListener() {}, setAttribute() {}, getAttribute: () => '',
        appendChild(c) { this.children.push(c); return c; },
        querySelector: () => element(), querySelectorAll: () => [], closest: () => null,
    };
    let html = '';
    Object.defineProperty(el, 'innerHTML', { get: () => html, set: v => { html = v; sinks.push(v); } });
    Object.defineProperty(el, 'outerHTML', { get: () => html });
    Object.defineProperty(el, 'firstElementChild', { get: () => element() });
    return el;
}

const window = { addEventListener() {} };
vm.runInNewContext(fs.readFileSync(path.join(__dirname, '../../salt_conductor/static/js/app.js'), 'utf8'), {
    window, bootstrap: {}, setInterval() {}, console,
    document: {
        documentElement: element(), createElement: element, querySelector: () => null, querySelectorAll: () => [],
        getElementById: () => null, addEventListener() {},
    },
});
const SW = window.SW;

function assertEscaped(render) {
    sinks.length = 0;
    const ret = render();
    const html = sinks.concat(typeof ret === 'string' ? ret : []).join('\n');
    assert.ok(html.length > 0);
    assert.ok(!html.includes('<img'), html);
}

test('job results', () => {
    assertEscaped(() => SW.renderResults(element(), { [PAYLOAD]: { ret: PAYLOAD, retcode: PAYLOAD } }, { fullReturn: true }));
});

test('nested return data', () => {
    assertEscaped(() => SW.renderResults(element(), { web01: { [PAYLOAD]: [PAYLOAD, { a: PAYLOAD }] } }));
});

test('state results', () => {
    const item = { result: false, comment: PAYLOAD, name: PAYLOAD, __sls__: PAYLOAD, start_time: PAYLOAD, duration: PAYLOAD,
        changes: { diff: PAYLOAD, [PAYLOAD]: PAYLOAD } };
    assertEscaped(() => SW.renderResults(element(), { web01: { [`file_|-${PAYLOAD}_|-x_|-managed`]: item } }));
});

test('events', () => {
    assertEscaped(() => SW.eventRow({ tag: PAYLOAD, data: { jid: PAYLOAD, fun: PAYLOAD, id: PAYLOAD, tgt: PAYLOAD } }, 'now'));
});

test('remote shell', () => {
    assertEscaped(() => SW.shellOutput(PAYLOAD, { retcode: PAYLOAD, stdout: PAYLOAD, stderr: PAYLOAD }, true));
    assertEscaped(() => SW.shellOutput(PAYLOAD, PAYLOAD, true));
});
