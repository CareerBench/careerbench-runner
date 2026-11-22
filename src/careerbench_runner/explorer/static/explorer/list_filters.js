/* List pages (Evaluation runs, Synthetic datasets): search, filter and sort the server-rendered
 * cards in place.
 *
 * The rules mirror explorer/list_filters.py, which applies them to the first render: picks
 * within one dropdown are OR'd, the dropdowns and the search are AND'd. Each card carries one
 * data-<name> attribute per dropdown (the checkboxes' name). Option counts are totals and never
 * change. The state is mirrored to the query string; other parameters there (the datasets
 * list's server-side status tab) are kept, and links inside [data-keep-filters] carry the filters.
 *
 * The cards are looked up on every redraw because the datasets list re-renders them while
 * datasets are generating.
 */
(function () {
  'use strict';

  var form = document.querySelector('form[data-list-filters]');
  if (!form) return;

  var DEFAULT_SORT = 'newest';
  var search = form.querySelector('input[name="q"]');
  var sortSelect = form.querySelector('select[name="sort"]');
  var dropdowns = Array.prototype.slice.call(form.querySelectorAll('[data-dropdown]'));
  var checkboxes = Array.prototype.slice.call(form.querySelectorAll('[data-dropdown] input[type="checkbox"]'));
  var activeFilters = form.querySelector('[data-active-filters]');
  var chipBox = form.querySelector('[data-active-chips]');
  var removeIcon = '<svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.5" stroke-linecap="round" aria-hidden="true"><path d="M6 6l12 12M18 6L6 18"></path></svg>';

  var filterNames = [];
  checkboxes.forEach(function (box) {
    if (filterNames.indexOf(box.name) === -1) filterNames.push(box.name);
  });
  var managedParams = filterNames.concat(['q', 'sort']);

  function checkedBoxes(container) {
    return Array.prototype.slice.call(container.querySelectorAll('input[type="checkbox"]:checked'));
  }

  function currentSelection() {
    var selection = {};
    filterNames.forEach(function (name) { selection[name] = []; });
    checkedBoxes(form).forEach(function (box) { selection[box.name].push(box.value); });
    return selection;
  }

  function cardMatches(card, query, selection) {
    if (query && card.getAttribute('data-search').indexOf(query) === -1) return false;
    return filterNames.every(function (name) {
      var wanted = selection[name];
      return !wanted.length || wanted.indexOf(card.getAttribute('data-' + name)) !== -1;
    });
  }

  // Newest first; by pass rate, cards not graded yet go last and ties stay newest first.
  function compareCards(a, b, sort) {
    if (sort !== DEFAULT_SORT) {
      var passA = a.getAttribute('data-pass');
      var passB = b.getAttribute('data-pass');
      if (passA === '' && passB !== '') return 1;
      if (passB === '' && passA !== '') return -1;
      var difference = Number(passA) - Number(passB);
      if (difference !== 0) return sort === 'pass_asc' ? difference : -difference;
    }
    return Number(b.getAttribute('data-created')) - Number(a.getAttribute('data-created'));
  }

  function sortCards(grid, cards) {
    if (!sortSelect) return;
    var sort = sortSelect.value;
    var ordered = cards.slice().sort(function (a, b) { return compareCards(a, b, sort); });
    ordered.forEach(function (card) { grid.appendChild(card); });
  }

  function updateDropdownLabels() {
    dropdowns.forEach(function (dropdown) {
      var picked = checkedBoxes(dropdown).map(function (box) { return box.getAttribute('data-label'); });
      var text = 'Any';
      if (picked.length === 1) text = picked[0];
      if (picked.length > 1) text = picked[0] + ' +' + (picked.length - 1);
      dropdown.querySelector('[data-dropdown-value]').textContent = text;
      dropdown.toggleAttribute('data-active', picked.length > 0);
    });
  }

  function addChip(kind, label, onRemove) {
    var chip = document.createElement('button');
    chip.type = 'button';
    chip.className = 'cb-chip-remove';
    chip.setAttribute('aria-label', 'Remove filter ' + kind + ' ' + label);
    var kindText = document.createElement('span');
    kindText.className = 'font-normal';
    kindText.textContent = kind;
    chip.appendChild(kindText);
    chip.appendChild(document.createTextNode(' ' + label));
    chip.insertAdjacentHTML('beforeend', removeIcon);
    chip.addEventListener('click', function () {
      onRemove();
      update();
    });
    chipBox.appendChild(chip);
  }

  function renderChips() {
    chipBox.textContent = '';
    var query = search.value.trim();
    if (query) {
      addChip('Search', query, function () { search.value = ''; });
    }
    checkedBoxes(form).forEach(function (box) {
      addChip(box.getAttribute('data-kind'), box.getAttribute('data-label'), function () { box.checked = false; });
    });
    activeFilters.hidden = chipBox.children.length === 0;
  }

  // Replaces the filter parameters in `params` with the current ones, leaving any others alone.
  function withFilters(params) {
    managedParams.forEach(function (name) { params.delete(name); });
    var query = search.value.trim();
    if (query) params.set('q', query);
    checkedBoxes(form).forEach(function (box) { params.append(box.name, box.value); });
    if (sortSelect && sortSelect.value !== DEFAULT_SORT) params.set('sort', sortSelect.value);
    return params;
  }

  function syncUrl() {
    var text = withFilters(new URLSearchParams(window.location.search)).toString();
    history.replaceState(null, '', text ? '?' + text : window.location.pathname);
    document.querySelectorAll('[data-keep-filters] a[href]').forEach(function (link) {
      var url = new URL(link.href, window.location.href);
      var linkText = withFilters(url.searchParams).toString();
      link.setAttribute('href', url.pathname + (linkText ? '?' + linkText : ''));
    });
  }

  function update() {
    var grid = document.querySelector('[data-list-grid]');
    var cards = grid ? Array.prototype.slice.call(grid.querySelectorAll('[data-list-card]')) : [];
    var query = search.value.trim().toLowerCase();
    var selection = currentSelection();
    var shown = 0;
    cards.forEach(function (card) {
      var visible = cardMatches(card, query, selection);
      card.hidden = !visible;
      if (visible) shown += 1;
    });
    var shownCount = document.querySelector('[data-shown-count]');
    if (shownCount) shownCount.textContent = shown;
    var emptyState = document.querySelector('[data-empty-state]');
    if (emptyState) emptyState.hidden = shown !== 0 || cards.length === 0;
    updateDropdownLabels();
    renderChips();
    if (grid) sortCards(grid, cards);
    syncUrl();
  }

  function clearAll() {
    search.value = '';
    checkboxes.forEach(function (box) { box.checked = false; });
    update();
  }

  // The target finder narrows the visible options; group headings hide when nothing under them matches.
  function filterOptions(finder) {
    var dropdown = finder.closest('[data-dropdown]');
    var text = finder.value.trim().toLowerCase();
    dropdown.querySelectorAll('[data-option]').forEach(function (option) {
      option.hidden = text !== '' && option.getAttribute('data-search').indexOf(text) === -1;
    });
    dropdown.querySelectorAll('[data-option-group]').forEach(function (group) {
      group.hidden = !group.querySelector('[data-option]:not([hidden])');
    });
  }

  function closeDropdowns(except) {
    dropdowns.forEach(function (dropdown) {
      if (dropdown !== except) dropdown.open = false;
    });
  }

  form.addEventListener('submit', function (event) {
    event.preventDefault();
    update();
  });
  form.addEventListener('change', function (event) {
    if (event.target.matches('[data-option-finder]')) return;
    update();
  });
  search.addEventListener('input', update);

  form.querySelectorAll('[data-option-finder]').forEach(function (finder) {
    finder.addEventListener('input', function () { filterOptions(finder); });
  });

  dropdowns.forEach(function (dropdown) {
    dropdown.addEventListener('toggle', function () {
      if (!dropdown.open) return;
      closeDropdowns(dropdown);
      var finder = dropdown.querySelector('[data-option-finder]');
      if (finder) finder.focus();
    });
    dropdown.querySelector('[data-dropdown-done]').addEventListener('click', function () {
      dropdown.open = false;
    });
    dropdown.querySelector('[data-dropdown-clear]').addEventListener('click', function () {
      checkedBoxes(dropdown).forEach(function (box) { box.checked = false; });
      update();
    });
  });

  document.addEventListener('click', function (event) {
    closeDropdowns(event.target.closest('[data-dropdown]'));
    var clear = event.target.closest('[data-clear-all]');
    if (clear) {
      event.preventDefault();
      clearAll();
    }
  });
  document.addEventListener('keydown', function (event) {
    if (event.key === 'Escape') closeDropdowns(null);
  });
  // A live-refreshing list asks for the page as it is now filtered, not as it was first opened.
  document.body.addEventListener('htmx:configRequest', function (event) {
    if (event.detail.elt.hasAttribute('data-list-poll')) {
      event.detail.path = window.location.pathname + window.location.search;
    }
  });
  document.body.addEventListener('htmx:afterSwap', update);

  // The first redraw replaces the server-rendered chips with ones that can be removed.
  update();
})();
