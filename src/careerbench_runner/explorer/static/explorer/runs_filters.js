/* Evaluation runs list: search, filter and sort the server-rendered run cards in place.
 *
 * The rules mirror explorer/runs_filters.py, which applies them to the first render: picks
 * within one dropdown are OR'd, the dropdowns and the search are AND'd. Option counts are
 * totals over every run and never change. The state is mirrored to the query string.
 */
(function () {
  'use strict';

  var form = document.querySelector('form[data-runs-filters]');
  if (!form) return;

  var DEFAULT_SORT = 'newest';
  var FILTER_NAMES = ['target', 'interface', 'status'];
  var grid = document.querySelector('[data-runs-grid]');
  var cards = Array.prototype.slice.call(grid.querySelectorAll('[data-run-card]'));
  var search = form.querySelector('input[name="q"]');
  var sortSelect = form.querySelector('select[name="sort"]');
  var dropdowns = Array.prototype.slice.call(form.querySelectorAll('[data-dropdown]'));
  var checkboxes = Array.prototype.slice.call(form.querySelectorAll('[data-dropdown] input[type="checkbox"]'));
  var activeFilters = form.querySelector('[data-active-filters]');
  var chipBox = form.querySelector('[data-active-chips]');
  var shownCount = document.querySelector('[data-shown-count]');
  var emptyState = document.querySelector('[data-empty-state]');
  var removeIcon = '<svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.5" stroke-linecap="round" aria-hidden="true"><path d="M6 6l12 12M18 6L6 18"></path></svg>';

  function checkedBoxes(container) {
    return Array.prototype.slice.call(container.querySelectorAll('input[type="checkbox"]:checked'));
  }

  function currentSelection() {
    var selection = {};
    FILTER_NAMES.forEach(function (name) { selection[name] = []; });
    checkedBoxes(form).forEach(function (box) { selection[box.name].push(box.value); });
    return selection;
  }

  function cardMatches(card, query, selection) {
    if (query && card.getAttribute('data-search').indexOf(query) === -1) return false;
    return FILTER_NAMES.every(function (name) {
      var wanted = selection[name];
      return !wanted.length || wanted.indexOf(card.getAttribute('data-' + name)) !== -1;
    });
  }

  // Newest first; by pass rate, runs not graded yet go last and ties stay newest first.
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

  function sortCards() {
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

  function syncUrl() {
    var params = new URLSearchParams();
    var query = search.value.trim();
    if (query) params.set('q', query);
    checkedBoxes(form).forEach(function (box) { params.append(box.name, box.value); });
    if (sortSelect.value !== DEFAULT_SORT) params.set('sort', sortSelect.value);
    var text = params.toString();
    history.replaceState(null, '', text ? '?' + text : window.location.pathname);
  }

  function update() {
    var query = search.value.trim().toLowerCase();
    var selection = currentSelection();
    var shown = 0;
    cards.forEach(function (card) {
      var visible = cardMatches(card, query, selection);
      card.hidden = !visible;
      if (visible) shown += 1;
    });
    shownCount.textContent = shown;
    emptyState.hidden = shown !== 0;
    updateDropdownLabels();
    renderChips();
    sortCards();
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
    var inside = event.target.closest('[data-dropdown]');
    closeDropdowns(inside);
  });
  document.addEventListener('keydown', function (event) {
    if (event.key === 'Escape') closeDropdowns(null);
  });

  document.querySelectorAll('[data-clear-all]').forEach(function (link) {
    link.addEventListener('click', function (event) {
      event.preventDefault();
      clearAll();
    });
  });

  // The first redraw replaces the server-rendered chips with ones that can be removed.
  update();
})();
