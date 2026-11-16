/* Bench browse pages: filter, search and sort the server-rendered cards in place.
 *
 * The matching rule mirrors content/labels.py: an empty group includes everything, any value
 * matches within a group, and every used group must match. A facet's count is how many cards
 * would show if that option were ticked, counting every other group's filter. The state is
 * mirrored to the query string, which the server reads for the first render.
 */
(function () {
  'use strict';

  var form = document.querySelector('form[data-facets]');
  if (!form) return;

  var cards = Array.prototype.slice.call(form.querySelectorAll('[data-card]'));
  var grid = form.querySelector('[data-card-grid]');
  var search = form.querySelector('input[name="q"]');
  var drafts = form.querySelector('input[name="drafts"]');
  var sortInput = form.querySelector('[data-sort-input]');
  var sortButtons = Array.prototype.slice.call(form.querySelectorAll('[data-sort]'));
  var facetInputs = Array.prototype.slice.call(form.querySelectorAll('[data-facet] input[type="checkbox"]'));
  var chipBox = form.querySelector('[data-active-chips]');
  var clearAll = form.querySelector('[data-clear-all]');
  var shownCount = form.querySelector('[data-shown-count]');
  var totalCount = form.querySelector('[data-total-count]');
  var emptyState = form.querySelector('[data-empty-state]');
  var defaultSort = form.getAttribute('data-default-sort') || '';
  var filterPanel = form.querySelector('[data-filter-panel]');
  var activeCount = form.querySelector('[data-filter-active]');

  // The filters sit beside the results from 1024px up and are always open there. On narrower
  // windows they fold into one "Filters" row above the results, so the results come first.
  // Without JavaScript the panel stays open, as before.
  if (filterPanel && window.matchMedia) {
    var wide = window.matchMedia('(min-width: 1024px)');
    var syncPanel = function () { filterPanel.open = wide.matches; };
    syncPanel();
    if (wide.addEventListener) wide.addEventListener('change', syncPanel);
    else if (wide.addListener) wide.addListener(syncPanel);
  }

  var labelsByCard = new Map();
  cards.forEach(function (card) {
    labelsByCard.set(card, JSON.parse(card.getAttribute('data-labels') || '{}'));
  });

  function currentSelection() {
    var selection = {};
    facetInputs.forEach(function (input) {
      if (!input.checked) return;
      if (!selection[input.name]) selection[input.name] = [];
      selection[input.name].push(input.value);
    });
    return selection;
  }

  function matches(labels, selection, skipDimension) {
    return Object.keys(selection).every(function (dimension) {
      if (dimension === skipDimension) return true;
      var wanted = selection[dimension];
      if (!wanted.length) return true;
      var values = labels[dimension] || [];
      return values.some(function (value) { return wanted.indexOf(value) !== -1; });
    });
  }

  function inPool(card, query) {
    var isDraft = card.getAttribute('data-draft') === 'true';
    if (isDraft && !(drafts && drafts.checked)) return false;
    if (!query) return true;
    return card.getAttribute('data-search').indexOf(query) !== -1;
  }

  function updateCounts(pool, selection) {
    facetInputs.forEach(function (input) {
      var count = pool.filter(function (card) {
        var labels = labelsByCard.get(card);
        var values = labels[input.name] || [];
        return values.indexOf(input.value) !== -1 && matches(labels, selection, input.name);
      }).length;
      var row = input.closest('.cb-facet');
      row.querySelector('[data-facet-count]').textContent = count;
      row.setAttribute('data-empty', count ? 'false' : 'true');
    });
  }

  function renderChips() {
    chipBox.textContent = '';
    var any = 0;
    facetInputs.forEach(function (input) {
      if (!input.checked) return;
      any += 1;
      var chip = document.createElement('button');
      chip.type = 'button';
      chip.className = 'cb-chip-remove';
      chip.setAttribute('aria-label', 'Remove filter ' + input.getAttribute('data-label'));
      chip.textContent = input.getAttribute('data-label');
      chip.insertAdjacentHTML('beforeend', '<svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.5" stroke-linecap="round" aria-hidden="true"><path d="M6 6l12 12M18 6L6 18"></path></svg>');
      chip.addEventListener('click', function () {
        input.checked = false;
        update();
      });
      chipBox.appendChild(chip);
    });
    if (clearAll) clearAll.hidden = !any;
    if (activeCount) activeCount.textContent = any ? '(' + any + ' active)' : '';
  }

  function sortCards() {
    if (!sortInput) return;
    var key = 'data-sort-' + sortInput.value;
    var ordered = cards.slice().sort(function (a, b) {
      if (sortInput.value !== 'name') {
        var byRank = Number(a.getAttribute(key)) - Number(b.getAttribute(key));
        if (byRank !== 0) return byRank;
      }
      return a.getAttribute('data-name').localeCompare(b.getAttribute('data-name'));
    });
    ordered.forEach(function (card) { grid.appendChild(card); });
  }

  function syncUrl(selection, query) {
    var params = new URLSearchParams();
    Object.keys(selection).forEach(function (dimension) {
      selection[dimension].forEach(function (value) { params.append(dimension, value); });
    });
    if (query) params.set('q', query);
    if (sortInput && sortInput.value !== defaultSort) params.set('sort', sortInput.value);
    if (drafts && drafts.checked) params.set('drafts', '1');
    var text = params.toString();
    history.replaceState(null, '', text ? '?' + text : window.location.pathname);
  }

  function update() {
    var selection = currentSelection();
    var query = (search ? search.value : '').trim().toLowerCase();
    var pool = cards.filter(function (card) { return inPool(card, query); });
    var shown = 0;
    cards.forEach(function (card) {
      var visible = pool.indexOf(card) !== -1 && matches(labelsByCard.get(card), selection, null);
      card.hidden = !visible;
      if (visible) shown += 1;
    });
    shownCount.textContent = shown;
    totalCount.textContent = cards.filter(function (card) { return inPool(card, ''); }).length;
    emptyState.hidden = shown !== 0;
    updateCounts(pool, selection);
    renderChips();
    sortCards();
    syncUrl(selection, query);
  }

  form.addEventListener('change', update);
  form.addEventListener('submit', function (event) {
    event.preventDefault();
    update();
  });
  if (search) search.addEventListener('input', update);

  sortButtons.forEach(function (button) {
    button.addEventListener('click', function (event) {
      event.preventDefault();
      sortInput.value = button.getAttribute('data-sort');
      sortButtons.forEach(function (other) {
        other.setAttribute('aria-pressed', other === button ? 'true' : 'false');
      });
      update();
    });
  });

  if (clearAll) {
    clearAll.addEventListener('click', function () {
      facetInputs.forEach(function (input) { input.checked = false; });
      update();
    });
  }

  // The first redraw replaces the server-rendered chips with wired-up ones.
  update();
})();
