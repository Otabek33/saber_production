// «Сравнительный отчёт»: one button opens every section's lines, or closes them back to the totals.
(function () {
  "use strict";
  var button = document.querySelector("[data-cmp-toggle-all]");
  if (!button || !window.bootstrap) {
    return;
  }
  button.addEventListener("click", function () {
    var open = button.getAttribute("aria-expanded") !== "true";
    document.querySelectorAll(".cmp-line").forEach(function (row) {
      var collapse = window.bootstrap.Collapse.getOrCreateInstance(row, { toggle: false });
      if (open) {
        collapse.show();
      } else {
        collapse.hide();
      }
    });
    document.querySelectorAll(".cmp-section[data-bs-toggle]").forEach(function (section) {
      section.setAttribute("aria-expanded", open ? "true" : "false");
      section.classList.toggle("collapsed", !open);
    });
    button.setAttribute("aria-expanded", open ? "true" : "false");
    button.querySelector("[data-cmp-open-label]").classList.toggle("d-none", open);
    button.querySelector("[data-cmp-close-label]").classList.toggle("d-none", !open);
  });
})();
