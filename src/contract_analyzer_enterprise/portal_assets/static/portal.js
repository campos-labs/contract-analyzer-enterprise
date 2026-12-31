'use strict';

const $ = (id) => document.getElementById(id);
const states = {
  queued: 'Na fila', running: 'Em andamento', failed: 'Execução encerrada com falha',
  complete: 'Concluída', compliant: 'Conforme', finding: 'Divergência',
  insufficient_evidence: 'Evidência insuficiente', invalid_response: 'Resposta inválida',
  unavailable: 'Avaliação indisponível',
  partial: 'Cobertura parcial', not_applicable: 'Regra não aplicável',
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
    if (row.rule_key) append(card, 'p', row.rule_key + ' · precedência ' + row.precedence);
    if (row.party) append(card, 'p', 'Parte · ' + row.party);
    if (row.applicable_term) append(card, 'p', 'Termo de busca · ' + row.applicable_term);
    append(card, 'p', 'Alçada · ' + row.decision_authority);
    if (row.check_definition) {
      const check = append(card, 'details', '');
      append(check, 'summary', 'Verificação determinística');
      append(check, 'pre', JSON.stringify(row.check_definition, null, 2));
    }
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
  $('review').reset();
  $('word-events').hidden = true;
  $('word-events-list').replaceChildren();
  $('workspace-content').hidden = true;
  $('returns').hidden = true;
  $('return-content').replaceChildren();
  $('review-section').hidden = true;
  $('review-history').hidden = true;
  $('result').hidden = true;
  if (!id) { state.workspace = null; return; }
  const root = '/workspaces/' + id;
  const [workspace, policies] = await Promise.all([api(root), api(root + '/policies')]);
  if (generation !== state.generation) return;
  state.workspace = workspace;
  $('workspace-id').textContent = id;
  $('workspace-content').hidden = false;
  const [returns] = await Promise.all([loadReturns(root, generation), loadHistory(root, generation)]);
  if (generation !== state.generation) return;
  $('policy').replaceChildren();
  option($('policy'), '', 'Selecione uma regra');
  for (const policy of policies.filter((item) => item.published_at)) {
    option($('policy'), policy.id, policy.title + (policy.party && !policy.title.endsWith(' · ' + policy.party) ? ' · ' + policy.party : '') + (policy.withdrawn_at ? ' · fonte retirada' : ''));
  }
  const drafts = policies.filter((item) => !item.published_at).length;
  $('policy-status').textContent = drafts ? drafts + ' regra(s) aguardam publicação.' : '';
  $('inspection-status').textContent = 'Envie o contrato e os anexos para começar.';
  if (!workspace.current_inspection_id) return;
  await poll(root + '/inspections/' + workspace.current_inspection_id, generation, (inspection) => {
    $('inspection-status').textContent = 'Inspeção · ' + states[inspection.status];
    if (inspection.report) {
      state.inspection = inspection;
      const adopted = returns?.find(item => item.adopted_version === workspace.current_version);
      showScope(inspection.report.documents, adopted?.annex_numbers);
      showWordEvents(inspection.report.documents);
    }
  });
}

function showWordEvents(documents) {
  const kinds = {comment: 'Comentário', insert: 'Inserção', delete: 'Exclusão'};
  const parent = $('word-events-list');
  documents.forEach(({document}, index) => {
    if (!document.events?.length && !document.limitations?.length) return;
    append(parent, 'h3', index ? 'Arquivo ' + index : 'Principal');
    if (document.limitations?.length) {
      append(parent, 'p', 'A inspeção deste arquivo tem limitações. Confira o original.');
    }
    for (const event of document.events || []) {
      const detail = append(parent, 'details', '');
      const author = event.author || 'Autoria não informada';
      const unit = event.ranges[0]?.unit_id;
      append(detail, 'summary', [kinds[event.kind], author, unit].filter(Boolean).join(' · '));
      append(detail, 'blockquote', event.before || event.after);
    }
  });
  $('word-events').hidden = !parent.childElementCount;
}

function showScope(documents, annexNumbers) {
  const parent = $('unit-selects');
  parent.replaceChildren();
  $('annexes').replaceChildren();
  documents.forEach(({document}, index) => {
    if (index) {
      const first = document.units.find(u => u.proposed_view?.complete && u.proposed_view.text.trim());
      const title = first?.proposed_view.text.trim() || '';
      const match = /^anexo\s+([ivxlcdm]+|[0-9]+)\b/i.exec(title);
      const number = match && (Number(match[1]) || ['I','II','III','IV','V','VI','VII','VIII'].indexOf(match[1].toUpperCase()) + 1);
      const field = append($('annexes'), 'label', 'Número contratual do arquivo ' + index + ' · ' + title.slice(0, 90));
      const input = append(field, 'input', '');
      input.type = 'number';
      input.required = true;
      input.min = 1;
      input.max = 8;
      input.value = annexNumbers ? (annexNumbers[index - 1] ?? '') : match ? (number || '') : (documents.length === 2 ? 1 : '');
    }
    const label = append(parent, 'label', index === 0 ? 'Trecho do principal' : 'Trecho do arquivo ' + index);
    const select = append(label, 'select', '');
    select.required = index === 0;
    if (index !== 0) option(select, '', 'Incluir quando citado por uma remissão');
    for (const unit of document.units) {
      const view = unit.proposed_view;
      if (view?.complete && view.text.trim()) option(select, unit.id, view.text.slice(0, 240));
    }
  });
  $('review-section').hidden = false;
  updateMode();
}

function updateMode() {
  const full = $('mode').value === 'full';
  $('focal-selection').hidden = full;
  for (const input of $('focal-selection').querySelectorAll('select')) {
    input.disabled = full;
  }
}

async function poll(path, generation, render, reviewGeneration, read = api) {
  const current = () => state.generation === generation &&
    (reviewGeneration === undefined || state.reviewGeneration === reviewGeneration);
  if (!current()) return;
  const row = await read(path);
  if (!current()) return;
  render(row);
  if (row.status === 'queued' || row.status === 'running') {
    window.setTimeout(() => poll(path, generation, render, reviewGeneration, read).catch((error) => {
      if (current()) notice(error.message);
    }), 1800);
  }
}

function watchReview(path, generation, reviewGeneration) {
  if (state.generation !== generation || state.reviewGeneration !== reviewGeneration) return;
  if (!window.htmx) return poll(path, generation, showReview, reviewGeneration);
  const parent = $('result');
  parent.replaceChildren();
  parent.hidden = false;
  const panel = append(parent, 'div', 'Buscando o estado da revisão.');
  panel.addEventListener('htmx:responseError', () => panel.replaceChildren());

  async function readStatus() {
    await window.htmx.ajax('GET', '/portal' + path + '/status', {
      source: panel, target: panel, swap: 'innerHTML',
    });
    const status = panel.firstElementChild?.dataset.reviewStatus;
    if (!status) throw new Error('Não foi possível consultar o estado da revisão.');
    if (status === 'queued' || status === 'running') return {status};
    return api(path);
  }

  return poll(path, generation, (row) => {
    if ('result' in row) showReview(row);
  }, reviewGeneration, readStatus);
}

function showReview(row) {
  const parent = $('result');
  parent.replaceChildren();
  parent.hidden = false;
  const outcome = row.result;
  append(parent, 'h3', outcome ? states[outcome.coverage] : states[row.status]);
  append(parent, 'p', 'Revisão ' + row.version + ' · ' + row.provider_attempts + ' tentativa(s) do modelo');
  if (row.version !== state.workspace.current_version) append(parent, 'p', 'Resultado de uma versão anterior.');
  if (row.mode) append(parent, 'p', 'Parte representada · ' + (row.party || 'não informada'));
  if (!outcome) return;
  if (outcome.scope) {
    const {selected, included, not_evaluated, dependencies, limitations} = outcome.scope;
    append(parent, 'p', row.mode.toUpperCase() + ' · ' + selected.length + ' selecionados · ' + included.length + ' no escopo · ' + not_evaluated.length + ' fora da avaliação');
    const summary = append(parent, 'details', '');
    append(summary, 'summary', 'Trechos no escopo e fora da avaliação');
    showUnits(summary, row.documents, included, 'No escopo');
    showUnits(summary, row.documents, not_evaluated, 'Fora da avaliação');
    for (const link of dependencies) {
      append(parent, 'p', link.reference + (link.target ? ' → ' + link.target[1] : ' · destino incerto'));
    }
    for (const limitation of limitations) append(parent, 'p', limitation);
  }
  const rules = outcome.rule_results;
  if (!rules) { showOutcome(parent, row, outcome); return; }
  const decisions = append(parent, 'div', '');
  const cards = new Map();
  for (const rule of rules) {
    const card = append(parent, 'section', '');
    append(card, 'h4', rule.title + ' · ' + states[rule.coverage]);
    if (rule.search_term) append(card, 'p', 'Busca auxiliar · ' + rule.search_term + ' · ' + rule.locations.length + ' trecho(s)');
    if (rule.route) append(card, 'p', rule.route === 'direct' ? 'Rota direta' : 'Rota hierárquica');
    if (rule.blocks) {
      append(card, 'p', rule.blocks + ' blocos revisados · ' + rule.original_units_in_consolidation.length + ' trechos originais na consolidação');
    }
    showOutcome(card, row, rule);
    if (rule.coverage === 'finding') cards.set(rule.policy_id, card);
  }
  if (cards.size) openDecisions(decisions, workspacePath() + '/reviews/' + row.id, cards);
  const excluded = {
    outside_validity: 'fora da vigência', lower_precedence: 'versão de menor precedência',
    precedence_conflict: 'conflito de precedência',
  };
  for (const rule of outcome.not_evaluated_rules || []) {
    append(parent, 'p', rule.title + ' · ' + excluded[rule.reason]);
  }
}

function showUnits(parent, documents, units, title) {
  if (!units.length) return;
  append(parent, 'h4', title);
  const grouped = new Map();
  for (const [document, unit] of units) {
    if (!grouped.has(document)) grouped.set(document, []);
    grouped.get(document).push(unit);
  }
  for (const [document, entries] of grouped) {
    const {position, annex_number} = documents.find(({id}) => id === document);
    const label = position === 0 ? 'Principal' : 'Anexo ' + (annex_number ?? position);
    append(parent, 'p', label + ' · ' + entries.join(', '));
  }
}

function showOutcome(parent, row, outcome, allowDownloads = true) {
  append(parent, 'p', outcome.reason);
  for (const citation of outcome.evidence || []) {
    const doc = row.documents.find((document) => document.id === citation.document_reference);
    const number = doc.annex_number ?? doc.position;
    const label = number === 0 ? 'Principal' : 'Anexo ' + number;
    append(parent, 'h4', label + ' · ' + citation.anchor.unit_id);
    if (allowDownloads) {
      const link = append(parent, 'a', 'Baixar original');
      link.href = '/api/v1' + workspacePath() + '/documents/' + citation.document_reference + '/original';
    }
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
  if (outcome.decision_authority) {
    const authority = outcome.decision_authority === 'responsavel' ? 'Responsável' : 'Revisor';
    append(parent, 'p', authority + ' · ' + outcome.decision_reason);
  }
  if (outcome.deterministic) {
    const details = append(parent, 'details', '');
    append(details, 'summary', 'Cálculo ou verificação cadastral');
    append(details, 'pre', JSON.stringify(outcome.deterministic, null, 2));
  }
}

async function loadHistory(root, generation, selected) {
  const rows = await api(root + '/reviews');
  if (generation !== state.generation) return;
  const select = $('review-picker');
  select.replaceChildren();
  option(select, '', 'Selecione uma revisão');
  for (const row of rows) {
    option(select, row.id, 'Versão ' + row.version + ' · ' + row.title + (row.party ? ' · ' + row.party : '') + ' · ' + new Date(row.created_at).toLocaleString('pt-BR'));
  }
  select.value = selected || '';
  $('review-history').hidden = rows.length === 0;
}

async function signedIn(session) {
  state.session = session;
  $('access').hidden = true;
  $('portal').hidden = false;
  $('account').textContent = session.username;
  await Promise.all([loadWorkspaces(), loadPublication(), loadInbox()]);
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
  for (const key of ['valid_until', 'rule_key', 'applicable_term', 'party']) {
    if (!policy[key]) delete policy[key];
  }
  policy.precedence = Number(policy.precedence || '0');
  await api(workspacePath() + '/policies', {method: 'POST', data: policy});
  form.reset();
  if (state.workspace?.id === id) await loadWorkspace(id);
});
submit('review', async (data, form) => {
  const generation = state.generation;
  const selectedReview = ++state.reviewGeneration;
  const root = workspacePath();
  const path = root + '/reviews';
  const mode = $('mode').value;
  const body = {
    inspection_id: state.inspection.command_id, mode, party: data.get('party') || null,
    annexes: Array.from($('annexes').querySelectorAll('input'), input => Number(input.value)),
    authorized_for_gemini: data.has('approved'),
  };
  if (mode === 'focal') {
    body.policy_id = $('policy').value;
    body.units = Array.from($('unit-selects').querySelectorAll('select'), (select) => select.value || null);
  }
  const review = await api(path, {method: 'POST', key: crypto.randomUUID(), data: body});
  if (generation !== state.generation || selectedReview !== state.reviewGeneration) return;
  form.elements.approved.checked = false;
  await loadHistory(root, generation, review.id);
  await watchReview(path + '/' + review.id, generation, selectedReview);
});

$('workspace').addEventListener('change', () => loadWorkspace($('workspace').value).catch((error) => notice(error.message)));
$('refresh-returns').addEventListener('click', () => loadReturns(workspacePath(), state.generation));
$('mode').addEventListener('change', updateMode);
$('review-picker').addEventListener('change', () => {
  const id = $('review-picker').value;
  const selectedReview = ++state.reviewGeneration;
  $('result').hidden = true;
  if (id) watchReview(workspacePath() + '/reviews/' + id, state.generation, selectedReview).catch((error) => notice(error.message));
});
$('logout').addEventListener('click', async () => {
  try { await api('/auth/logout', {method: 'POST'}); location.reload(); }
  catch (error) { notice(error.message); }
});
api('/auth/session').then(signedIn).catch(() => {});
