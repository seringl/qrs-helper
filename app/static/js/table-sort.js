/* Click-to-sort for tables that show all their rows at once.
   Mark a table with data-sortable. Every header with text becomes a sort
   button, except headers marked data-nosort. A cell's data-sort attribute,
   when present, is what it sorts by; otherwise its text. Numbers (with
   commas) sort as numbers, everything else as text. Empty cells, "—",
   "never" and "pending" stay at the bottom either way.
   Tables split into pages sort on the server instead (see library/_macros). */
(function () {
  "use strict";
  var EMPTY = { "": 1, "—": 1, "-": 1, "never": 1, "pending": 1 };
  var NUMBER = /^-?[\d,]*\.?\d+%?$/;
  // Same icon as library/_macros.html sort_icon: both carets when unsorted,
  // the up one for ascending, the down one for descending (CSS dims the rest)
  var ICON = '<svg class="sort-icon" viewBox="0 0 8 12" width="8" height="12" aria-hidden="true" ' +
    'focusable="false"><path class="sort-up" d="M4 0 8 5H0z"/><path class="sort-down" d="M4 12 0 7h8z"/></svg>';

  function cellValue(row, index) {
    var cell = row.cells[index];
    if (!cell) return "";
    var v = cell.hasAttribute("data-sort") ? cell.getAttribute("data-sort") : cell.textContent;
    return v.replace(/\s+/g, " ").trim();
  }

  function sortTable(table, index, th) {
    var body = table.tBodies[0];
    if (!body) return;
    var rows = Array.prototype.slice.call(body.rows);
    // Placeholder rows ("No links yet") span the whole table: leave them be
    var data = rows.filter(function (r) { return !(r.cells.length === 1 && r.cells[0].colSpan > 1); });
    var rest = rows.filter(function (r) { return data.indexOf(r) < 0; });
    var asc = th.getAttribute("aria-sort") !== "ascending";
    var values = data.map(function (r) { return cellValue(r, index); });
    var numeric = values.every(function (v) { return EMPTY[v.toLowerCase()] || NUMBER.test(v); });
    var order = data.map(function (r, i) { return { row: r, v: values[i], i: i }; });
    order.sort(function (a, b) {
      var ea = !!EMPTY[a.v.toLowerCase()], eb = !!EMPTY[b.v.toLowerCase()];
      if (ea || eb) return ea === eb ? a.i - b.i : (ea ? 1 : -1);
      var c = numeric
        ? parseFloat(a.v.replace(/[,%]/g, "")) - parseFloat(b.v.replace(/[,%]/g, ""))
        : a.v.localeCompare(b.v, undefined, { numeric: true, sensitivity: "base" });
      return (asc ? c : -c) || a.i - b.i;
    });
    order.forEach(function (o) { body.appendChild(o.row); });
    rest.forEach(function (r) { body.appendChild(r); });
    Array.prototype.forEach.call(table.tHead.rows[0].cells, function (h) {
      h.removeAttribute("aria-sort");
      var b = h.querySelector(".sort-link");
      if (b) b.classList.remove("sorted-asc", "sorted-desc");
    });
    th.setAttribute("aria-sort", asc ? "ascending" : "descending");
    th.querySelector(".sort-link").classList.add(asc ? "sorted-asc" : "sorted-desc");
  }

  function init(table) {
    if (!table.tHead || !table.tHead.rows.length) return;
    Array.prototype.forEach.call(table.tHead.rows[0].cells, function (th, index) {
      var label = th.textContent.trim();
      if (!label || th.hasAttribute("data-nosort") || th.querySelector("a, button, input")) return;
      var button = document.createElement("button");
      button.type = "button";
      button.className = "sort-link";
      button.title = "Sort by " + label.toLowerCase();
      while (th.firstChild) button.appendChild(th.firstChild);
      button.insertAdjacentHTML("beforeend", ICON);
      th.appendChild(button);
      button.addEventListener("click", function () { sortTable(table, index, th); });
    });
  }

  function start() {
    Array.prototype.forEach.call(document.querySelectorAll("table[data-sortable]"), init);
  }
  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", start);
  else start();
})();
