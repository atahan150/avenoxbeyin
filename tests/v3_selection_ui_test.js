// The real /app.js arrives on stdin. No network, browser storage or external DOM.
'use strict';

const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');

const source = fs.readFileSync(0, 'utf8');
const suggestions = '/api/oneriler';
const settings = '/api/secici/';
const start = Date.parse('2026-12-14T10:00:00Z');
const literal = '<img src=x onerror=alert(1)> & "örnek"';
const flush = () => new Promise(resolve => setImmediate(resolve));

class Element {
  constructor(tag, id = '') {
    this.tag = tag;
    this.id = id;
    this.children = [];
    this.events = new Map();
    this.attributes = new Map();
    this.classList = { add() {}, toggle() {} };
    this.textContent = '';
    this.disabled = false;
    this.hidden = false;
    this.value = '';
  }
  get firstChild() { return this.children[0]; }
  append(...children) {
    for (const child of children) { child.parent = this; this.children.push(child); }
  }
  removeChild(child) { this.children.splice(this.children.indexOf(child), 1); child.parent = null; }
  remove() { this.parent.removeChild(this); }
  replaceWith(node) {
    const parent = this.parent;
    parent.children[parent.children.indexOf(this)] = node;
    node.parent = parent;
    this.parent = null;
  }
  contains(node) { return node === this || this.children.some(child => child.contains(node)); }
  setAttribute(name, value) { this.attributes.set(name, value); }
  removeAttribute(name) { this.attributes.delete(name); }
  addEventListener(name, callback) { this.events.set(name, callback); }
  dispatch(name) {
    const action = this.events.get(name);
    assert.ok(action, this.tag + ' has no ' + name + ' handler');
    return action({ currentTarget: this, preventDefault() {} });
  }
  click() { if (!this.disabled) { return this.dispatch('click'); } }
  focus() { this.ownerDocument.activeElement = this; }
  get innerHTML() { throw new Error('Markup reads are forbidden'); }
  set innerHTML(_) { throw new Error('Markup writes are forbidden'); }
  all(tag) { return [...(this.tag === tag ? [this] : []), ...this.children.flatMap(child => child.all(tag))]; }
  text() { return [this.textContent, ...this.children.map(child => child.text())].join(' '); }
}

function tab(readOnly = false) {
  let now = start;
  let nextTimer = 0;
  const timers = new Map();
  const nodes = new Map();
  const get = id => {
    if (!nodes.has(id)) { nodes.set(id, Object.assign(new Element('static', id), { ownerDocument: document })); }
    return nodes.get(id);
  };
  const requests = [];
  const pending = [];
  const window = {
    location: { hash: '#arama', replace(path) { this.redirect = path; } },
    addEventListener(name, handler) { this[name] = handler; },
  };
  const document = {
    hidden: false,
    querySelector: selector => ({ content: selector.includes('salt-okunur') ? Number(readOnly).toString() : 'csrf' }),
    querySelectorAll: selector => selector === '.gorunum'
      ? ['arama', 'oneriler', 'secici-ayarlar'].map(name => get('gorunum-' + name)) : [],
    getElementById: get,
    createElement: tag => Object.assign(new Element(tag), { ownerDocument: document }),
    createTextNode: text => Object.assign(new Element('#text'), { textContent: text }),
    addEventListener(name, handler) { this[name] = handler; },
  };
  const context = {
    Node: Element, window, document,
    Date: class extends Date { static now() { return now; } },
    setTimeout(callback, delay) { timers.set(++nextTimer, { callback, due: now + delay }); return nextTimer; },
    clearTimeout(id) { timers.delete(id); },
    fetch(path, options) {
      if (path === '/api/durum') { return Promise.resolve({ ok: true, json: async () => ({ kasa: 'örnek' }) }); }
      requests.push({ path, options });
      return new Promise(resolve => pending.push({ path, resolve }));
    },
  };
  for (const name of ['localStorage', 'sessionStorage', 'indexedDB']) {
    for (const object of [window, context]) {
      Object.defineProperty(object, name, { get() { throw new Error('Persistent browser storage accessed'); } });
    }
  }
  vm.runInNewContext(source, context);
  document.DOMContentLoaded();
  return {
    get, requests, window, document,
    navigate(hash) { window.location.hash = '#' + hash; window.hashchange(); },
    next(path) {
      const request = pending.shift();
      assert.equal(request?.path, path);
      return request;
    },
    clock(value, runTimers = true) {
      now = value;
      if (runTimers) {
        for (const [id, timer] of [...timers]) {
          if (timer.due <= now && timers.delete(id)) { timer.callback(); }
        }
      }
    },
    resume() { document.visibilitychange(); },
  };
}

async function respond(request, payload, status = 200) {
  request.resolve({ ok: status === 200, status, json: async () => payload });
  await flush();
}

function row(revision = 1, overrides = {}) {
  return {
    id: 'a'.repeat(32), revision, text: literal, destination: 'project_decision',
    scope: 'project', project: 'Örnek <kapsam>', sources: ['codex', 'claude'], count: 3,
    first_at: '2026-12-01T10:00:00Z', last_at: '2026-12-13T10:00:00Z', edited_at: null,
    expires_at: '2026-12-31T10:00:00Z',
    tokens: { duzenle: 'edit-' + revision, reddet: 'reject-' + revision, onayla: 'approve-' + revision },
    ...overrides,
  };
}

function snapshot(mode, overrides = {}) {
  return {
    mode, view: 'view-' + mode, generation: 2, config_readable: mode !== 'config_error',
    marker_readable: true, bindings_generation: 2, bindings: [], ...overrides,
  };
}

function button(root, text) {
  const control = root.all('button').find(item => item.textContent === text);
  assert.ok(control, 'Missing button: ' + text);
  return control;
}

function sent(browser, path, expected) {
  const record = browser.requests.at(-1);
  assert.equal(record.path, path);
  assert.equal(record.options.method, 'POST');
  assert.equal(record.options.credentials, 'same-origin');
  assert.equal(record.options.headers['X-Beyin-CSRF'], 'csrf');
  assert.deepEqual(JSON.parse(record.options.body), expected);
  return browser.next(path);
}

async function actions() {
  const a = tab(), b = tab();
  const initialFetches = a.requests.length + b.requests.length;
  assert.equal(initialFetches, 0);
  for (const browser of [a, b]) {
    browser.navigate('oneriler');
    await respond(browser.next(suggestions), { suggestions: [row()] });
  }
  const list = a.get('oneri-listesi');
  const approval = button(list, 'Onayla');
  assert.ok(list.text().includes(literal));
  assert.ok(list.text().includes('Örnek <kapsam>'));
  assert.match(list.text(), /Proje kuralı.*codex.*3.*İlk.*Son.*Düzenleme.*Kalan süre/si);
  assert.equal(list.all('img').length, 0);

  button(list, 'Düzenle').click();
  const input = list.all('textarea')[0];
  input.value = '<b>Yeni taslak</b>';
  input.dispatch('input');
  assert.equal(approval.disabled, true);
  approval.dispatch('click');
  const save = button(list, 'Düzenlemeyi kaydet');
  save.click();
  save.click();
  assert.equal(approval.disabled, true);
  await respond(sent(a, suggestions + '/duzenle', {
    id: row().id, revision: 1, token: 'edit-1', text: input.value,
  }), { suggestion: row(2, { text: '<b>Sunucudaki metin</b>', project: 'Doğrulanmış kapsam',
    edited_at: '2026-12-14T10:00:00Z' }) });
  assert.match(list.text(), /<b>Sunucudaki metin<\/b>.*Doğrulanmış kapsam/s);
  assert.doesNotMatch(list.text(), /Yeni taslak/);

  button(a.get('oneri-yenile'), 'Yenile').click();
  await respond(a.next(suggestions), { suggestions: [row(2)] });
  const approveCalls = a.requests.filter(request => request.path.endsWith('/onayla')).length;
  assert.equal(approveCalls, 0);

  const stale = button(b.get('oneri-listesi'), 'Onayla');
  stale.click();
  stale.click();
  await respond(sent(b, suggestions + '/onayla', {
    id: row().id, revision: 1, token: 'approve-1',
  }), { reason: 'conflict', mesaj: '' }, 409);
  assert.match(b.get('oneri-durum').text(), /Görünüm değişti/);
  await respond(b.next(suggestions), { suggestions: [row(2)] });
  assert.equal(b.requests.filter(request => request.path.endsWith('/onayla')).length, 1);
  assert.notEqual(button(b.get('oneri-listesi'), 'Onayla'), stale);

  a.navigate('arama');
  a.navigate('oneriler');
  const old = a.next(suggestions);
  a.navigate('arama');
  a.navigate('oneriler');
  await respond(a.next(suggestions), { suggestions: [row(3, { text: 'En yeni görünüm' })] });
  await respond(old, { suggestions: [row(2, { text: 'Geciken eski görünüm' })] });
  assert.match(list.text(), /En yeni görünüm/);
  assert.doesNotMatch(list.text(), /Geciken eski görünüm/);

  button(list, 'Düzenle').click();
  list.all('textarea')[0].value = 'Gidecek taslak';
  list.all('textarea')[0].dispatch('input');
  button(list, 'Düzenlemeyi kaydet').click();
  const abandonedEdit = a.next(suggestions + '/duzenle');
  a.navigate('arama');
  a.navigate('oneriler');
  await respond(a.next(suggestions), { suggestions: [row(4, { text: 'Güncel liste' })] });
  await respond(abandonedEdit, { suggestion: row(4, { text: 'Geciken düzenleme' }) });
  assert.match(list.text(), /Güncel liste/);
  assert.doesNotMatch(list.text(), /Geciken düzenleme/);
  button(list, 'Onayla').click();
  await respond(sent(a, suggestions + '/onayla', { id: row().id, revision: 4, token: 'approve-4' }),
    { status: 'partial', notify: true });
  assert.equal(list.all('li').length, 0);
  assert.equal(a.get('oneri-durum').text(), 'Kaynak yazıldı. Hafıza doğrulaması henüz tamamlanmadı.');

  a.navigate('arama');
  a.navigate('oneriler');
  await respond(a.next(suggestions), { suggestions: [row(5)] });
  button(list, 'Onayla').click();
  await respond(sent(a, suggestions + '/onayla', { id: row().id, revision: 5, token: 'approve-5' }),
    { status: 'partial', notify: false });
  assert.equal(a.get('oneri-durum').text(), '');

  button(b.get('oneri-listesi'), 'Reddet').click();
  await respond(sent(b, suggestions + '/reddet', { id: row().id, revision: 2, token: 'reject-2' }),
    { reason: 'session_required' }, 401);
  assert.equal(b.window.location.redirect, '/');
  assert.equal(b.get('oneri-listesi').all('li').length, 0);
  assert.equal(b.get('oneri-yenile').all('button').length, 0);
}

async function timeout() {
  const a = tab();
  a.navigate('oneriler');
  await respond(a.next(suggestions), { suggestions: [row(1, { expires_at: new Date(start + 2000).toISOString() })] });
  const list = a.get('oneri-listesi');
  a.clock(start + 1999);
  assert.equal(list.all('li').length, 1);
  a.clock(start + 2000);
  const visibleRows = list.all('li').length;
  assert.equal(visibleRows, 0);
  button(a.get('oneri-yenile'), 'Yenile').click();
  await respond(a.next(suggestions), { suggestions: [row(1, { expires_at: new Date(start + 3000).toISOString() })] });
  a.clock(start + 3000, false);
  a.resume();
  assert.equal(list.all('li').length, 0);
  assert.equal(a.requests.filter(request => request.options.method === 'POST').length, 0);

  button(a.get('oneri-yenile'), 'Yenile').click();
  await respond(a.next(suggestions), { suggestions: [row()] });
  button(list, 'Onayla').click();
  await respond(a.next(suggestions + '/onayla'), { reason: 'expired' }, 410);
  await respond(a.next(suggestions), { suggestions: [row(2)] });
  assert.equal(a.requests.filter(request => request.options.method === 'POST').length, 1);
}

async function transport() {
  const a = tab();
  a.navigate('secici-ayarlar');
  await respond(a.next(settings + 'durum'), snapshot('legacy', { generation: null, bindings_generation: null }));
  const form = a.get('secici-icerik');
  const preview = a.get('secici-onizleme');
  assert.match(form.text(), /Kurulmamış/);
  button(form, 'Açmayı önizle').click();
  await respond(sent(a, settings + 'mod', { view: 'view-legacy', mode: 'on' }),
    { view: snapshot('legacy'), result: { mode: 'on' }, token: 'enable' });
  assert.match(preview.text(), /Açık/);
  const commit = button(preview, 'Değişikliği onayla');
  commit.click();
  commit.click();
  await respond(sent(a, settings + 'mod', { token: 'enable' }), snapshot('on'));
  assert.match(form.text(), /Açık/);
  assert.equal(preview.all('button').length, 0);

  const [root, folder] = form.all('input');
  root.value = '/örnek/<dış>';
  folder.value = 'projects/<hedef>';
  form.all('form')[0].dispatch('submit');
  const binding = { root: '/örnek/gerçek-kök', folder: 'projects/<hedef>', id: 'binding', generation: 4 };
  await respond(sent(a, settings + 'bagla', { view: 'view-on', root: root.value, folder: folder.value }),
    { view: snapshot('on'), result: { root: binding.root, folder: binding.folder }, token: 'bind' });
  assert.match(preview.text(), /gerçek-kök.*projects\/<hedef>/s);
  button(preview, 'Değişikliği onayla').click();
  await respond(sent(a, settings + 'bagla', { token: 'bind' }), snapshot('on', { bindings: [binding] }));

  button(form, 'Ayırmayı önizle').click();
  await respond(sent(a, settings + 'ayir', { view: 'view-on', id: 'binding', generation: 4 }),
    { view: snapshot('on', { bindings: [binding] }), result: binding, token: 'unbind' });
  button(preview, 'Değişikliği onayla').click();
  await respond(sent(a, settings + 'ayir', { token: 'unbind' }), { reason: 'expired' }, 410);
  await respond(a.next(settings + 'durum'), snapshot('off'));
  assert.match(form.text(), /Kapalı/);
  assert.equal(preview.all('button').length, 0);
  a.navigate('oneriler');
  await respond(a.next(suggestions), { suggestions: [] });
  assert.equal(a.get('oneri-listesi').all('li').length, 0);

  a.navigate('secici-ayarlar');
  const old = a.next(settings + 'durum');
  a.navigate('arama');
  a.navigate('secici-ayarlar');
  await respond(a.next(settings + 'durum'), snapshot('config_error'));
  await respond(old, snapshot('on'));
  assert.match(form.text(), /Arızalı/);
  assert.equal(form.all('form').length, 0);
  button(form, 'Açık olarak kurtarmayı önizle').click();
  await respond(sent(a, settings + 'kurtar', { view: 'view-config_error', mode: 'on' }),
    { view: snapshot('config_error'), result: { mode: 'on', bindings: [binding] }, token: 'recover' });
  assert.match(preview.text(), /gerçek-kök/);
  button(preview, 'Değişikliği onayla').click();
  await respond(sent(a, settings + 'kurtar', { token: 'recover' }), snapshot('on'));
  assert.equal(a.window.location.hash, '#secici-ayarlar');

  button(form, 'Kapatmayı önizle').click();
  const abandonedPreview = a.next(settings + 'mod');
  a.navigate('arama');
  a.navigate('secici-ayarlar');
  await respond(a.next(settings + 'durum'), snapshot('on'));
  await respond(abandonedPreview, { view: snapshot('on'), result: { mode: 'off' }, token: 'old' });
  assert.equal(preview.all('button').length, 0);

  const b = tab(true);
  b.navigate('oneriler');
  // Defense in depth even if an unexpected token arrives in a read-only response.
  await respond(b.next(suggestions), { suggestions: [row()] });
  assert.equal(b.get('oneri-listesi').all('button').length, 0);
  assert.equal(b.get('oneri-listesi').all('textarea').length, 0);
  b.navigate('secici-ayarlar');
  await respond(b.next(settings + 'durum'), snapshot('on', { bindings: [binding] }));
  assert.match(b.get('secici-icerik').text(), /gerçek-kök/);
  assert.equal(b.get('secici-icerik').all('button').length, 0);
  assert.equal(b.get('secici-icerik').all('form').length, 0);
  assert.ok(b.requests.every(request => request.options.method === 'GET'));
}

async function settingsFocus() {
  const binding = { root: '/sample', folder: 'Yeni bağ', id: 'binding', generation: 3 };
  const current = snapshot('on', { view: 'new', bindings_generation: 3, bindings: [binding] });
  for (const interruption of ['navigate', 'logout', null]) {
    const a = tab();
    a.navigate('secici-ayarlar');
    await respond(a.next(settings + 'durum'), snapshot('on'));
    const form = a.get('secici-icerik');
    const preview = a.get('secici-onizleme');
    button(form, 'Kapatmayı önizle').click();
    await respond(sent(a, settings + 'mod', { view: 'view-on', mode: 'off' }),
      { view: snapshot('on'), result: { mode: 'off' }, token: 'disable' });
    const confirm = button(preview, 'Değişikliği onayla');
    confirm.focus();
    confirm.click();
    assert.ok(!preview.contains(confirm));
    await respond(sent(a, settings + 'mod', { token: 'disable' }), { reason: 'conflict' }, 409);
    const refresh = a.next(settings + 'durum');
    assert.equal(a.requests.at(-1).options.method, 'GET');

    if (interruption) {
      if (interruption === 'navigate') {
        a.navigate('oneriler');
        await respond(a.next(suggestions), { suggestions: [] });
      } else {
        a.window.keydown();
        await respond(a.next('/api/etkinlik'), {}, 401);
        assert.equal(a.window.location.redirect, '/');
        a.get('kapat').focus();
      }
      const before = a.document.activeElement;
      await respond(refresh, current);
      assert.equal(a.document.activeElement, before, 'Late refresh stole focus after ' + interruption);
      assert.equal(form.children.length, 0);
      continue;
    }

    await respond(refresh, current);
    assert.equal(a.requests.length, 4, 'Rejected confirmation must not be retried');
    assert.match(a.get('secici-durum').text(), /Görünüm değişti/);
    assert.equal(form.hidden, false);
    assert.match(form.text(), /Yeni bağ/);
    button(form, 'Kapatmayı önizle');
    const active = a.document.activeElement;
    assert.ok(active === a.get('secici-baslik'), 'Rejected confirmation must refocus the settings heading');
    assert.ok([a.get('secici-baslik'), a.get('secici-durum'), form].some(root => root.contains(active)),
      'Focus must be in the current settings view after a rejected confirmation');
  }
}

const cases = { actions, timeout, transport, settingsFocus };
cases[process.argv[2]]().catch(error => { console.error(error); process.exitCode = 1; });
