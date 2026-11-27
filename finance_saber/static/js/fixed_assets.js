// Fixed assets (reporting/fixed_assets.html): as a useful life or an initial cost is typed, the row's depreciation
// of the month and its value at the end are worked out at once — initial cost (else the value at the start plus what
// came in) ÷ months, never more than what is left; no life: the sheet's figure. Saving counts it everywhere.
(function () {
  "use strict";

  var labels = document.querySelector("[data-fa-labels]");
  if (!labels) return;

  function number(text) {
    var value = parseFloat(String(text || "").replace(/\s/g, "").replace(",", "."));
    return isNaN(value) ? null : value;
  }

  function money(value) {
    return value.toLocaleString("ru-RU", { minimumFractionDigits: 2, maximumFractionDigits: 2 });
  }

  function work(row) {
    var life = row.querySelector("input[name^='life-']");
    var cost = row.querySelector("input[name^='cost-']");
    if (!life) return;
    var months = number(life.value);
    var start = number(row.dataset.opening) + number(row.dataset.added);
    var left = start - number(row.dataset.disposed);
    var charge;
    var how;
    if (months && months > 0) {
      var base = cost && number(cost.value) !== null ? number(cost.value) : start;
      charge = Math.max(Math.min(base / months, left), 0);
      how = labels.dataset.life;
    } else {
      charge = number(row.dataset.sheet) || 0;
      how = charge ? labels.dataset.sheet : "";
    }
    charge = Math.round(charge * 100) / 100;
    var closing = left - charge;
    var quantity = number(row.dataset.quantity);
    row.querySelector("[data-fa-out='charge']").textContent = charge ? money(charge) : "";
    row.querySelector("[data-fa-out='how']").textContent = how + " · " + labels.dataset.unsaved;
    row.querySelector("[data-fa-out='closing']").textContent = money(closing);
    row.querySelector("[data-fa-out='price']").textContent = quantity ? money(closing / quantity) : "0,00";
    row.classList.add("table-warning");
  }

  document.querySelectorAll("[data-fa-row]").forEach(function (row) {
    row.querySelectorAll("input[name^='life-'], input[name^='cost-']").forEach(function (input) {
      input.addEventListener("input", function () { work(row); });
    });
  });
})();
