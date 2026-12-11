'use strict';

const $ = (id) => document.getElementById(id);
const states = {
  queued: 'Na fila', running: 'Em andamento', failed: 'Execução encerrada com falha',
  complete: 'Concluída', compliant: 'Conforme', finding: 'Divergência',
  insufficient_evidence: 'Evidência insuficiente', invalid_response: 'Resposta inválida',
  unavailable: 'Avaliação indisponível',
};
const state = {session: null, workspace: null, inspection: null, generation: 0, reviewGeneration: 0};
const notice = (value) => { $('notice').textContent = value; };
const workspacePath = () => '/workspaces/' + state.workspace.id;

async function api(path, {method = 'GET', data, key} = {}) {
  const headers = {};
  if (state.session && method !== 'GET') headers['X-CSRF-Token'] = state.session.csrf_token;
  if (path === '/auth/login') headers['X-Login-Intent'] = 'login';
  if (key) headers['Idempotency-Key'] = key;
  let body = data;
  if (data && !(data instanceof FormData)) {
    headers['Content-Type'] = 'application/json';
    body = JSON.stringify(data);
  }
  const response = await fetch('/api/v1' + path, {method, headers, body, cache: 'no-store'});
  if (!response.ok) {
    const error = await response.json().catch(() => ({}));
    throw new Error(typeof error.detail === 'string' ? error.detail : 'Não foi possível concluir a operação.');
  }
  return response.status === 204 ? null : response.json();
}

function append(parent, tag, value) {
  const element = document.createElement(tag);
  element.textContent = value;
  parent.append(element);
  return element;
}

function option(select, value, title) {
  const row = append(select, 'option', title);
  row.value = value;
}

function submit(id, action) {
  $(id).addEventListener('submit', async (event) => {
    event.preventDefault();
    const form = event.currentTarget;
    const button = form.querySelector('button');
    const data = new FormData(form);
    button.disabled = true;
    notice('');
    try { await action(data, form); }
    catch (error) { notice(error.message); }
    finally { button.disabled = false; }
  });
}

async function loadPublication() {
  const parent = $('publication-list');
  parent.replaceChildren();
  let rows;
  try { rows = await api('/policy-publication'); }
  catch { $('publisher').hidden = true; return; }
  $('publisher').hidden = false;
  if (!rows.length) append(parent, 'p', 'Nenhuma regra disponível para publicação.');
  for (const row of rows) {
    const card = append(parent, 'article', '');
    append(card, 'h3', row.title + ' · ' + row.workspace);
    append(card, 'p', row.instruction);
    append(card, 'blockquote', row.source_text);
    append(card, 'p', 'Vigência: ' + row.valid_from + (row.valid_until ? ' até ' + row.valid_until : ' em diante'));
    const action = row.published_at ? 'withdraw' : 'publish';
    const button = append(card, 'button', row.published_at ? 'Retirar fonte' : 'Publicar regra');
    button.addEventListener('click', async () => {
      button.disabled = true;
      try {
        await api('/policy-publication/' + row.id + '/' + action, {method: 'POST'});
        await loadPublication();
      } catch (error) { notice(error.message); button.disabled = false; }
    });
  }
}

async function loadWorkspaces(selected) {
  const rows = await api('/workspaces');
  const select = $('workspace');
  select.replaceChildren();
  option(select, '', 'Selecione um workspace');
  for (const row of rows) option(select, row.id, row.name);
  select.value = selected || '';
  if (selected) await loadWorkspace(selected);
}

async function loadWorkspace(id) {
  const generation = ++state.generation;
  state.inspection = null;
  $('workspace-content').hidden = true;
  $('review-section').hidden = true;
  $('review-history').hidden = true;
  $('result').hidden = true;
  if (!id) { state.workspace = null; return; }
  const root = '/workspaces/' + id;
  const [workspace, policies] = await Promise.all([api(root), api(root + '/policies')]);
  if (generation !== state.generation) return;
  state.workspace = workspace;
  $('workspace-content').hidden = false;
  await loadHistory(root, generation);
  if (generation !== state.generation) return;
  $('policy').replaceChildren();
  option($('policy'), '', 'Selecione uma regra');
  for (const policy of policies.filter((item) => item.published_at)) {
    option($('policy'), policy.id, policy.title + (policy.withdrawn_at ? ' · fonte retirada' : ''));
  }
  const drafts = policies.filter((item) => !item.published_at).length;
  $('policy-status').textContent = drafts ? drafts + ' regra(s) aguardam publicação.' : '';
  $('inspection-status').textContent = 'Envie o contrato e os anexos para começar.';
  if (!workspace.current_inspection_id) return;
  await poll(root + '/inspections/' + workspace.current_inspection_id, generation, (inspection) => {
    $('inspection-status').textContent = 'Inspeção · ' + states[inspection.status];
    if (inspection.report) {
      state.inspection = inspection;
      showScope(inspection.report.documents);
    }
  });
}

function showScope(documents) {
  const parent = $('unit-selects');
  parent.replaceChildren();
  documents.forEach(({document}, index) => {
    const label = append(parent, 'label', index === 0 ? 'Trecho do principal' : 'Trecho do anexo ' + index);
    const select = append(label, 'select', '');
    select.required = true;
    for (const unit of document.units) {
      const view = unit.proposed_view;
      if (view?.complete && view.text.trim()) option(select, unit.id, view.text.slice(0, 240));
    }
  });
  $('review-section').hidden = false;
}

async function poll(path, generation, render, reviewGeneration) {
  const current = () => state.generation === generation &&
    (reviewGeneration === undefined || state.reviewGeneration === reviewGeneration);
  if (!current()) return;
  const row = await api(path);
  if (!current()) return;
  render(row);
  if (row.status === 'queued' || row.status === 'running') {
    window.setTimeout(() => poll(path, generation, render, reviewGeneration).catch((error) => {
      if (current()) notice(error.message);
    }), 1800);
  }
}

function showReview(row) {
  const parent = $('result');
  parent.replaceChildren();
  parent.hidden = false;
  const outcome = row.result;
  append(parent, 'h3', outcome ? states[outcome.coverage] : states[row.status]);
  append(parent, 'p', 'Revisão ' + row.version + ' · ' + row.provider_attempts + ' tentativa(s) do modelo');
  if (row.version !== state.workspace.current_version) append(parent, 'p', 'Resultado de uma versão anterior.');
  if (!outcome) return;
  append(parent, 'p', outcome.reason);
  for (const citation of outcome.evidence || []) {
    const number = row.documents.find((document) => document.id === citation.document_reference).position;
    const label = number === 0 ? 'Principal' : 'Anexo ' + number;
    append(parent, 'h4', label + ' · ' + citation.anchor.unit_id);
    const link = append(parent, 'a', 'Baixar original');
    link.href = '/api/v1' + workspacePath() + '/documents/' + citation.document_reference + '/original';
    append(parent, 'blockquote', citation.anchor.text);
  }
  for (const citation of outcome.sources || []) {
    append(parent, 'h4', 'Fonte da regra');
    append(parent, 'blockquote', citation.text);
  }
  if (outcome.proposal) {
    append(parent, 'h4', 'Substituição proposta no principal');
    append(parent, 'del', outcome.proposal.anchor.text);
    append(parent, 'ins', outcome.proposal.after);
  }
  if (outcome.proposal_limitation) append(parent, 'p', outcome.proposal_limitation);
}

async function loadHistory(root, generation, selected) {
  const rows = await api(root + '/reviews');
  if (generation !== state.generation) return;
  const select = $('review-picker');
  select.replaceChildren();
  option(select, '', 'Selecione uma revisão');
  for (const row of rows) {
    option(select, row.id, 'Versão ' + row.version + ' · ' + row.title + ' · ' + new Date(row.created_at).toLocaleString('pt-BR'));
  }
  select.value = selected || '';
  $('review-history').hidden = rows.length === 0;
}

async function signedIn(session) {
  state.session = session;
  $('access').hidden = true;
  $('portal').hidden = false;
  $('account').textContent = session.username;
  await Promise.all([loadWorkspaces(), loadPublication()]);
}

submit('login', async (data, form) => {
  const session = await api('/auth/login', {method: 'POST', data: Object.fromEntries(data)});
  form.reset();
  await signedIn(session);
});
submit('create', async (data, form) => {
  const row = await api('/workspaces', {method: 'POST', data: Object.fromEntries(data)});
  form.reset();
  await loadWorkspaces(row.id);
});
submit('upload', async (data, form) => {
  const id = state.workspace.id;
  data.set('expected_version', state.workspace.current_version);
  if (!data.get('anexos')?.name) data.delete('anexos');
  await api(workspacePath() + '/documents', {method: 'POST', data, key: crypto.randomUUID()});
  form.reset();
  if (state.workspace?.id === id) await loadWorkspace(id);
});
submit('draft', async (data, form) => {
  const id = state.workspace.id;
  const policy = Object.fromEntries(data);
  if (!policy.valid_until) delete policy.valid_until;
  await api(workspacePath() + '/policies', {method: 'POST', data: policy});
  form.reset();
  if (state.workspace?.id === id) await loadWorkspace(id);
});
submit('review', async (data, form) => {
  const generation = state.generation;
  const selectedReview = ++state.reviewGeneration;
  const root = workspacePath();
  const path = root + '/reviews';
  const review = await api(path, {method: 'POST', key: crypto.randomUUID(), data: {
    inspection_id: state.inspection.command_id, policy_id: $('policy').value,
    units: Array.from($('unit-selects').querySelectorAll('select'), (select) => select.value),
    authorized_for_gemini: data.has('approved'),
  }});
  if (generation !== state.generation || selectedReview !== state.reviewGeneration) return;
  form.elements.approved.checked = false;
  await loadHistory(root, generation, review.id);
  await poll(path + '/' + review.id, generation, showReview, selectedReview);
});

$('workspace').addEventListener('change', () => loadWorkspace($('workspace').value).catch((error) => notice(error.message)));
$('review-picker').addEventListener('change', () => {
  const id = $('review-picker').value;
  const selectedReview = ++state.reviewGeneration;
  $('result').hidden = true;
  if (id) poll(workspacePath() + '/reviews/' + id, state.generation, showReview, selectedReview).catch((error) => notice(error.message));
});
$('logout').addEventListener('click', async () => {
  try { await api('/auth/logout', {method: 'POST'}); location.reload(); }
  catch (error) { notice(error.message); }
});
api('/auth/session').then(signedIn).catch(() => {});
