'use strict';

function downloadManifest(manifest) {
  const blob = new Blob([JSON.stringify(manifest, null, 2)], {type: 'application/json'});
  const link = document.createElement('a');
  link.href = URL.createObjectURL(blob);
  link.download = 'manifesto-' + manifest.sha256 + '.json';
  link.click();
  window.setTimeout(() => URL.revokeObjectURL(link.href), 1000);
}

function returnField(parent, text, tag = 'input') {
  return append(append(parent, 'label', text), tag, '');
}

function returnCheck(parent, text) {
  const label = append(parent, 'label', '');
  label.className = 'confirmation';
  const input = append(label, 'input', '');
  input.type = 'checkbox';
  label.append(text);
  return input;
}

function returnFiles(parent, path, count, numbers = []) {
  for (let i = 0; i < count; i++) {
    const position = numbers?.[i - 1];
    const caption = position ? 'Anexo ' + position : 'Arquivo ' + i + ' · número incerto';
    const link = append(parent, 'a', i ? caption : 'Principal');
    link.href = '/api/v1' + path + '/files/' + i;
  }
}

function receiveReturn(parent, path, sources, open) {
  const form = append(parent, 'form', '');
  const source = returnField(form, 'Cópia enviada à contraparte', 'select');
  source.required = true;
  option(source, '', 'Confirme a origem da devolução');
  for (const item of sources) {
    option(source, item.run_id, 'Versão ' + item.version + ' · ' +
      new Date(item.created_at).toLocaleString('pt-BR') + ' · ' + item.manifest.sha256.slice(0, 12));
  }
  const history = append(form, 'div', '');
  source.onchange = () => {
    history.replaceChildren();
    const item = sources.find(s => s.run_id === source.value);
    if (!item) return;
    const origin = path + '/sources/' + item.run_id;
    append(history, 'strong', 'Histórico · confira a versão antes de usar');
    const links = append(history, 'div', '');
    links.className = 'return-links';
    append(links, 'a', 'Word enviado').href = '/api/v1' + origin + '/word';
    const button = append(links, 'button', 'Manifesto interno');
    button.type = 'button';
    button.className = 'secondary';
    button.onclick = () => downloadManifest(item.manifest);
    append(links, 'span', 'Originais');
    returnFiles(links, origin, item.manifest.documents.length, item.annex_numbers);
  };

  const file = returnField(form, 'Principal recebido');
  file.required = true;
  const replace = returnCheck(form, 'Substituir o conjunto de anexos da origem');
  const files = returnField(form, 'Novo conjunto completo de anexos');
  files.multiple = true;
  files.type = file.type = 'file';
  files.accept = file.accept = '.docx';
  const order = append(form, 'div', '');
  files.onchange = () => {
    order.replaceChildren();
    if (!files.files.length) returnCheck(order, 'Confirmo a remoção de todos os anexos.').required = true;
    for (const doc of files.files) {
      const number = returnField(order, 'Número contratual · ' + doc.name);
      number.type = 'number';
      number.min = '1';
      number.max = '8';
      number.required = true;
    }
  };
  replace.onchange = () => {
    files.value = '';
    files.parentElement.hidden = files.disabled = !replace.checked;
    if (replace.checked) files.onchange();
    else order.replaceChildren();
  };
  replace.onchange();
  const submit = append(form, 'button', 'Receber e comparar');
  const status = append(form, 'span', '');
  status.setAttribute('role', 'status');
  let key;
  form.onchange = () => { key = null; status.textContent = ''; };
  form.onsubmit = async event => {
    event.preventDefault();
    const data = new FormData();
    data.set('run_id', source.value);
    data.set('principal', file.files[0]);
    data.set('replace_attachments', replace.checked);
    if (replace.checked && files.files.length) {
      for (const attachment of files.files) data.append('attachments', attachment);
      data.set('annex_numbers', Array.from(order.querySelectorAll('input'), field => field.value).join(','));
    }
    key ??= crypto.randomUUID();
    status.textContent = 'Recebendo documentos…';
    submit.disabled = true;
    try {
      const row = await api(path, {method: 'POST', data, key});
      if (form.isConnected) open(row.id);
    } catch (error) {
      status.textContent = error.message;
      submit.disabled = false;
    }
  };
}

function differences(parent, group) {
  const section = append(parent, 'article', '');
  const title = group.current ? 'Contra a versão atual' : 'Contra o envio';
  append(section, 'h4', title + ' · ' + group.label + ' · ' + group.changes.length + ' diferença(s)');
  for (const reason of group.limitations) append(section, 'p', reason).className = 'return-alert';
  const pending = group.pending || [];
  if (pending.length) {
    const list = append(section, 'details', '');
    append(list, 'summary', 'Blocos com revisões pendentes preservadas (' + pending.length + ')');
    for (const item of pending) {
      append(list, 'p', 'Bloco ' + item.position + ' · ' + item.after);
    }
  }
  if (!group.changes.length) return;
  const filter = returnField(section, 'Filtrar por tipo', 'select');
  option(filter, '', 'Todas as diferenças');
  for (const kind of new Set(group.changes.map(c => c.kind))) option(filter, kind, kind);
  const results = append(section, 'div', '');
  filter.onchange = () => {
    results.replaceChildren();
    const rows = group.changes.filter(c => !filter.value || c.kind === filter.value);
    for (const [index, change] of rows.entries()) {
      const card = append(results, 'details', '');
      card.open = !index;
      const locations = [];
      if (change.previous_position) locations.push((group.current ? 'atual' : 'envio') + ' · bloco ' + change.previous_position);
      if (change.position) locations.push('retorno · bloco ' + change.position);
      append(card, 'summary', [change.kind, ...locations].join(' · '));
      if (change.detail) append(card, 'p', change.detail);
      const grid = append(card, 'div', '');
      grid.className = 'return-grid';
      function column(caption, text) {
        const cell = append(grid, 'div', '');
        append(cell, 'strong', caption);
        append(cell, 'p', text || '—');
      }
      if (!group.current) column('Original', change.original ?? 'Sem correspondência confirmada');
      column(group.current ? 'Atual' : 'Enviado', change.before);
      column('Recebido', change.after);
    }
  };
  filter.onchange();
}

function confirmReturn(parent, path, row, generation) {
  const late = row.version !== row.current_version;
  const form = append(parent, 'form', '');
  const acknowledge = returnCheck(form, 'Confirmei a origem e conferi as diferenças e limitações. A versão ' +
    row.current_version + ' será substituída e as aprovações anteriores não serão transferidas.');
  acknowledge.required = true;
  if (late) returnCheck(form, 'Conferi também o que mudará na versão atual ao adotar esta devolução antiga.').required = true;
  const button = append(form, 'button', 'Adotar como versão atual');
  const status = append(form, 'span', '');
  status.setAttribute('role', 'status');
  const key = crypto.randomUUID();
  form.onsubmit = async event => {
    event.preventDefault();
    button.disabled = true;
    status.textContent = 'Registrando a nova versão…';
    try {
      const data = {expected_version: row.current_version, confirm_outdated: late};
      const result = await api(path + '/adopt', {method: 'POST', data, key});
      if (generation !== state.generation) return;
      notice('Versão ' + result.version + ' enviada à inspeção. Confira os anexos antes de solicitar uma nova revisão.');
      await loadWorkspace(state.workspace.id);
      $('inspection-status').scrollIntoView();
    } catch (error) {
      status.textContent = error.message + ' Atualize a comparação antes de confirmar uma nova versão.';
      button.disabled = false;
    }
  };
}

async function loadReturns(root, generation, selected = '') {
  const path = root + '/returns';
  const pane = document.createElement('div');
  $('return-content').replaceChildren(pane);
  try {
    const history = await api(path);
    if (!pane.isConnected || generation !== state.generation) return;
    $('returns').hidden = !history.sources.length && !history.returns.length;
    append(pane, 'p', 'Receber não substitui a versão atual nem inicia uma análise por IA. Edite a minuta no Word.');
    const reload = id => loadReturns(root, generation, id);
    const upload = append(pane, 'details', '');
    append(upload, 'summary', 'Receber nova devolução ou consultar cópias históricas');
    upload.open = !history.returns.length;
    receiveReturn(upload, path, history.sources, reload);
    if (!history.returns.length) return;
    const picker = returnField(pane, 'Devoluções recebidas', 'select');
    option(picker, '', 'Escolha um retorno');
    for (const item of history.returns) {
      const status = item.adopted_version ? 'adotada na versão ' + item.adopted_version : 'candidata';
      option(picker, item.id, 'Origem ' + item.version + ' · ' + new Date(item.created_at).toLocaleString('pt-BR') + ' · ' + status);
    }
    const body = append(pane, 'div', '');
    picker.onchange = async () => {
      body.replaceChildren();
      if (!picker.value) return;
      const card = append(body, 'article', 'Comparando documentos…');
      const url = path + '/' + picker.value;
      try {
        const row = await api(url);
        if (!card.isConnected) return;
        card.replaceChildren();
        const receipt = history.returns.find(item => item.id === row.id);
        const origin = history.sources.find(s => s.run_id === receipt.run_id);
        append(card, 'h3', 'Devolução da versão ' + row.version + ' · envio ' + (origin?.manifest.sha256.slice(0, 12) || receipt.run_id));
        const links = append(card, 'div', '');
        links.className = 'return-links';
        append(links, 'span', 'Arquivos recebidos');
        returnFiles(links, url, row.file_count, row.annex_numbers);
        const update = append(links, 'button', 'Atualizar comparação');
        update.className = 'secondary';
        update.onclick = () => picker.onchange();
        if (row.adopted_version) {
          append(card, 'p', 'Histórico · devolução adotada na versão ' + row.adopted_version + '.');
        } else if (row.version !== row.current_version) {
          append(card, 'p', 'Origem anterior à versão atual ' + row.current_version + '. Confira também o que poderá ser perdido.').className = 'return-alert';
        }
        append(card, 'p', 'As diferenças são indícios para conferência. Aceites no Word não autorizam o contrato. Ambiguidades impedem a consolidação.');
        for (const group of row.comparisons) differences(card, group);
        if (!row.adopted_version) confirmReturn(card, url, row, generation);
      } catch (error) { card.textContent = error.message; }
    };
    if (selected) { picker.value = selected; picker.onchange(); }
    return history.returns;
  } catch (error) {
    if (pane.isConnected) {
      $('returns').hidden = false;
      append(pane, 'p', error.message);
      append(pane, 'button', 'Recarregar devoluções').onclick = () => loadReturns(root, generation, selected);
    }
  }
}
