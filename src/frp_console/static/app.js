/* frp-console front-end helpers: no framework, progressive enhancement only. */
(function () {
  'use strict';

  // ---- 1. local-time rendering for <span class="ts" data-ts="...Z">
  function renderTs(el) {
    var iso = el.getAttribute('data-ts');
    if (!iso) return;
    var d = new Date(iso);
    if (isNaN(d.getTime())) return;
    var p = function (n) { return (n < 10 ? '0' : '') + n; };
    var now = new Date();
    var sameDay = d.getFullYear() === now.getFullYear() && d.getMonth() === now.getMonth() && d.getDate() === now.getDate();
    var hm = p(d.getHours()) + ':' + p(d.getMinutes());
    el.textContent = sameDay ? hm : (p(d.getMonth() + 1) + '-' + p(d.getDate()) + ' ' + hm);
    el.title = d.toLocaleString();
  }
  function scanTs(root) { (root || document).querySelectorAll('.ts[data-ts]').forEach(renderTs); }

  // ---- 2. confirm dialog for dangerous actions (data-confirm / data-note / optional reason)
  var dlg = null;
  function ensureDialog() {
    if (dlg) return dlg;
    dlg = document.createElement('dialog');
    dlg.innerHTML =
      '<div class="dlg-head">请确认</div>' +
      '<div class="dlg-msg"></div>' +
      '<div class="dlg-note" hidden><label>原因说明（会记入审计日志）<textarea rows="2"></textarea></label></div>' +
      '<div class="dlg-actions"><button class="btn" data-act="cancel">取消</button>' +
      '<button class="btn btn-primary" data-act="ok">确认执行</button></div>';
    document.body.appendChild(dlg);
    return dlg;
  }
  function initConfirms(root) {
    (root || document).querySelectorAll('form').forEach(function (form) {
      if (form.dataset.confirmBound) return;
      var trigger = form.querySelector('[data-confirm]');
      if (!trigger) return;
      form.dataset.confirmBound = '1';
      form.addEventListener('submit', function (ev) {
        if (form.dataset.confirmed === '1') { delete form.dataset.confirmed; return; }
        ev.preventDefault();
        var d = ensureDialog();
        d.querySelector('.dlg-msg').textContent = trigger.getAttribute('data-confirm') || '确认执行该操作？';
        var needNote = trigger.getAttribute('data-note') === '1';
        var noteWrap = d.querySelector('.dlg-note');
        noteWrap.hidden = !needNote;
        noteWrap.querySelector('textarea').required = needNote;
        noteWrap.querySelector('textarea').value = '';
        var okBtn = d.querySelector('[data-act=ok]');
        okBtn.classList.remove('btn-primary');
        okBtn.classList.add(trigger.classList.contains('btn-danger') ? 'btn-danger' : 'btn-primary');
        d.returnValue = '';
        d.showModal();
        d.querySelector('[data-act=cancel]').onclick = function () { d.close(); };
        d.querySelector('[data-act=ok]').onclick = function () {
          var note = noteWrap.querySelector('textarea').value.trim();
          if (needNote && !note) return;
          if (note) {
            var input = form.querySelector('input[name=note]');
            if (!input) { input = document.createElement('input'); input.type = 'hidden'; input.name = 'note'; form.appendChild(input); }
            if (!input.value) input.value = note;
          }
          form.dataset.confirmed = '1';
          d.close();
          if (form.requestSubmit) form.requestSubmit(trigger); else form.submit();
        };
      });
    });
  }

  // ---- 3. copy buttons
  function initCopy(root) {
    (root || document).querySelectorAll('[data-copy]').forEach(function (btn) {
      if (btn.dataset.copyBound) return;
      btn.dataset.copyBound = '1';
      btn.addEventListener('click', function () {
        var el = document.querySelector(btn.getAttribute('data-copy'));
        if (!el) return;
        var text = el.textContent.trim();
        (navigator.clipboard ? navigator.clipboard.writeText(text) : Promise.reject()).then(function () {
          var old = btn.textContent; btn.textContent = '已复制';
          setTimeout(function () { btn.textContent = old; }, 1200);
        }, function () {
          var r = document.createRange(); r.selectNodeContents(el);
          var s = getSelection(); s.removeAllRanges(); s.addRange(r);
        });
      });
    });
  }

  // ---- 4. tunnel form: show/hide field groups by kind + type
  var PROXY_TYPES = ['tcp', 'udp', 'http', 'https', 'stcp', 'sudp', 'xtcp', 'tcpmux'];
  function initTunnelForm(root) {
    var form = (root || document).querySelector('form select[name=kind]');
    if (!form) return;
    var container = form.closest('form');
    var kindSel = container.querySelector('select[name=kind]');
    var typeSel = container.querySelector('select[name=type]');
    function syncTypes() {
      var kind = kindSel.value;
      typeSel.querySelectorAll('option').forEach(function (o) {
        o.hidden = o.getAttribute('data-kind') !== kind;
      });
      if (typeSel.selectedOptions.length === 0 || typeSel.selectedOptions[0].hidden) {
        var first = typeSel.querySelector('option:not([hidden])');
        if (first) { first.selected = true; typeSel.value = first.value; }
      }
      syncDeps();
    }
    function syncDeps() {
      var kind = kindSel.value, type = typeSel.value;
      container.querySelectorAll('fieldset.dep').forEach(function (fs) {
        var tokens = (fs.getAttribute('data-show') || '').split(/\s+/).filter(Boolean);
        var typeTokens = tokens.filter(function (t) { return t !== 'proxy' && t !== 'visitor'; });
        var show = tokens.indexOf(kind) !== -1 && (typeTokens.length === 0 || typeTokens.indexOf(type) !== -1);
        fs.hidden = !show;
      });
    }
    kindSel.addEventListener('change', syncTypes);
    typeSel.addEventListener('change', syncDeps);
    syncTypes();
  }

  // ---- 5. live panel polling (client detail)
  function initPoll(root) {
    var host = (root || document).querySelector('[data-poll]');
    if (!host || host.dataset.pollBound) return;
    host.dataset.pollBound = '1';
    var url = host.getAttribute('data-poll');
    var interval = parseInt(host.getAttribute('data-interval') || '10000', 10);
    var timer = null;
    function tick() {
      fetch(url, { credentials: 'same-origin', headers: { 'Accept': 'text/html' } })
        .then(function (r) { return r.ok ? r.text() : Promise.reject(r.status); })
        .then(function (html) {
          var wasFocused = host.contains(document.activeElement);
          if (wasFocused) return; // don't clobber an open <select>
          host.innerHTML = html;
          enhance(host);
        })
        .catch(function () { /* transient errors: keep last view */ });
    }
    timer = setInterval(function () { if (document.visibilityState === 'visible') tick(); }, interval);
  }

  function enhance(root) {
    scanTs(root); initConfirms(root); initCopy(root); initTunnelForm(root); initPoll(root);
  }
  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', function () { enhance(document); });
  else enhance(document);
})();
