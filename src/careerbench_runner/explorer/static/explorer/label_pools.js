/*
 * Live counts for the content pools on the Generate and Evaluate forms.
 *
 * Markup (see job_new.html and evaluation_new.html):
 *   <div data-pool="personas">                      one pool
 *     <script type="application/json">              json_script: one entry per item, in item order,
 *       [{"labels": {dim: [values]}, "draft": false, ...extras}, ...]
 *     <input type="radio" data-pool-mode value="all|label|pick">
 *     <input type="checkbox" data-pool-drafts>      optional: drafts only count while it is ticked
 *     <div data-mode-panel="label"> ... _label_filter.html chips (value "dim:value") ... </div>
 *     <div data-mode-panel="pick"> <input data-pool-search> ... <div data-pool-item data-search="..." [data-draft]>
 *     <span data-pool-count></span>                 rewritten as "N of M"
 *
 * The matching rule mirrors content/labels.py: an empty group includes everything, any value in a
 * group matches, and every group must match. Pages read the results through window.CBPools and
 * listen for the "pools:change" event on document.
 */
(function () {
  'use strict';

  function matches(labels, selection, skipDimension) {
    return Object.keys(selection).every(function (dimension) {
      if (dimension === skipDimension) return true;
      var wanted = selection[dimension];
      if (!wanted.length) return true;
      var values = labels[dimension] || [];
      return values.some(function (value) { return wanted.indexOf(value) !== -1; });
    });
  }

  function splitToken(token) {
    var at = token.indexOf(':');
    return [token.slice(0, at), token.slice(at + 1)];
  }

  function toArray(nodes) {
    return Array.prototype.slice.call(nodes);
  }

  function setupPool(root) {
    var name = root.getAttribute('data-pool');
    var entriesScript = root.querySelector('script[type="application/json"]');
    var entries = entriesScript ? JSON.parse(entriesScript.textContent) : [];
    var modeInputs = toArray(root.querySelectorAll('input[data-pool-mode]'));
    var draftsToggle = root.querySelector('input[data-pool-drafts]');
    var chipInputs = toArray(root.querySelectorAll('[data-label-filter] input[type="checkbox"]'));
    var pickPanel = root.querySelector('[data-mode-panel="pick"]');
    var pickInputs = pickPanel ? toArray(pickPanel.querySelectorAll('input[type="checkbox"]')) : [];
    var search = root.querySelector('[data-pool-search]');

    function mode() {
      for (var i = 0; i < modeInputs.length; i++) {
        if (modeInputs[i].checked) return modeInputs[i].value;
      }
      return 'all';
    }

    function withDrafts() {
      return draftsToggle !== null && draftsToggle.checked;
    }

    function visibleEntries() {
      var drafts = withDrafts();
      return entries.filter(function (entry) { return drafts || !entry.draft; });
    }

    function chipSelection() {
      var chosen = {};
      chipInputs.forEach(function (input) {
        var parts = splitToken(input.value);
        if (!chosen[parts[0]]) chosen[parts[0]] = [];
        if (input.checked) chosen[parts[0]].push(parts[1]);
      });
      return chosen;
    }

    function selected() {
      var current = mode();
      if (current === 'pick') {
        var drafts = withDrafts();
        return entries.filter(function (entry, index) {
          var ticked = pickInputs[index] && pickInputs[index].checked;
          return ticked && (drafts || !entry.draft);
        });
      }
      var visible = visibleEntries();
      if (current === 'label') {
        var chosen = chipSelection();
        return visible.filter(function (entry) { return matches(entry.labels, chosen, null); });
      }
      return visible;
    }

    function refreshChips() {
      var chosen = chipSelection();
      var visible = visibleEntries();
      chipInputs.forEach(function (input) {
        var parts = splitToken(input.value);
        var n = visible.filter(function (entry) {
          var values = entry.labels[parts[0]] || [];
          return values.indexOf(parts[1]) !== -1 && matches(entry.labels, chosen, parts[0]);
        }).length;
        var out = input.parentNode.querySelector('[data-chip-count]');
        if (out) out.textContent = n;
      });
    }

    function refreshItems() {
      var query = search ? search.value.trim().toLowerCase() : '';
      var drafts = withDrafts();
      root.querySelectorAll('[data-pool-item]').forEach(function (item) {
        var haystack = (item.getAttribute('data-search') || '').toLowerCase();
        var hiddenDraft = item.hasAttribute('data-draft') && !drafts;
        item.hidden = hiddenDraft || (query !== '' && haystack.indexOf(query) === -1);
      });
    }

    function refresh() {
      var current = mode();
      root.querySelectorAll('[data-mode-panel]').forEach(function (panel) {
        panel.hidden = panel.getAttribute('data-mode-panel') !== current;
      });
      refreshItems();
      refreshChips();
      var text = selected().length + ' of ' + visibleEntries().length;
      root.querySelectorAll('[data-pool-count]').forEach(function (el) { el.textContent = text; });
    }

    function setShownItems(checked) {
      root.querySelectorAll('[data-pool-item]').forEach(function (item) {
        if (item.hidden) return;
        var box = item.querySelector('input[type="checkbox"]');
        if (box) box.checked = checked;
      });
      refresh();
      notify();
    }

    if (search) {
      search.addEventListener('input', refreshItems);
      // Enter in the search box would submit the whole form.
      search.addEventListener('keydown', function (event) {
        if (event.key === 'Enter') event.preventDefault();
      });
    }
    root.querySelectorAll('[data-pick-all]').forEach(function (button) {
      button.addEventListener('click', function () { setShownItems(true); });
    });
    root.querySelectorAll('[data-pick-none]').forEach(function (button) {
      button.addEventListener('click', function () { setShownItems(false); });
    });
    root.addEventListener('change', refresh);
    refresh();

    return { name: name, selected: selected, mode: mode };
  }

  function notify() {
    document.dispatchEvent(new CustomEvent('pools:change'));
  }

  var pools = {};
  document.querySelectorAll('[data-pool]').forEach(function (root) {
    var pool = setupPool(root);
    pools[pool.name] = pool;
  });

  window.CBPools = {
    count: function (name) { return pools[name] ? pools[name].selected().length : 0; },
    selected: function (name) { return pools[name] ? pools[name].selected() : []; },
    mode: function (name) { return pools[name] ? pools[name].mode() : 'all'; }
  };
})();
