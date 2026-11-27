// «Оборот»: groups fold to their subtotal, a search finds a code or a name, and "Totals only" hides the accounts.
// Which groups are open and the totals switch are remembered in this browser.
document.addEventListener("DOMContentLoaded", function () {
  "use strict";

  var card = document.querySelector("[data-turnover]");
  if (!card) return;

  // Each report remembers its own folds and switches (data-store: «turnover», «dtkt»).
  var PREFIX = card.dataset.store || "turnover";
  var STORE = PREFIX + ":open";
  var TOTALS = PREFIX + ":totals-only";
  var sections = Array.prototype.slice.call(card.querySelectorAll(".tv-section"));
  var search = card.querySelector("[data-tv-search]");
  var count = card.querySelector("[data-tv-count]");
  var empty = card.querySelector(".tv-empty");
  var totals = card.querySelector("[data-tv-totals]");

  // The second header row sticks just under the first, whatever height the desk names give it.
  var table = card.querySelector(".turnover-table");
  function measure() {
    var first = table.querySelector("thead tr");
    if (first) table.style.setProperty("--tv-head", first.getBoundingClientRect().height + "px");
  }
  measure();
  window.addEventListener("resize", measure);

  function read(key) {
    try { return window.localStorage.getItem(key); } catch (e) { return null; }
  }
  function write(key, value) {
    try { window.localStorage.setItem(key, value); } catch (e) { /* private window: not remembered */ }
  }

  // Groups are remembered by their name, so a month with other groups keeps the same ones open.
  var open = {};
  try { open = JSON.parse(read(STORE) || "{}") || {}; } catch (e) { open = {}; }

  function setOpen(section, isOpen, remember) {
    section.classList.toggle("collapsed", !isOpen);
    section.querySelector("[data-tv-toggle]").setAttribute("aria-expanded", isOpen ? "true" : "false");
    if (remember) {
      if (isOpen) open[section.dataset.label] = 1;
      else delete open[section.dataset.label];
      write(STORE, JSON.stringify(open));
    }
  }

  sections.forEach(function (section) {
    setOpen(section, !!open[section.dataset.label], false);
    // The whole group line folds it, not just its name.
    section.querySelector(".tv-group").addEventListener("click", function () {
      if (card.classList.contains("tv-searching")) return;
      setOpen(section, section.classList.contains("collapsed"), true);
    });
  });

  card.querySelector("[data-tv-expand]").addEventListener("click", function () {
    sections.forEach(function (section) { setOpen(section, true, true); });
  });
  card.querySelector("[data-tv-collapse]").addEventListener("click", function () {
    sections.forEach(function (section) { setOpen(section, false, true); });
  });

  // Search: show the rows that match, open their groups, hide groups with none; clearing restores the folds.
  function filter() {
    var words = search.value.trim().toLowerCase().split(/\s+/).filter(Boolean);
    var found = 0;
    card.classList.toggle("tv-searching", words.length > 0);
    sections.forEach(function (section) {
      var groupMatches = words.length && words.every(function (word) {
        return section.dataset.label.toLowerCase().indexOf(word) !== -1;
      });
      var hits = 0;
      section.querySelectorAll(".tv-row:not(.tv-sub)").forEach(function (row) {
        var text = row.dataset.search;
        var match = !words.length || groupMatches || words.every(function (word) { return text.indexOf(word) !== -1; });
        row.classList.toggle("tv-hidden", !match);
        if (match) hits += 1;
      });
      section.hidden = words.length > 0 && hits === 0;
      found += words.length ? hits : 0;
    });
    if (words.length) {
      count.hidden = false;
      count.textContent = count.dataset.template + " " + found;
    } else {
      count.hidden = true;
    }
    empty.hidden = !(words.length && found === 0);
  }
  count.dataset.template = search.getAttribute("data-found") || "";
  search.addEventListener("input", filter);
  search.addEventListener("keydown", function (event) {
    if (event.key === "Escape") { search.value = ""; filter(); }
  });

  // "/" focuses the search, as on many sites.
  document.addEventListener("keydown", function (event) {
    var tag = (event.target.tagName || "").toLowerCase();
    if (event.key === "/" && tag !== "input" && tag !== "textarea" && tag !== "select") {
      event.preventDefault();
      search.focus();
    }
  });

  function applyTotals() {
    card.classList.toggle("tv-totals-only", totals.checked);
    write(TOTALS, totals.checked ? "1" : "");
  }
  // "Hide empty rows": the rows without money this month out of the way (the same rows stay in every month).
  var EMPTY = PREFIX + ":hide-empty";
  var hideEmpty = card.querySelector("[data-tv-hide-empty]");
  function applyEmpty() {
    card.classList.toggle("tv-hide-empty", hideEmpty.checked);
    write(EMPTY, hideEmpty.checked ? "1" : "");
  }
  hideEmpty.checked = read(EMPTY) === "1";
  applyEmpty();
  hideEmpty.addEventListener("change", applyEmpty);

  if (totals) {  // «Дт-Кт» has no "Totals only"
    totals.checked = read(TOTALS) === "1";
    applyTotals();
    totals.addEventListener("change", applyTotals);
  }
});
