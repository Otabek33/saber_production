// A role's access page (users/role_edit.html): a section's actions as checkboxes.
// Any action ticks «view» (nothing can be done in a section that can't be seen); unticking «view» clears the row;
// «No access / Views / Works» set the row at once (Works: the section's standard actions, data-work).
(function () {
  "use strict";

  var form = document.querySelector("[data-role-form]");
  if (!form) {
    return;
  }

  function boxes(row) {
    return Array.prototype.slice.call(row.querySelectorAll("input[type=checkbox]"));
  }

  form.addEventListener("change", function (event) {
    var box = event.target;
    if (!box.matches || !box.matches("input[type=checkbox]")) {
      return;
    }
    var row = box.closest("[data-role-row]");
    var view = row.querySelector("[data-role-view]");
    if (box === view && !box.checked) {
      boxes(row).forEach(function (other) { other.checked = false; });
    } else if (box !== view && box.checked && view) {
      view.checked = true;
    }
  });

  form.addEventListener("click", function (event) {
    var button = event.target.closest("[data-role-set]");
    if (!button) {
      return;
    }
    var row = button.closest("[data-role-row]");
    var work = (row.getAttribute("data-work") || "").split(" ");
    var mode = button.getAttribute("data-role-set");
    boxes(row).forEach(function (box) {
      if (mode === "none") {
        box.checked = false;
      } else if (mode === "view") {
        box.checked = box.hasAttribute("data-role-view");
      } else {
        box.checked = work.indexOf(box.value) !== -1;
      }
    });
  });
})();
