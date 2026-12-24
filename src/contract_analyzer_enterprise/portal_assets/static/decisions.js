'use strict';

const decisionLabels = {
  acknowledge: ['Reconhecer achado', 'Achado reconhecido'],
  dismiss: ['Rejeitar achado', 'Achado rejeitado'],
  grant_exception: ['Conceder exceção', 'Exceção concedida'],
  approve_change: ['Aprovar alteração proposta', 'Alteração aprovada'],
  reject_change: ['Rejeitar alteração proposta', 'Alteração rejeitada'],
};
const journeyStates = {
  waiting: 'Aguardando decisões',
  requires_review: 'Nova revisão necessária',
  resuming: 'Retomando revisão',
  completed: 'Decisões concluídas',
  failed: 'Falha na retomada. Consulte a equipe de operação.',
};

function inboxLabel(row) {
  const date = new Date(row.created_at).toLocaleString('pt-BR');
  const current = journeyStates[row.status] + (row.pending ? ' · Para você decidir · ' + row.pending : '');
  const status = row.stale ? 'Histórica' : current;
  return [row.workspace, 'Versão ' + row.version, row.party, date, status].filter(Boolean).join(' · ');
}

async function loadInbox() {
  const rows = await api('/decision-inbox');
  const picker = $('inbox-picker');
  picker.replaceChildren();
  $('decision-inbox').hidden = !rows.length;
  option(picker, '', 'Selecione uma revisão');
  for (const row of rows) option(picker, row.run_id, inboxLabel(row));
  picker.onchange = () => {
    const row = rows.find(entry => entry.run_id === picker.value);
    const parent = $('inbox-result');
    parent.replaceChildren();
    parent.hidden = !row;
    if (row) {
      const path = '/workspaces/' + row.workspace_id + '/reviews/' + row.run_id;
      openDecisions(append(parent, 'div', ''), path, null, row);
    }
  };
}

// Os cartões do revisor já contêm o resultado. A caixa do responsável
// recebe somente as evidências e decisões autorizadas.
function openDecisions(parent, reviewPath, ownerCards, inboxRow) {
  const path = reviewPath + '/decisions';
  const summary = append(parent, 'div', '');
  const status = append(summary, 'strong', 'Consultando decisões…');
  status.setAttribute('role', 'status');
  const refresh = append(summary, 'button', 'Atualizar');
  summary.className = 'decision-summary';
  refresh.className = 'secondary';
  const panels = new Map();
  const exportPanel = ownerCards ? append(parent, 'div', '') : null;
  let exportKey;
  let generation = 0;

  async function update(polls = 6) {
    const current = ++generation;
    refresh.disabled = true;
    exportPanel?.replaceChildren();
    try {
      const row = await api(path);
      if (!parent.isConnected || current !== generation) return;
      const count = row.items.filter(item => item.actions.length).length;
      const title = row.stale ? 'Versão anterior · somente leitura' : journeyStates[row.status];
      status.textContent = [title, count ? 'Para você decidir · ' + count : ''].filter(Boolean).join(' · ');
      if (!row.items.length) {
        for (const panel of panels.values()) panel.remove();
        if (ownerCards) summary.hidden = true;
        else parent.replaceChildren('Nenhuma decisão disponível nesta revisão.');
        return;
      }
      if (exportPanel && row.status === 'completed' && !row.stale && row.review_digest) {
        exportKey ??= crypto.randomUUID();
        previewRedline(exportPanel, reviewPath, row, exportKey);
      }
      if (!ownerCards) {
        inboxRow.status = row.status;
        inboxRow.pending = count;
        inboxRow.stale = row.stale;
        $('inbox-picker').selectedOptions[0].textContent = inboxLabel(inboxRow);
      }
      for (const item of row.items) {
        const rule = item.result;
        let panel = panels.get(rule.policy_id);
        if (!panel) {
          const card = ownerCards ? ownerCards.get(rule.policy_id) : append(parent, 'section', '');
          if (!ownerCards) {
            append(card, 'h3', rule.title + ' · ' + states[rule.coverage]);
            showOutcome(card, row, rule, false);
          }
          panel = append(card, 'div', '');
          panel.className = 'decision-panel';
          panels.set(rule.policy_id, panel);
        }
        // Conservar uma justificativa em edição ao decidir outro item.
        const signature = JSON.stringify([row.stale, item.digest, item.blocked, item.warning, item.actions, item.history.length]);
        if (panel.dataset.version === signature) continue;
        panel.dataset.version = signature;
        panel.replaceChildren();
        renderDecision(panel, row.stale, item, path, update);
      }
      if (row.status === 'resuming' && polls > 0 && !row.stale) {
        window.setTimeout(() => {
          if (parent.isConnected && current === generation) update(polls - 1);
        }, 1200);
      } else if (row.status === 'resuming' && !row.stale) {
        status.textContent += ' · Consulta automática pausada. Clique em Atualizar.';
      }
    } catch (error) {
      if (current === generation) status.textContent = error.message;
    } finally {
      if (current === generation) refresh.disabled = false;
    }
  }

  refresh.onclick = () => update();
  update();
}

function renderDecision(panel, stale, item, path, update) {
  const policy = append(panel, 'details', '');
  append(policy, 'summary', 'Regra e fonte completas');
  append(policy, 'p', item.instruction);
  append(policy, 'blockquote', item.source_text);
  if (item.history.length) {
    append(panel, 'h4', 'Histórico de decisões');
    const list = append(panel, 'ol', '');
    for (const entry of item.history) {
      const step = append(list, 'li', '');
      append(step, 'strong', decisionLabels[entry.action][1]);
      const role = entry.role === 'approver' ? 'Responsável' : 'Revisor';
      append(step, 'small', [entry.username, role, new Date(entry.created_at).toLocaleString('pt-BR')].join(' · '));
      append(step, 'p', entry.justification);
    }
  }
  if (item.blocked) append(panel, 'p', item.blocked).className = 'decision-alert';
  if (stale || item.blocked) return;
  if (item.warning) append(panel, 'p', item.warning).className = 'decision-alert';
  if (item.actions.length) {
    decisionForm(panel, item, path, update);
  } else if (item.history.at(-1)?.action === 'approve_change') {
    append(panel, 'p', 'Alteração aprovada para a cópia de negociação.').className = 'decision-approved';
  } else if (item.target && !item.warning) {
    append(panel, 'p', 'Encaminhado ao responsável pela alçada da regra.');
  }
}

function previewRedline(parent, reviewPath, row, key) {
  const approved = row.items.filter(item => item.history.at(-1)?.action === 'approve_change');
  if (!approved.length || row.items.some(item => item.blocked)) return;
  const panel = append(parent, 'section', '');
  panel.className = 'redline';
  append(panel, 'h3', 'Preparar cópia para negociação');
  append(panel, 'p', 'Versão ' + row.version + ' · Alterações aprovadas no principal: ' + approved.length);
  for (const {result} of approved) {
    const {anchor, after} = result.proposal;
    append(panel, 'h4', result.title);
    const citation = result.evidence.find(({document_reference, anchor: quote}) =>
      document_reference === result.proposal.document_reference &&
      quote.part === anchor.part && quote.unit_id === anchor.unit_id &&
      quote.projection === anchor.projection &&
      quote.start <= anchor.start && quote.end >= anchor.end
    )?.anchor ?? anchor;
    // Os offsets do mapa são pontos de código, não índices UTF-16.
    const text = Array.from(citation.text);
    const line = append(panel, 'p', text.slice(0, anchor.start - citation.start).join(''));
    append(line, 'del', anchor.text);
    line.append(' ');
    append(line, 'ins', after);
    line.append(text.slice(anchor.end - citation.start).join(''));
  }
  append(panel, 'p', 'O Word mostrará as substituições com controle de alterações. Antes de compartilhar, confira comentários, revisões anteriores e metadados. O manifesto é de uso interno.');
  const button = append(panel, 'button', 'Gerar Word com alterações');
  const status = append(panel, 'p', '');
  status.setAttribute('role', 'status');
  const path = reviewPath + '/redline';
  button.onclick = async () => {
    button.disabled = true;
    status.textContent = 'Verificando aprovações e preparando o documento…';
    try {
      const data = {review_digest: row.review_digest};
      const {sha256, manifest} = await api(path, {method: 'POST', key, data});
      if (!panel.isConnected) return;
      button.remove();
      status.textContent = 'Cópia gerada. O documento original permanece intacto.';
      const downloads = append(panel, 'div', '');
      const doc = append(downloads, 'a', 'Baixar Word (.docx)');
      doc.href = '/api/v1' + path + '/' + sha256;
      const details = append(downloads, 'button', 'Baixar manifesto (.json)');
      details.className = 'secondary';
      details.onclick = () => {
        const blob = new Blob([JSON.stringify(manifest, null, 2)], {type: 'application/json'});
        const link = document.createElement('a');
        link.href = URL.createObjectURL(blob);
        link.download = 'manifesto-' + sha256 + '.json';
        link.click();
        window.setTimeout(() => URL.revokeObjectURL(link.href), 1000);
      };
    } catch (error) {
      button.disabled = false;
      status.textContent = error.message + ' Atualize a revisão antes de tentar novamente.';
    }
  };
}

function decisionForm(panel, item, path, update) {
  const change = item.actions.includes('reject_change');
  append(panel, 'h4', change ? 'Decidir sobre a alteração' : 'Decidir sobre o achado');
  const caption = change ?
    'A aprovação vale apenas para a substituição exibida. O documento permanece inalterado.' :
    'Reconhecer o achado mantém a alteração proposta para decisão separada.';
  if (item.actions.includes('approve_change') || (!change && item.result.proposal)) append(panel, 'p', caption);
  const form = append(panel, 'form', '');
  const select = append(append(form, 'label', 'Decisão'), 'select', '');
  select.required = true;
  option(select, '', 'Selecione uma ação');
  for (const action of item.actions) option(select, action, decisionLabels[action][0]);
  const reason = append(append(form, 'label', 'Justificativa'), 'textarea', '');
  reason.required = true;
  reason.maxLength = 1500;
  reason.rows = 2;
  const button = append(form, 'button', 'Registrar decisão');
  const message = append(form, 'span', '');
  message.setAttribute('role', 'status');
  let key;
  form.oninput = () => { key = null; message.textContent = ''; };
  form.onsubmit = async (event) => {
    event.preventDefault();
    const justification = reason.value.trim();
    if (!justification) { message.textContent = 'Informe a justificativa.'; reason.focus(); return; }
    const data = {policy_id: item.result.policy_id, digest: item.digest, action: select.value, justification};
    key ??= crypto.randomUUID();
    button.disabled = select.disabled = reason.disabled = true;
    message.textContent = 'Registrando decisão…';
    try {
      await api(path, {method: 'POST', key, data});
      message.textContent = 'Decisão registrada. Atualizando histórico…';
      await update();
    } catch (error) {
      button.disabled = select.disabled = reason.disabled = false;
      message.textContent = error.message + ' Atualize a revisão para conferir o histórico.';
    }
  };
}
