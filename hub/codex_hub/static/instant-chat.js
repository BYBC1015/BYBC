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
  const phoneScope = 'hub.phone.' + chat.dataset.api.replace(/api\/instant-chat$/, '');
  let memory = {};
  try {
    memory = JSON.parse(sessionStorage.getItem(storageKey) || (standalone && localStorage.getItem(storageKey)) || '{}') || {};
  } catch {}
  if (typeof memory !== 'object' || Array.isArray(memory)) memory = {};
  const validRoom = value => typeof value === 'string' && /^[a-zA-Z0-9_-]{12,80}$/.test(value);
  if (!memory.rooms || typeof memory.rooms !== 'object' || Array.isArray(memory.rooms)) memory.rooms = {};
  let lastSaved = JSON.stringify(memory);
  let editedSinceOpen = Boolean(input.value && input.value !== memory.draft);
  let room = validRoom(memory.room) ? memory.room : '', pending = memory.pending || null, sending = false;
  let attachments = Array.isArray(memory.attachments) ? memory.attachments.slice(0,4).filter(item =>
    item && /^[a-zA-Z0-9_-]{12,80}$/.test(item.id)).map(item => ({...item, state:'checking'})) : [];
  let options, choice, effort, loaded = false, revision = 0, pollTimer, pollDelay = 430;
  let loading = false, recoveryTimer, recoveryDelay = 2000, needsLogin = false;
  let current = new Map();
  const history = byId('history'), roomFiles = new Map(), submissions = new Map();
  const attachmentOperations = new WeakMap();
  const lateReceipts = new Map(), lateReceiptDelay = 15000, lateReceiptLimit = 20;
  let lateTimer, lateFlight;
  let knownRooms = new Map(), historySerial = 0, historyCursor = null, historyLoading = false;
  let deleteConfirm = '', deleting = '', historyRetry, historyDelay = 2000, polling = null;
  if (input.value) remember();
  else input.value = memory.draft || '';

  function remember() {
    memory.room = room;
    memory.pending = pending;
    memory.draft = input.value;
    memory.attachments = attachments.map(({id,name,size,kind,state}) => ({id,name,size,kind,state}));
    if (validRoom(room)) {
      memory.rooms[room] = {draft:memory.draft,attachments:memory.attachments,pending,retry:memory.retry,
        selection:memory.selection,title:memory.title || '',updated:Date.now(),count:current.size};
      // Keep unsent work, and bound the cache of completed conversations. The full history stays on the server.
      Object.entries(memory.rooms).sort((a,b)=>(b[1]?.updated || 0)-(a[1]?.updated || 0)).forEach(([key,value],index) => {
        if (key !== room && index >= 100 && !value?.draft && !value?.attachments?.length && !value?.pending && !value?.retry) delete memory.rooms[key];
      });
    }
    const saved = JSON.stringify(memory);
    try {
      sessionStorage.setItem(storageKey, saved);
      if (standalone) sessionStorage.setItem(phoneScope + '.viewer', chat.dataset.user);
      if (standalone && saved !== lastSaved) localStorage.setItem(storageKey, saved);
      lastSaved = saved;
    } catch {}
  }
  function restoreOfflineDraft() {
    if (!standalone) return;
    try {
      sessionStorage.setItem(phoneScope + '.viewer', chat.dataset.user);
      const key = phoneScope + '.scratch', durable = key + '.' + chat.dataset.user;
      const raw = sessionStorage.getItem(key) || localStorage.getItem(durable);
      if (!raw) return;
      const scratch = JSON.parse(raw);
      if ((scratch.user && scratch.user !== chat.dataset.user) || typeof scratch.text !== 'string') return;
      if (scratch.room && scratch.room !== room) return;
      const apply = () => {
        input.value = scratch.text.slice(0, input.maxLength);
        sessionStorage.removeItem(key);
        if (localStorage.getItem(durable) === raw) localStorage.removeItem(durable);
        remember(); controls();
      };
      const sameRoom = scratch.room === room || (!scratch.room && Object.keys(memory.rooms).length <= 1);
      if (sameRoom && scratch.user === chat.dataset.user && !editedSinceOpen && (input.value === scratch.base || input.value === scratch.text)) apply();
      else if (!byId('offline-draft') && scratch.text) {
        const take = document.createElement('button');
        take.id = 'ic-offline-draft'; take.type = 'button'; take.className = 'ic-quiet';
        take.textContent = '使用本页的离线草稿';
        take.onclick = () => { apply(); take.remove(); input.focus(); };
        byId('recover').after(take);
      }
    } catch {}
  }
  function id() {
    return Array.from(crypto.getRandomValues(new Uint8Array(16)), value => value.toString(16).padStart(2,'0')).join('');
  }
  function note(element, message) {
    element.textContent = message || '';
    element.hidden = !message;
  }
  async function api(path, method = 'GET', data, refresh = true, attempt = 0, signal) {
    const init = {method, credentials:'same-origin', cache:'no-store', headers:{Accept:'application/json'}};
    if (data) {
      init.headers['X-CSRF-Token'] = chat.dataset.csrf;
      if (data instanceof File) {
        init.headers['Content-Type'] = 'application/octet-stream';
        init.headers['X-File-Name'] = encodeURIComponent(data.name);
        init.body = data;
      } else {
        init.headers['Content-Type'] = 'application/json';
        init.body = JSON.stringify(data);
      }
    }
    const controller = new AbortController();
    const abort = () => controller.abort();
    signal?.addEventListener('abort', abort, {once:true});
    if (signal?.aborted) abort();
    const timeout = setTimeout(() => controller.abort(), data instanceof File ? 180000 : method === 'GET' ? 25000 : 45000);
    try {
      const response = await fetch(chat.dataset.api + path, {...init, redirect:'error', signal:controller.signal});
      if (!(response.headers.get('Content-Type') || '').toLowerCase().startsWith('application/json')) {
        throw Object.assign(new Error('连接暂时不可用。'),response.status >= 500 ? {status:response.status} : {});
      }
      const body = await response.json();
      if (response.status === 401) throw Object.assign(new Error('登录已过期，请重新登录 Hub。'), {status:401});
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
      clearTimeout(timeout);
      const retryable = !error.status || [408,502,503,504].includes(error.status);
      // Only repeat reads. A message POST may already have started a paid request.
      if (method === 'GET' && retryable && attempt < 1 && navigator.onLine !== false) {
        await new Promise(resolve => setTimeout(resolve,800));
        return api(path,method,data,refresh,attempt+1);
      }
      if (error.status) throw Object.assign(error,{retryable});
      throw Object.assign(new Error(controller.signal.aborted ? '连接较慢，读取结果超时。' : '暂时无法连接 Hub。'),{retryable:true});
    } finally { clearTimeout(timeout); signal?.removeEventListener('abort', abort); }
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
    byId('send').disabled = !loaded || !item || sending || !!pending || (!input.value.trim() && !attachments.length)
      || attachments.some(file => file.state !== 'ready');
    byId('attach').disabled = byId('files').disabled = sending || !!pending || attachments.length >= 4;
    byId('new').disabled = byId('history-open').disabled = !validRoom(room);
  }
  function switchRoom(next, fresh = false, discard = false) {
    if (!validRoom(next) || (!discard && !validRoom(room))) return;
    if (next === room) { history.close(); input.focus(); return; }
    if (!discard) remember();
    if (!discard && validRoom(room)) {
      // Bind drafts written by older offline shells before leaving their conversation.
      if (standalone) for (const [storage,key] of [[sessionStorage,phoneScope+'.scratch'],[localStorage,phoneScope+'.scratch.'+chat.dataset.user]]) {
        try {
          const scratch = JSON.parse(storage.getItem(key) || 'null');
          if (scratch && !scratch.room && scratch.user === chat.dataset.user) storage.setItem(key,JSON.stringify({...scratch,room}));
        } catch {}
      }
      for (const item of attachments) if (item.state === 'ready') {
        if (item.preview) URL.revokeObjectURL(item.preview);
        delete item.preview; delete item.file;
      }
      roomFiles.set(room, attachments);
    }
    const saved = memory.rooms[next] || {};
    stopLateReceipts();
    ++revision; loading = false; loaded = false;
    sending = submissions.has(next);
    clearTimeout(pollTimer); clearTimeout(recoveryTimer);
    room = next; pending = saved.pending || null; memory.retry = saved.retry;
    if (!fresh) memory.selection = saved.selection;
    memory.title = saved.title || '';
    input.value = saved.draft || ''; editedSinceOpen = true;
    attachments = roomFiles.get(next) || (Array.isArray(saved.attachments) ? saved.attachments : [])
      .filter(item => item && validRoom(item.id)).slice(0,4).map(item => ({...item,state:'checking'}));
    current = new Map(); byId('turns').replaceChildren(); byId('empty').hidden = false;
    byId('offline-draft')?.remove(); feed.scrollTop = 0;
    closePicker(); history.close();
    note(byId('status'), '');
    if (options) applyOptions(options);
    renderAttachments(); remember(); controls();
    input.focus({preventScroll:true}); loadChat();
  }
  function forgetRoom(key, broadcast = false) {
    if (!validRoom(key)) return;
    for (const [request, receipt] of lateReceipts) if (receipt.room === key) lateReceipts.delete(request);
    const files = key === room ? attachments : roomFiles.get(key) || [];
    for (const item of files) if (item.preview) URL.revokeObjectURL(item.preview);
    delete memory.rooms[key]; roomFiles.delete(key); knownRooms.delete(key);
    for (const [storage,name] of [[sessionStorage,phoneScope+'.scratch'],[localStorage,phoneScope+'.scratch.'+chat.dataset.user]]) {
      try {
        const draft = JSON.parse(storage.getItem(name) || 'null');
        if (draft?.room === key && draft.user === chat.dataset.user) storage.removeItem(name);
      } catch {}
    }
    if (room === key) switchRoom(id(),true,true);
    remember();
    if (broadcast) try { localStorage.setItem(storageKey+'.deleted',JSON.stringify({room:key,at:Date.now()})); } catch {}
  }
  window.addEventListener('storage', event => {
    if (event.key !== storageKey+'.deleted' || !event.newValue) return;
    try { forgetRoom(JSON.parse(event.newValue).room); if (history.open) renderRooms(); } catch {}
  });
  async function deleteRoom(key) {
    if (deleting) return;
    deleting = key; ++historySerial; clearTimeout(historyRetry); renderRooms();
    note(byId('history-status'),'正在删除对话…');
    try {
      await api('/rooms/'+encodeURIComponent(key),'DELETE',{});
      forgetRoom(key,true); deleteConfirm = '';
      note(byId('history-status'),'对话已删除。');
    } catch (error) {
      let deleted = false;
      if (error.retryable) try {
        const receipt = await api('/rooms?known='+encodeURIComponent(key));
        deleted = receipt.deleted_rooms?.includes(key);
      } catch {}
      if (deleted) { forgetRoom(key,true); deleteConfirm = ''; note(byId('history-status'),'对话已删除。'); }
      else note(byId('history-status'),error.message + (error.retryable ? ' 删除结果尚未确认，可重试删除。' : ''));
    } finally {
      deleting = ''; historyLoading = false; byId('history-more').disabled = false; renderRooms();
    }
  }
  byId('new').addEventListener('click', () => {
    if (loaded && !current.size && !input.value && !attachments.length && !pending) { input.focus(); return; }
    switchRoom(id(), true);
  });
  function renderRooms() {
    const entries = new Map(knownRooms);
    for (const [key, saved] of Object.entries(memory.rooms)) {
      if (!validRoom(key) || !saved || typeof saved !== 'object') continue;
      if (!entries.has(key) && (saved.count || saved.draft || saved.attachments?.length || saved.pending)) {
        entries.set(key, {room:key,title:saved.title || saved.draft?.trim().slice(0,60) || '新对话',updated_at:new Date(Number.isFinite(saved.updated) ? saved.updated : 0).toISOString()});
      }
    }
    byId('rooms').replaceChildren(...Array.from(entries.values()).sort((a,b)=>Date.parse(b.updated_at)-Date.parse(a.updated_at)).map(item => {
      const saved = memory.rooms[item.room];
      const row = document.createElement('div'); row.className = 'ic-room-row';
      const button = document.createElement('button'); button.type = 'button'; button.className = 'ic-room';
      button.disabled = !!deleting;
      button.dataset.room = item.room; button.setAttribute('aria-current',String(item.room === room));
      const title = document.createElement('strong'); title.textContent = item.title;
      const detail = document.createElement('small');
      const draft = saved?.draft || saved?.attachments?.length;
      const date = new Date(item.updated_at);
      detail.textContent = [item.room === room ? '当前对话' : '',draft ? '有草稿' : '',
        (typeof item.running === 'boolean' ? item.running : saved?.pending) ? '回复中' : '',Number.isNaN(date.valueOf()) ? '' : date.toLocaleDateString()].filter(Boolean).join(' · ');
      button.append(title,detail); button.onclick = () => switchRoom(item.room);
      const remove = document.createElement('button'); remove.type = 'button'; remove.className = 'ic-quiet ic-delete';
      remove.textContent = '删除'; remove.setAttribute('aria-label','删除对话：'+item.title);
      const executing = item.can_delete === false || (item.can_delete === undefined && item.running === true);
      remove.disabled = !!deleting || executing;
      remove.title = executing ? '回复结束后可删除' : '删除这段对话';
      remove.onclick = () => { deleteConfirm = item.room; renderRooms(); byId('rooms').querySelector('.ic-delete-confirm')?.focus(); };
      row.append(button,remove);
      if (deleteConfirm === item.room) {
        const confirm = document.createElement('div'); confirm.className = 'ic-delete-prompt';
        const text = document.createElement('span'); text.textContent = '删除此对话的消息和草稿？无法撤销。';
        const cancel = document.createElement('button'); cancel.type = 'button'; cancel.className = 'ic-quiet'; cancel.textContent = '取消';
        cancel.disabled = !!deleting; cancel.onclick = () => { deleteConfirm = ''; renderRooms(); };
        const yes = document.createElement('button'); yes.type = 'button'; yes.className = 'ic-quiet ic-delete-confirm';
        yes.textContent = deleting ? '正在删除…' : '确认删除'; yes.disabled = !!deleting; yes.onclick = () => deleteRoom(item.room);
        confirm.append(text,cancel,yes); row.append(confirm);
      }
      return row;
    }));
    return entries.size;
  }
  async function loadRooms(more = false) {
    if (deleting) return;
    clearTimeout(historyRetry);
    const serial = ++historySerial;
    historyLoading = true; byId('history-more').disabled = true;
    if (!more) { knownRooms = new Map(); historyCursor = null; }
    renderRooms(); note(byId('history-status'), '正在读取对话…');
    try {
      const cached = Object.keys(memory.rooms).filter(validRoom), groups = [];
      for (let index=0; index<cached.length; index+=80) groups.push(cached.slice(index,index+80));
      if (!groups.length) groups.push([]);
      let data;
      for (const group of groups) {
        const params = new URLSearchParams();
        if (more && historyCursor) params.set('before',historyCursor);
        if (group.length) params.set('known',group.join(','));
        const result = await api('/rooms' + (params.size ? '?'+params : ''));
        if (serial !== historySerial || !history.open) return;
        for (const key of result.deleted_rooms || []) forgetRoom(key);
        data ||= result;
      }
      if (serial !== historySerial || !history.open) return;
      for (const item of data.rooms) if (validRoom(item.room)) knownRooms.set(item.room,item);
      historyCursor = data.next_before;
      historyDelay = 2000;
      byId('history-more').hidden = !historyCursor;
      note(byId('history-status'), renderRooms() ? '' : '还没有历史对话。');
    } catch (error) {
      if (serial !== historySerial || !history.open) return;
      note(byId('history-status'),error.message + ' 已保留本机草稿。');
      byId('history-more').hidden = false; byId('history-more').textContent = '重新读取';
      if (error.retryable) {
        historyRetry = setTimeout(() => { if (history.open) loadRooms(more); },historyDelay);
        historyDelay = Math.min(historyDelay*2,30000);
      }
    } finally {
      if (serial === historySerial) { historyLoading = false; byId('history-more').disabled = false; }
    }
  }
  byId('history-open').addEventListener('click', () => {
    deleteConfirm = ''; remember(); closePicker(); history.showModal(); fitViewport();
    byId('history-more').textContent = '加载更多'; byId('history-more').hidden = true; loadRooms();
  });
  byId('history-close').addEventListener('click', () => history.close());
  history.addEventListener('close', () => { ++historySerial; historyLoading = false; clearTimeout(historyRetry); });
  byId('history-more').addEventListener('click', () => { if (!historyLoading) loadRooms(!!historyCursor); });
  const attachmentUrl = (item, download = false) => chat.dataset.api + '/attachments/' + encodeURIComponent(item.id)
    + '/content' + (download ? '?download=true' : '');
  function renderAttachments() {
    const list = byId('attachments');
    list.hidden = !attachments.length;
    list.replaceChildren(...attachments.map(item => {
      const card = document.createElement('div'); card.className = 'ic-attachment';
      if (item.preview || (item.kind === 'image' && item.state === 'ready')) {
        const image = document.createElement('img');
        image.src = item.preview || attachmentUrl(item); image.alt = item.name; card.append(image);
      }
      const info = document.createElement('div'); info.className = 'ic-file-info';
      const name = document.createElement('strong'); name.textContent = item.name; name.title = item.name;
      const status = document.createElement('small');
      status.textContent = item.state === 'ready' ? (item.size / 1024).toFixed(0) + ' KB · 已添加'
        : item.state === 'uploading' ? '正在上传…' : item.state === 'checking' ? '正在恢复附件…' : item.error || '上传失败';
      if (item.state === 'error') status.className = 'ic-file-error';
      info.append(name,status);
      if (item.state === 'error') {
        const retry = document.createElement('button'); retry.type = 'button'; retry.className = 'ic-quiet ic-file-retry';
        retry.textContent = item.file ? '重试上传' : '重新检查'; retry.onclick = () => item.file ? upload(item) : recoverAttachment(item);
        info.append(retry);
      }
      const remove = document.createElement('button'); remove.type = 'button'; remove.className = 'ic-quiet';
      remove.textContent = '×'; remove.setAttribute('aria-label','移除 ' + item.name);
      remove.disabled = sending || !!pending;
      remove.onclick = () => {
        attachments = attachments.filter(file => file !== item);
        if (item.preview) URL.revokeObjectURL(item.preview);
        changedAttachments();
      };
      card.append(info,remove); return card;
    }));
  }
  const filesIn = target => target === room ? attachments : roomFiles.get(target) || [];
  function changedAttachments(target = room) {
    if (target === room) { renderAttachments(); controls(); }
    else if (memory.rooms[target]) memory.rooms[target].attachments = filesIn(target)
      .map(({id,name,size,kind,state}) => ({id,name,size,kind,state}));
    remember();
  }
  async function recoverAttachment(item, target = room) {
    if (!filesIn(target).includes(item)) return;
    const operation = {}; attachmentOperations.set(item, operation);
    item.state = 'checking'; changedAttachments(target);
    try {
      const data = await api('/attachments/' + encodeURIComponent(item.id));
      if (!filesIn(target).includes(item) || attachmentOperations.get(item) !== operation) return;
      Object.assign(item, data.attachment, {state:'ready'});
      item.recoverable = false;
    } catch (error) {
      if (!filesIn(target).includes(item) || attachmentOperations.get(item) !== operation) return;
      item.state = 'error';
      item.recoverable = !!error.retryable;
      item.error = error.status === 404 ? (item.file ? '尚未上传成功，请重试。' : '文件未上传成功，请移除后重新选择。') : error.message;
    }
    changedAttachments(target);
  }
  async function upload(item, target = room) {
    if (!filesIn(target).includes(item)) return;
    const operation = {}; attachmentOperations.set(item, operation);
    item.state = 'uploading'; changedAttachments(target);
    try {
      const data = await api('/attachments/' + encodeURIComponent(item.id), 'POST', item.file);
      if (!filesIn(target).includes(item) || attachmentOperations.get(item) !== operation) return;
      Object.assign(item, data.attachment, {state:'ready'});
    } catch (error) {
      if (!filesIn(target).includes(item) || attachmentOperations.get(item) !== operation) return;
      if (!error.status || error.status >= 500 || error.status === 408) {
        // Check a possibly lost receipt before offering an explicit retry with the same upload ID.
        await recoverAttachment(item,target); return;
      }
      item.state = 'error'; item.error = error.message;
    }
    changedAttachments(target);
  }
  function addFiles(files) {
    if (sending || pending) { note(byId('status'), '请等待本次消息发送结束，再添加附件。'); return; }
    for (const file of files) {
      if (attachments.length >= 4) { note(byId('status'), '每条消息最多添加 4 个附件。'); break; }
      if (!file.size || file.size > 20 * 1024 * 1024) { note(byId('status'), '文件不能为空，单个文件请控制在 20 MB 以内。'); continue; }
      const item = {id:id(),name:file.name,size:file.size,kind:file.type.startsWith('image/') ? 'image' : 'file',
        state:'uploading', file, preview:file.type.startsWith('image/') ? URL.createObjectURL(file) : ''};
      attachments.push(item); upload(item);
    }
    changedAttachments();
  }
  byId('attach').addEventListener('click', () => byId('files').click());
  byId('files').addEventListener('change', event => { addFiles(Array.from(event.target.files)); event.target.value = ''; });
  byId('compose').addEventListener('paste', event => {
    const files = Array.from(event.clipboardData?.files || []);
    if (files.length) { event.preventDefault(); addFiles(files); }
  });
  let dragDepth = 0;
  chat.addEventListener('dragover', event => { if (event.dataTransfer?.types.includes('Files')) event.preventDefault(); });
  chat.addEventListener('dragenter', event => {
    if (event.dataTransfer?.types.includes('Files')) { event.preventDefault(); dragDepth++; byId('compose').classList.add('ic-dragging'); }
  });
  chat.addEventListener('dragleave', () => { if (--dragDepth <= 0) { dragDepth = 0; byId('compose').classList.remove('ic-dragging'); } });
  chat.addEventListener('drop', event => {
    if (event.dataTransfer?.files.length) {
      event.preventDefault(); dragDepth = 0; byId('compose').classList.remove('ic-dragging'); addFiles(Array.from(event.dataTransfer.files));
    }
  });
  function applyOptions(data, useDefault = false) {
    options = data;
    const preset = data.default_choice + '/' + data.default_effort;
    if (useDefault || memory.preset !== preset) {
      delete memory.selection;
      // A changed preset applies equally when returning to a cached conversation.
      for (const saved of Object.values(memory.rooms)) if (saved && typeof saved === 'object') delete saved.selection;
    }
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
    if (!viewport || Math.abs(viewport.scale - 1) > .02 || (!isOpen() && !settings.open && !history.open)) return;
    const height = Math.min(viewport.height, document.documentElement.clientHeight || innerHeight);
    for (const dialog of [chat,settings,history]) {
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
    if (!memory.title) memory.title = turn.question.trim().replace(/\s+/g,' ').slice(0,60) || '图片与文件';
    const atBottom = feed.scrollHeight - feed.clientHeight - feed.scrollTop < 68;
    let element = current.get(turn.request_key);
    if (!element) {
      element = document.createElement('article');
      element.className = 'ic-turn';
      for (const [tag, name] of [['p','ic-question'],['div','ic-turn-files'],['span','ic-by'],['div','ic-answer'],['div','ic-output-files'],['small','ic-message-note']]) {
        const child = document.createElement(tag);
        child.className = name;
        element.append(child);
      }
      byId('turns').append(element);
      current.set(turn.request_key, element);
    }
    const [question, files, author, answer, outputs, state] = element.children;
    question.textContent = turn.question;
    question.hidden = !turn.question;
    const signature = JSON.stringify(turn.attachments || []);
    if (files.dataset.signature !== signature) {
      files.dataset.signature = signature;
      files.replaceChildren(...(turn.attachments || []).map(item => {
        const card = document.createElement('div'); card.className = 'ic-turn-file';
        if (item.kind === 'image') {
          const preview = document.createElement('a'); preview.href = attachmentUrl(item); preview.target = '_blank'; preview.rel = 'noopener';
          const image = document.createElement('img'); image.src = attachmentUrl(item); image.alt = item.name; image.loading = 'lazy';
          preview.append(image); card.append(preview);
        }
        const download = document.createElement('a'); download.href = attachmentUrl(item,true); download.download = item.name;
        download.textContent = item.name + ' · 下载'; card.append(download); return card;
      }));
      files.hidden = !(turn.attachments || []).length;
    }
    author.textContent = (options?.choices.find(item => item.id === turn.choice)?.label || turn.model) + (turn.effort ? ' · ' + (effortNames[turn.effort] || turn.effort) : '');
    if (turn.state === 'done' && window.CodexMarkdown && !answer.dataset.formatted) {
      answer.replaceChildren(window.CodexMarkdown.renderMarkdown(turn.answer));
      answer.dataset.formatted = 'true';
    } else if (!answer.dataset.formatted && answer.textContent !== turn.answer) {
      answer.textContent = turn.answer || '';
    }
    const outputSignature = JSON.stringify(turn.outputs || []);
    if (outputs.dataset.signature !== outputSignature) {
      outputs.dataset.signature = outputSignature;
      const previousTop = feed.scrollTop;
      outputs.replaceChildren(...(turn.outputs || []).map(item => {
        const card = document.createElement('div'); card.className = 'ic-output-card';
        const preview = document.createElement('a'); preview.href = attachmentUrl(item); preview.target = '_blank'; preview.rel = 'noopener';
        const image = document.createElement('img'); image.src = attachmentUrl(item); image.alt = '生成图片';
        image.onload = () => { if (atBottom && feed.scrollTop >= previousTop - 4) feed.scrollTop = feed.scrollHeight; };
        preview.append(image); card.append(preview);
        const actions = document.createElement('div'); actions.className = 'ic-output-actions';
        const download = document.createElement('a'); download.href = attachmentUrl(item,true); download.download = item.name;
        download.textContent = '下载原图';
        const edit = document.createElement('button'); edit.type = 'button'; edit.className = 'ic-quiet'; edit.textContent = '继续修改';
        edit.onclick = () => {
          if (pending || sending) { note(byId('status'), '请等本次回复完成，再继续修改。'); return; }
          if (!attachments.some(file => file.id === item.id)) {
            if (attachments.length >= 4) { note(byId('status'), '附件已满，请先移除一个附件。'); return; }
            attachments.push({...item,state:'ready'}); changedAttachments();
          }
          note(byId('status'), '图片已作为修改参考，直接写下要调整的地方即可。'); input.focus();
        };
        actions.append(download,edit); card.append(actions); return card;
      }));
      outputs.hidden = !(turn.outputs || []).length;
    }
    const stages = {queued:'已送达，正在排队；可以继续其他对话。', waiting_device:'已送达，等待连接电脑恢复；任务会保留。',
      reconnecting:'暂未收到新进度，正在等待连接恢复；不会重复生成。',
      thinking:'正在思考…', generating:'正在生成或修改图片…', saving:'图片已生成，正在保存…', replying:'正在回复…'};
    note(state, turn.error || (turn.state === 'running' ? stages[turn.stage] || '正在回复…' : ''));
    state.classList.toggle('ic-image-working', turn.state === 'running' && ['generating','saving'].includes(turn.stage));
    byId('empty').hidden = true;
    if (atBottom || follow) feed.scrollTop = feed.scrollHeight;
    trackLateReceipt(turn);
  }
  function stopLateReceipts() {
    clearTimeout(lateTimer); lateTimer = null;
    lateFlight?.controller.abort(); lateFlight = null;
  }
  function trackLateReceipt(turn) {
    const until = turn.late_receipt_until;
    if (turn.room === room && turn.state === 'interrupted' && Number.isFinite(until) && until > Date.now()) {
      const existing = lateReceipts.get(turn.request_key);
      if (existing) existing.until = Math.min(existing.until, until);
      else lateReceipts.set(turn.request_key, {room, key:turn.request_key, until:Math.min(until,Date.now()+600000), attempts:0, checked:0});
    } else lateReceipts.delete(turn.request_key);
    scheduleLateReceipts();
  }
  function lateCandidates() {
    for (const [key, item] of lateReceipts) if (item.until <= Date.now()) lateReceipts.delete(key);
    return Array.from(lateReceipts.values()).filter(item => item.room === room && item.until > Date.now()
      && item.attempts < lateReceiptLimit).sort((a,b) => a.checked-b.checked);
  }
  function scheduleLateReceipts() {
    if (lateTimer || lateFlight || loading || !loaded || !isOpen() || document.hidden || needsLogin || navigator.onLine === false) return;
    if (lateCandidates().length) lateTimer = setTimeout(() => { lateTimer = null; checkLateReceipt(); }, lateReceiptDelay);
  }
  async function checkLateReceipt() {
    if (lateFlight || loading || !loaded || !isOpen() || document.hidden || needsLogin || navigator.onLine === false) return;
    const target = lateCandidates()[0];
    if (!target) return;
    const check = {controller:new AbortController(), serial:revision}; lateFlight = check;
    target.attempts++; target.checked = Date.now();
    const deadline = setTimeout(() => check.controller.abort(), Math.min(25000,target.until-Date.now()));
    try {
      // One read per interval across this room. Disable api's immediate read retry;
      // only a future bounded check may retry a lost receipt, never a model POST.
      const data = await api('/turns/'+encodeURIComponent(target.key),'GET',undefined,true,1,check.controller.signal);
      if (lateFlight !== check || revision !== check.serial || room !== target.room || document.hidden || !isOpen()
          || check.controller.signal.aborted || lateReceipts.get(target.key) !== target) return;
      if (data.turn.room === target.room && data.turn.request_key === target.key) draw(data.turn);
      // Do not call accept(): an older result must never clear a new pending turn or draft.
    } catch (error) {
      if (lateFlight === check && error.status && !error.retryable) lateReceipts.delete(target.key);
    } finally {
      clearTimeout(deadline);
      if (lateFlight === check) { lateFlight = null; scheduleLateReceipts(); }
    }
  }
  function accept(turn) {
    if (turn.room !== room) return;
    const original = pending;
    pending = turn.state === 'running' ? {request_key:turn.request_key, room} : null;
    if (typeof original?.text === 'string' && input.value.trim() === original.text) input.value = '';
    if (original?.attachments) {
      attachments = attachments.filter(item => {
        if (!original.attachments.includes(item.id)) return true;
        if (item.preview) URL.revokeObjectURL(item.preview);
        return false;
      });
      renderAttachments();
    }
    byId('recover').hidden = true;
    note(byId('status'), '');
    draw(turn);
    remember();
    controls();
    pollDelay = ['waiting_device','reconnecting'].includes(turn.stage) ? 4000
      : ['generating','saving','queued'].includes(turn.stage) ? 1200 : 430;
    schedule();
  }
  function schedule() {
    clearTimeout(pollTimer);
    if (isOpen() && !document.hidden && pending && !needsLogin) pollTimer = setTimeout(poll, pollDelay);
  }
  async function poll() {
    const target = pending;
    const serial = revision;
    if (!target || !isOpen() || document.hidden) return;
    if (polling?.serial === serial && polling?.key === target.request_key) return;
    const check = {serial,key:target.request_key}; polling = check;
    try {
      const data = await api('/turns/' + encodeURIComponent(target.request_key));
      if (serial === revision && pending?.request_key === target.request_key) accept(data.turn);
    } catch (error) {
      if (serial !== revision || pending?.request_key !== target.request_key) return;
      if (error.status === 404) {
        if (submissions.has(room)) { pollDelay = 1000; schedule(); return; }
        // Another device may have deleted the conversation; do not offer to recreate it.
        try {
          const state = await api('/rooms?known='+encodeURIComponent(room));
          if (serial !== revision) return;
          if (state.deleted_rooms?.includes(room)) { forgetRoom(room); return; }
        } catch {}
        if (serial !== revision || pending?.request_key !== target.request_key) return;
        // A lost POST response may race this GET. The next explicit send reuses its original request key.
        if (typeof target.text === 'string') { memory.retry = target; if (!input.value) input.value = target.text; }
        pending = null;
        remember();
        controls();
        note(byId('status'), '没有查到已发送的消息，可再次点击发送。');
        return;
      }
      note(byId('status'), error.status === 401 ? error.message : error.message + ' 正在重新连接并查询已有回复，不会重复发送。');
      pollDelay = Math.min(30000, pollDelay * 2);
      if (error.status === 401) { needsLogin = true; byId('recover').hidden = false; }
      else schedule();
    } finally { if (polling === check) polling = null; }
  }
  async function loadChat() {
    if (loading) return;
    stopLateReceipts();
    clearTimeout(recoveryTimer);
    loading = true;
    const serial = ++revision;
    byId('recover').hidden = true;
    try {
      const data = await api(room ? '?room=' + encodeURIComponent(room) : '');
      if (serial !== revision) return;
      room = data.room || room || id();
      memory.title = data.title || memory.title || '';
      applyOptions(data);
      const active = data.turns.find(turn => turn.state === 'running');
      const receipt = pending && data.turns.find(turn => turn.request_key === pending.request_key);
      for (const turn of data.turns) draw(turn);
      if (receipt) accept(receipt);
      else if (active && !pending) pending = {room, request_key:active.request_key};
      loaded = true;
      needsLogin = false;
      recoveryDelay = 2000;
      restoreOfflineDraft();
      for (const item of attachments) if (item.state === 'checking' || item.recoverable) recoverAttachment(item);
      note(byId('status'), '');
      remember();
      controls();
      schedule();
    } catch (error) {
      if (serial !== revision) return;
      if (error.status === 410) { forgetRoom(room); return; }
      loaded = false; needsLogin = error.status === 401;
      controls();
      note(byId('status'), error.message);
      byId('recover').hidden = false;
      if (!needsLogin && isOpen() && !document.hidden) {
        recoveryTimer = setTimeout(loadChat, recoveryDelay);
        recoveryDelay = Math.min(recoveryDelay * 2, 30000);
      }
    } finally { if (serial === revision) { loading = false; scheduleLateReceipts(); } }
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
  chat.addEventListener('close', () => { closePicker(); clearTimeout(pollTimer); clearTimeout(recoveryTimer); stopLateReceipts(); remember(); });
  byId('recover').addEventListener('click', loadChat);
  function reconnect() {
    if (document.hidden || !isOpen()) { clearTimeout(pollTimer); clearTimeout(recoveryTimer); stopLateReceipts(); return; }
    // Another device may have sent/deleted a turn, or a delayed terminal receipt may
    // have replaced an interrupted result while this page was hidden. Read only.
    if (!needsLogin) loadChat();
  }
  document.addEventListener('visibilitychange', reconnect);
  window.addEventListener('online', () => {
    recoveryDelay = 2000; pollDelay = 430; reconnect();
    for (const item of attachments) if (item.recoverable) recoverAttachment(item);
    if (history.open && !deleting) loadRooms();
  });
  window.addEventListener('offline', () => {
    loaded = false; clearTimeout(pollTimer); clearTimeout(recoveryTimer); stopLateReceipts(); controls();
    note(byId('status'), '网络已断开，可以继续写草稿。');
    if (isOpen() && !document.hidden && !needsLogin) recoveryTimer = setTimeout(reconnect, 4000);
  });
  window.addEventListener('pagehide', () => { stopLateReceipts(); if (isOpen()) remember(); });
  window.addEventListener('pageshow', event => { if (event.persisted && isOpen()) loadChat(); });
  input.addEventListener('input', () => { editedSinceOpen = true; controls(); remember(); });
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
    if (options.choices.find(item => item.id === choice)?.provider !== 'openai'
        && attachments.some(item => item.kind !== 'text')) {
      note(byId('status'), '当前模型不能读取图片或 PDF，请切换到 GPT，附件会保留。');
      return;
    }
    const text = input.value.trim();
    const previous = memory.retry;
    const selectedEffort = options.choices.find(item => item.id === choice).provider === 'openai' ? effort : '';
    const files = attachments.map(item => item.id);
    const requestKey = previous?.room === room && previous.text === text && previous.choice === choice && previous.effort === selectedEffort
      && JSON.stringify(previous.attachments || []) === JSON.stringify(files)
      ? previous.request_key : id();
    pending = {room, request_key:requestKey, choice, effort:selectedEffort, text, attachments:files};
    const request = pending, target = room;
    submissions.set(target,request);
    delete memory.retry;
    sending = true;
    let reloadAfterSend = false;
    remember();
    controls();
    renderAttachments();
    note(byId('status'), '正在发送…');
    schedule();
    try {
      const result = await api('/turns','POST',request);
      if (room === target) {
        if (pending?.request_key === requestKey) { accept(result.turn); feed.scrollTop = feed.scrollHeight; }
      } else {
        const saved = memory.rooms[target];
        if (saved?.pending?.request_key === requestKey) {
          saved.pending = result.turn.state === 'running' ? {room:target,request_key:requestKey} : null;
          if (saved.draft?.trim() === text) saved.draft = '';
          saved.attachments = (saved.attachments || []).filter(item => !files.includes(item.id));
          roomFiles.set(target,filesIn(target).filter(item => {
            if (!files.includes(item.id)) return true;
            if (item.preview) URL.revokeObjectURL(item.preview);
            return false;
          }));
          saved.count = Math.max(1,saved.count || 0);
          saved.title ||= text.slice(0,60) || '图片与文件';
        }
      }
    } catch (error) {
      if (room === target && pending?.request_key === requestKey) note(byId('status'), error.message + (error.retryable ? ' 正在核对是否送达，不会重复提交。' : ''));
      // On ambiguous failures only look up the receipt. Never replay a paid request in the background.
      if (error.status && error.status < 500 && !error.retryable) {
        if (room === target && pending?.request_key === requestKey) pending = null;
        const saved = memory.rooms[target];
        if (saved?.pending?.request_key === requestKey) saved.pending = null;
        if (error.status === 410) { forgetRoom(target); return; }
        if (error.status === 409) reloadAfterSend = true;
      }
    } finally {
      if (submissions.get(target) === request) submissions.delete(target);
      remember();
      if (room === target) {
        sending = false; remember(); controls(); renderAttachments();
        if (reloadAfterSend) loadChat(); else schedule();
      }
    }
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
  controls(); renderAttachments();
  if (standalone) { fitViewport(); loadChat(); }
})();
