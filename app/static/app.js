// SPDX-License-Identifier: AGPL-3.0-or-later
// Page behaviour, driven by data- attributes so templates carry no inline script.
//
//   form[data-confirm="question"]          ask before submitting
//   button[data-confirm="question"]        ask before this button submits its form
//   [data-show-when="field=a,b"]           show only while the field named "field" (in the same
//   [data-show-when="field!=a"]            form, or the nearest [data-show-scope]) has one of the
//                                          values; inputs inside are disabled while hidden unless
//                                          the element also has data-show-keep
//   [data-copy]                            button copying the value of the input it points at
//   input[data-select]                     select everything on focus (show-once secrets)
//   tr[data-href]                          the whole row is a link
//   input[data-filter="selector"]          instant filter of rows by their data-search text
//   [data-repeater]                        rows added from <template data-repeater-row>, with
//                                          [data-add], [data-remove], [data-move="-1|1"] buttons
//   [data-bulk]                            form with row checkboxes (name=ids) and a bulk bar
//   input[data-defaults='{"a":1}'][data-defaults-from="field"]
//                                          swap the default value when the field changes, unless
//                                          the user typed their own
//   select[data-autosubmit]               submit the form when changed
//   [data-menu]                            toggles the sidebar on narrow screens
(() => {
  'use strict';

  const fieldValue = (scope, name) => {
    const els = scope.querySelectorAll(`[name="${name}"]`);
    for (const el of els) {
      if (el.type === 'radio' || el.type === 'checkbox') { if (el.checked) return el.value; }
      else return el.value;
    }
    return '';
  };
  const scopeOf = (el) => el.closest('[data-show-scope]') || el.closest('form') || document;

  function syncShow(root) {
    root.querySelectorAll('[data-show-when]').forEach((el) => {
      const m = el.dataset.showWhen.match(/^([\w-]+)(!?=)(.*)$/);
      if (!m) return;
      const [, name, op, list] = m;
      const hit = list.split(',').includes(fieldValue(scopeOf(el), name));
      const show = op === '=' ? hit : !hit;
      el.hidden = !show;
      if (!('showKeep' in el.dataset)) {
        const inputs = el.matches('input,select,textarea') ? [el] : el.querySelectorAll('input,select,textarea');
        // Rules can nest: an input stays off while any hidden section around it is hidden.
        inputs.forEach((i) => {
          i.disabled = !show || !!i.parentElement.closest('[data-show-when][hidden]:not([data-show-keep])');
        });
      }
    });
  }

  function syncBulk(form) {
    const bar = form.querySelector('.bulk-bar');
    if (!bar) return;
    const n = form.querySelectorAll('input[name=ids]:checked').length;
    bar.hidden = n === 0;
    const count = bar.querySelector('[data-count]');
    if (count) count.textContent = count.dataset.count.replace('{n}', n);
    syncShow(form);
  }

  function applyFilter(input) {
    const words = input.value.trim().toLowerCase().split(/\s+/).filter(Boolean);
    document.querySelectorAll(input.dataset.filter).forEach((tr) => {
      tr.hidden = !words.every((w) => tr.dataset.search.includes(w));
    });
  }

  function init(root) {
    syncShow(root);
    root.querySelectorAll('[data-bulk]').forEach(syncBulk);
    if (root.closest) { const f = root.closest('[data-bulk]'); if (f) syncBulk(f); }
    document.querySelectorAll('input[data-filter]').forEach(applyFilter);
    root.querySelectorAll('input[data-defaults]').forEach((el) => {
      el.dataset.lastDefault = el.value;
    });
  }

  document.addEventListener('submit', (e) => {
    const btn = e.submitter;
    const q = (btn && btn.dataset.confirm) || e.target.dataset.confirm;
    if (q && !window.confirm(q)) { e.preventDefault(); return; }
    const bulk = e.target.closest('[data-bulk]');
    if (bulk) {
      const sel = bulk.querySelector('[name=action]');
      const opt = sel && sel.selectedOptions[0];
      if (opt && opt.dataset.confirm && !window.confirm(opt.dataset.confirm)) e.preventDefault();
    }
  });

  document.addEventListener('change', (e) => {
    const t = e.target;
    if (t.matches('[data-autosubmit]')) { t.form.requestSubmit(); return; }
    syncShow(scopeOf(t) === document ? document : scopeOf(t));
    const bulk = t.closest('[data-bulk]');
    if (bulk) {
      if (t.matches('[data-check-all]')) {
        bulk.querySelectorAll('tbody tr:not([hidden]) input[name=ids]').forEach((c) => { c.checked = t.checked; });
      }
      syncBulk(bulk);
    }
    if (t.name) {
      document.querySelectorAll(`input[data-defaults-from="${t.name}"]`).forEach((el) => {
        const defaults = JSON.parse(el.dataset.defaults);
        if (Object.values(defaults).map(String).includes(el.value) && t.value in defaults) {
          el.value = defaults[t.value];
        }
      });
    }
    // Repeater rows: suggest the chosen option's text for an empty companion field.
    if (t.dataset.suggest) {
      const target = t.closest('[data-show-scope], tr').querySelector(`[name="${t.dataset.suggest}"]`);
      if (target && !target.value) target.value = t.selectedOptions[0].textContent.trim();
    }
  });

  document.addEventListener('input', (e) => {
    if (e.target.matches('input[data-filter]')) applyFilter(e.target);
  });

  document.addEventListener('focusin', (e) => {
    if (e.target.matches('input[data-select]')) e.target.select();
  });

  document.addEventListener('click', (e) => {
    const t = e.target;
    const copy = t.closest('[data-copy]');
    if (copy) {
      const input = document.querySelector(copy.dataset.copy);
      if (input) {
        input.select();
        (navigator.clipboard ? navigator.clipboard.writeText(input.value) : Promise.reject())
          .catch(() => document.execCommand('copy'))
          .finally(() => {
            const label = copy.textContent;
            copy.textContent = copy.dataset.copied || '✓';
            setTimeout(() => { copy.textContent = label; }, 1500);
          });
      }
      return;
    }
    if (t.closest('[data-menu]')) { document.body.classList.toggle('nav-open'); return; }

    const rep = t.closest('[data-repeater]');
    if (rep) {
      const body = rep.querySelector('[data-repeater-body]') || rep;
      if (t.closest('[data-add]')) {
        const tpl = rep.querySelector('template[data-repeater-row]');
        body.append(tpl.content.cloneNode(true));
        syncShow(body.lastElementChild);
        return;
      }
      const row = t.closest('[data-show-scope], tr');
      if (row && t.closest('[data-remove]')) { row.remove(); return; }
      const mv = t.closest('[data-move]');
      if (row && mv) {
        if (mv.dataset.move === '-1' && row.previousElementSibling) row.previousElementSibling.before(row);
        if (mv.dataset.move === '1' && row.nextElementSibling) row.nextElementSibling.after(row);
        return;
      }
    }

    const tr = t.closest('tr[data-href]');
    if (tr && !t.closest('a,button,input,label,select,textarea')) {  // rows may sit inside a form (bulk actions)
      if (e.ctrlKey || e.metaKey) window.open(tr.dataset.href, '_blank');
      else window.location.href = tr.dataset.href;
    }
  });

  if (window.htmx) window.htmx.onLoad(init);
  else document.addEventListener('DOMContentLoaded', () => init(document));
})();
