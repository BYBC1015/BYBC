(() => {
  const byId = id => document.getElementById('ic-' + id);
  const chat = byId('chat');
  if (!chat) return;
  const standalone = chat.hasAttribute('data-standalone');
  const isOpen = () => standalone || chat.open;
  const settings = byId('settings'), input = byId('text'), feed = byId('feed');
  const defaultModel = byId('default'), defaultEffort = byId('default-effort');
  const picker = byId('picker'), modelButton = byId('model'), modelChoice = byId('choice');
  const effortNames = {low:'Low', medium:'Medium', high:'High', xhigh:'Extra High', max:'Max'};
  const storageKey = 'hub.instant.v1.' + chat.dataset.user + '.' + chat.dataset.api;
  let memory = {};
  try { memory = JSON.parse(sessionStorage.getItem(storageKey) || '{}') || {}; } catch {}
  let room = memory.room || '', pending = memory.pending || null, sending = false;
  let options, choice, effort, loaded = false, revision = 0, pollTimer, pollDelay = 430;
  let current = new Map();
  if (input.value) remember();
  else input.value = memory.draft || '';

  function remember() {
    memory.room = room;
    memory.pending = pending;
    memory.draft = input.value;
    try { sessionStorage.setItem(storageKey, JSON.stringify(memory)); } catch {}
  }
  function id() {
    return Array.from(crypto.getRandomValues(new Uint8Array(16)), value => value.toString(16).padStart(2,'0')).join('');
  }
  function note(element, message) {
    element.textContent = message || '';
    element.hidden = !message;
  }
  async function api(path, method = 'GET', data, refresh = true) {
    const init = {method, credentials:'same-origin', cache:'no-store', headers:{Accept:'application/json'}};
    if (data) {
      init.headers['Content-Type'] = 'application/json';
      init.headers['X-CSRF-Token'] = chat.dataset.csrf;
      init.body = JSON.stringify(data);
    }
    const controller = new AbortController();
    const timeout = setTimeout(() => controller.abort(), 12000);
    try {
      const response = await fetch(chat.dataset.api + path, {...init, signal:controller.signal});
      if (response.redirected || response.status === 401) throw Object.assign(new Error('登录已过期，请重新登录 Hub。'), {status:401});
      const body = await response.json();
      if (body.viewer !== undefined && String(body.viewer) !== chat.dataset.user) {
        throw Object.assign(new Error('Hub 登录账号已切换，请重新打开页面。'), {status:401});
      }
      if (body.csrf && body.viewer !== undefined) chat.dataset.csrf = body.csrf;
      if (refresh && data && response.status === 403 && body.detail === 'invalid csrf token') {
        await api('/preferences');
        return api(path, method, data, false);
      }
      if (!response.ok) throw Object.assign(new Error(typeof body.detail === 'string' ? body.detail : '请求失败，请稍后再试。'), {status:response.status});
      return body;
    } catch (error) {
      if (error.status) throw error;
      throw new Error('暂时无法连接 Hub。');
    } finally { clearTimeout(timeout); }
  }
  function choiceLabel(item) {
    const status = !item.ready ? '（待配置）' : item.via_device && !item.device_online ? '（电脑离线）' : '';
    return (item.provider === 'openai' ? 'OpenAI · ' : '') + item.label + status;
  }
  function models(select, value) {
    select.replaceChildren(...options.choices.map(item => new Option(choiceLabel(item), item.id)));
    select.value = value;
  }
  function effortSelect(select, label, selection, strength) {
    const visible = options.choices.find(item => item.id === selection)?.provider === 'openai';
    label.hidden = select.hidden = !visible;
    select.replaceChildren(...Object.entries(effortNames).map(([value, title]) => new Option(title, value)));
    select.value = strength || 'medium';
  }
  function controls() {
    const item = options?.choices.find(entry => entry.id === choice);
    modelButton.textContent = item ? item.label + (item.provider === 'openai' ? ' ' + effortNames[effort] : '') + ' ▾' : '当前模型 ▾';
    modelButton.disabled = !item;
    byId('send').disabled = !loaded || !item || sending || !!pending || !input.value.trim();
  }
  function applyOptions(data, useDefault = false) {
    options = data;
    const preset = data.default_choice + '/' + data.default_effort;
    if (useDefault || memory.preset !== preset) delete memory.selection;
    memory.preset = preset;
    const selected = memory.selection || {};
    choice = data.choices.some(item => item.id === selected.choice) ? selected.choice : data.default_choice;
    effort = effortNames[selected.effort] ? selected.effort : data.default_effort;
    renderPicker();
    controls();
    remember();
  }
  function closePicker() {
    picker.hidden = true;
    modelButton.setAttribute('aria-expanded', 'false');
  }
  function fitViewport() {
    const viewport = window.visualViewport;
    if (!viewport || Math.abs(viewport.scale - 1) > .02 || (!isOpen() && !settings.open)) return;
    const height = Math.min(viewport.height, document.documentElement.clientHeight || innerHeight);
    for (const dialog of [chat,settings]) {
      dialog.style.setProperty('--ic-height', Math.round(height) + 'px');
      dialog.style.setProperty('--ic-top', Math.round(viewport.offsetTop) + 'px');
    }
  }
  window.visualViewport?.addEventListener('resize', fitViewport, {passive:true});
  window.visualViewport?.addEventListener('scroll', fitViewport, {passive:true});
  window.addEventListener('resize', fitViewport, {passive:true});
  modelButton.addEventListener('click', () => {
    if (!picker.hidden) return closePicker();
    picker.hidden = false;
    modelButton.setAttribute('aria-expanded','true');
    modelChoice.querySelector('[aria-pressed=true]')?.focus();
  });
  chat.addEventListener('click', event => {
    if (!picker.hidden && !picker.contains(event.target) && !modelButton.contains(event.target)) closePicker();
  });
  chat.addEventListener('cancel', event => {
    if (!picker.hidden) { event.preventDefault(); closePicker(); modelButton.focus(); }
  });
  byId('picked').addEventListener('click', () => { closePicker(); input.focus(); });
  function choiceButton(value, label, selected, field) {
    const button = document.createElement('button');
    button.type = 'button';
    button.textContent = label;
    button.dataset[field] = value;
    button.setAttribute('aria-pressed', String(value === selected));
    return button;
  }
  function renderPicker() {
    modelChoice.replaceChildren(...options.choices.map(item => choiceButton(item.id, choiceLabel(item), choice, 'choice')));
    const strengths = byId('effort');
    strengths.hidden = byId('effort-label').hidden = options.choices.find(item => item.id === choice)?.provider !== 'openai';
    strengths.replaceChildren(...Object.entries(effortNames).map(([value, label]) => choiceButton(value, label, effort, 'effort')));
  }
  picker.addEventListener('click', event => {
    const button = event.target.closest('button[data-choice],button[data-effort]');
    if (!button) return;
    if (button.dataset.choice) choice = button.dataset.choice;
    if (button.dataset.effort) effort = button.dataset.effort;
    memory.selection = {choice, effort};
    renderPicker();
    controls();
    remember();
    closePicker();
    input.focus();
  });

  function draw(turn, follow = false) {
    const atBottom = feed.scrollHeight - feed.clientHeight - feed.scrollTop < 68;
    let element = current.get(turn.request_key);
    if (!element) {
      element = document.createElement('article');
      element.className = 'ic-turn';
      for (const [tag, name] of [['p','ic-question'],['span','ic-by'],['div','ic-answer'],['small','ic-message-note']]) {
        const child = document.createElement(tag);
        child.className = name;
        element.append(child);
      }
      byId('turns').append(element);
      current.set(turn.request_key, element);
    }
    const [question, author, answer, state] = element.children;
    question.textContent = turn.question;
    author.textContent = (options?.choices.find(item => item.id === turn.choice)?.label || turn.model) + (turn.effort ? ' · ' + (effortNames[turn.effort] || turn.effort) : '');
    if (turn.state === 'done' && window.CodexMarkdown && !answer.dataset.formatted) {
      answer.replaceChildren(window.CodexMarkdown.renderMarkdown(turn.answer));
      answer.dataset.formatted = 'true';
    } else if (!answer.dataset.formatted && answer.textContent !== turn.answer) {
      answer.textContent = turn.answer || '';
    }
    note(state, turn.error || (turn.state === 'running' ? '正在回复…' : ''));
    byId('empty').hidden = true;
    if (atBottom || follow) feed.scrollTop = feed.scrollHeight;
  }
  function accept(turn) {
    if (turn.room !== room) return;
    const original = pending;
    pending = turn.state === 'running' ? {request_key:turn.request_key, room} : null;
    if (original?.text && input.value === original.text) input.value = '';
    byId('recover').hidden = true;
    note(byId('status'), '');
    draw(turn);
    remember();
    controls();
    pollDelay = 430;
    schedule();
  }
  function schedule() {
    clearTimeout(pollTimer);
    if (isOpen() && !document.hidden && pending && !sending) pollTimer = setTimeout(poll, pollDelay);
  }
  async function poll() {
    const target = pending;
    if (!target || !isOpen() || document.hidden) return;
    try {
      const data = await api('/turns/' + encodeURIComponent(target.request_key));
      if (pending?.request_key === target.request_key) accept(data.turn);
    } catch (error) {
      if (pending?.request_key !== target.request_key) return;
      if (error.status === 404) {
        // A lost POST response may race this GET. The next explicit send reuses its original request key.
        if (target.text) { memory.retry = target; if (!input.value) input.value = target.text; }
        pending = null;
        remember();
        controls();
        note(byId('status'), '没有查到已发送的消息，可再次点击发送。');
        return;
      }
      note(byId('status'), error.status === 401 ? error.message : error.message + ' 正在恢复消息。');
      pollDelay = Math.min(8000, pollDelay * 2);
      if (error.status !== 401) schedule();
    }
  }
  async function loadChat() {
    const serial = ++revision;
    byId('recover').hidden = true;
    try {
      const data = await api(room ? '?room=' + encodeURIComponent(room) : '');
      if (serial !== revision) return;
      room = data.room || room || id();
      applyOptions(data);
      const active = data.turns.find(turn => turn.state === 'running');
      const receipt = pending && data.turns.find(turn => turn.request_key === pending.request_key);
      for (const turn of data.turns) draw(turn);
      if (receipt) accept(receipt);
      else if (active && !pending) pending = {room, request_key:active.request_key};
      loaded = true;
      note(byId('status'), '');
      remember();
      controls();
      schedule();
    } catch (error) {
      if (serial !== revision) return;
      note(byId('status'), error.message);
      byId('recover').hidden = false;
    }
  }
  document.querySelectorAll('[data-ic-open]').forEach(button => button.addEventListener('click', event => {
    event.preventDefault();
    chat.showModal();
    fitViewport();
    closePicker();
    input.focus({preventScroll:true});
    loadChat();
  }));
  byId('close')?.addEventListener('click', () => chat.close());
  chat.addEventListener('close', () => { closePicker(); clearTimeout(pollTimer); remember(); });
  byId('recover').addEventListener('click', loadChat);
  document.addEventListener('visibilitychange', () => { if (!document.hidden && isOpen()) schedule(); });
  window.addEventListener('pagehide', () => { if (isOpen()) remember(); });
  window.addEventListener('pageshow', event => { if (event.persisted && isOpen()) loadChat(); });
  input.addEventListener('input', () => { controls(); remember(); });
  input.addEventListener('keydown', event => {
    if (event.key === 'Enter' && !event.shiftKey && !event.isComposing && event.keyCode !== 229 && !matchMedia('(pointer: coarse)').matches) {
      event.preventDefault();
      if (!byId('send').disabled) byId('compose').requestSubmit();
    }
  });
  byId('compose').addEventListener('submit', async event => {
    event.preventDefault();
    if (byId('send').disabled) return;
    if (!options.choices.find(item => item.id === choice)?.ready) {
      note(byId('status'), '此 API 需要密钥，请打开预设配置，或切换模型。');
      return;
    }
    const text = input.value.trim();
    const previous = memory.retry;
    const selectedEffort = options.choices.find(item => item.id === choice).provider === 'openai' ? effort : '';
    const requestKey = previous?.room === room && previous.text === text && previous.choice === choice && previous.effort === selectedEffort
      ? previous.request_key : id();
    pending = {room, request_key:requestKey, choice, effort:selectedEffort, text};
    delete memory.retry;
    sending = true;
    remember();
    controls();
    note(byId('status'), '正在发送…');
    try {
      const result = await api('/turns','POST',pending);
      if (input.value.trim() === text) input.value = '';
      accept(result.turn);
      feed.scrollTop = feed.scrollHeight;
    } catch (error) {
      note(byId('status'), error.message);
      // On ambiguous failures only look up the receipt. Never replay a paid request in the background.
      if (error.status && error.status < 500) {
        pending = null;
        if (error.status === 409) await loadChat();
      }
    } finally { sending = false; remember(); controls(); schedule(); }
  });

  function prefFields() {
    const item = options.choices.find(entry => entry.id === defaultModel.value);
    effortSelect(defaultEffort, byId('default-effort-label'), item.id, defaultEffort.value || options.default_effort);
    byId('key').value = '';
    byId('clear').checked = false;
    byId('clear-label').hidden = item.key_source !== 'personal';
    byId('key-label').textContent = (item.provider === 'openai' ? 'OpenAI' : 'DeepSeek') + ' 个人 API 密钥';
    byId('key-status').textContent = ({hub:'当前使用 Hub 已配置的密钥。', personal:'当前使用你的个人密钥。'})[item.key_source] || '这个 API 需要先保存密钥才能发送。';
    if (item.via_device) byId('key-status').textContent += ' OpenAI 由绑定的私人电脑使用此密钥连接，电脑当前' + (item.device_online ? '在线。' : '离线。');
  }
  document.querySelectorAll('[data-ic-settings]').forEach(button => button.addEventListener('click', async () => {
    closePicker();
    settings.showModal();
    fitViewport();
    byId('save').disabled = true;
    byId('key').value = '';
    note(byId('prefs-status'), '正在读取预设…');
    try {
      const data = await api('/preferences');
      if (!settings.open) return;
      applyOptions(data);
      models(defaultModel, data.default_choice);
      prefFields();
      defaultEffort.value = data.default_effort;
      byId('save').disabled = false;
      note(byId('prefs-status'), '');
    } catch (error) { note(byId('prefs-status'), error.message); }
  }));
  defaultModel.addEventListener('change', prefFields);
  byId('settings-close').addEventListener('click', () => settings.close());
  settings.addEventListener('close', () => { byId('key').value = ''; });
  byId('prefs').addEventListener('submit', async event => {
    event.preventDefault();
    if (byId('save').disabled) return;
    byId('save').disabled = true;
    try {
      const data = await api('/preferences', 'PUT', {choice:defaultModel.value, effort:defaultEffort.value,
        api_key:byId('key').value.trim(), clear_key:byId('clear').checked});
      applyOptions(data, true);
      settings.close();
      if (isOpen()) { note(byId('status'), '预设已保存。'); input.focus(); }
    } catch (error) { note(byId('prefs-status'), error.message); }
    finally { byId('save').disabled = false; }
  });
  controls();
  if (standalone) { fitViewport(); loadChat(); }
})();
