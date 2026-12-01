// Editing an operation: the card on the right shows what it will be once saved, as you type — its type, amount and
// currency (from the account), the sum in dollars at the rate, date, category and counterparty; the save bar says
// when something has changed. js/cashbook.js filters the categories and shows the transfer fields.
(function () {
  "use strict";
  var form = document.querySelector("[data-operation-edit]");
  if (!form) {
    return;
  }
  var preview = document.querySelector("[data-op-preview]");
  var $ = window.jQuery;

  function one(selector) {
    return document.querySelector(selector);
  }

  function number(text) {
    // As MoneyField reads it: spaces aside; with both "," and ".", the last is the decimal separator.
    var value = String(text || "").replace(/[\s ]/g, "");
    if (!value) return null;
    var comma = value.lastIndexOf(","), dot = value.lastIndexOf(".");
    if (comma > -1 && dot > -1) {
      value = comma > dot ? value.replace(/\./g, "").replace(",", ".") : value.replace(/,/g, "");
    } else if (comma > -1) {
      value = /,\d{1,2}$/.test(value) ? value.replace(",", ".") : value.replace(/,/g, "");
    }
    var parsed = parseFloat(value);
    return isNaN(parsed) ? null : parsed;
  }

  function money(value, digits) {
    return value
      .toLocaleString("ru-RU", { minimumFractionDigits: digits, maximumFractionDigits: digits })
      .replace(/[\s  ]/g, " ");
  }

  function selectedText(select) {
    if (!select) return "—";
    var option = select.selectedOptions ? select.selectedOptions[0] : null;
    return option && option.value ? option.textContent.trim() : "—";
  }

  function currencyOf(element) {
    if (!element) return "UZS";
    if (element.tagName === "SELECT") {
      var option = element.selectedOptions[0];
      return (option && option.dataset.currency) || "UZS";
    }
    return element.dataset.currency || "UZS";
  }

  var KIND = {
    income: { icon: "solar:arrow-left-down-line-duotone", sign: "+" },
    expense: { icon: "solar:arrow-right-up-line-duotone", sign: "−" },
    transfer: { icon: "solar:transfer-horizontal-line-duotone", sign: "" },
  };
  var initial = new FormData(form);

  function update() {
    var kindInput = form.querySelector("[data-operation-kind]:checked");
    var kind = kindInput ? kindInput.value : "";
    var label = kindInput ? form.querySelector('label[for="' + kindInput.id + '"] .op-kind-label') : null;
    var account = form.querySelector("[data-op-account]");
    var currency = currencyOf(account);
    var amount = number((form.querySelector("[data-op-amount]") || {}).value);
    var rate = number((form.querySelector("[data-op-rate]") || {}).value);

    one("[data-op-currency]").textContent = currency;
    var toAccount = form.querySelector("[data-op-to-account]");
    if (toAccount && one("[data-op-to-currency]")) {
      one("[data-op-to-currency]").textContent = toAccount.value ? currencyOf(toAccount) : "—";
    }

    preview.className = preview.className.replace(/\bop-preview-(income|expense|transfer)\b/g, "").trim();
    if (kind) preview.classList.add("op-preview-" + kind);
    one("[data-op-preview-kind]").textContent = label ? label.textContent.trim() : "—";
    var icon = one("[data-op-preview-icon] iconify-icon");
    if (icon && KIND[kind]) icon.setAttribute("icon", KIND[kind].icon);
    var where = account && account.tagName === "SELECT" ? selectedText(account) : currency;
    if (kind === "transfer" && toAccount && toAccount.value) where += " → " + selectedText(toAccount);
    one("[data-op-preview-account]").textContent = where;
    one("[data-op-preview-amount]").textContent =
      amount === null ? "—" : (KIND[kind] ? KIND[kind].sign : "") + money(amount, 2) + " " + currency;

    var converted = "";
    if (amount !== null && rate) {
      converted = currency === "USD" ? "≈ " + money(amount * rate, 0) + " UZS" : currency === "UZS" ? "≈ $ " + money(amount / rate, 2) : "";
    }
    one("[data-op-preview-converted]").textContent = converted;
    var convertedHint = one("[data-op-converted]");
    if (convertedHint) convertedHint.textContent = converted;

    var date = form.querySelector("[data-op-date]");
    if (date && date.value) {
      var parts = date.value.split("-");
      one("[data-op-preview-date]").textContent = parts[2] + "." + parts[1] + "." + parts[0];
    }
    one("[data-op-preview-category]").textContent = selectedText(form.querySelector("[data-op-category]"));
    var who = one("[data-op-preview-who]");
    if (who) who.textContent = selectedText(form.querySelector("[data-op-who]"));

    var note = form.querySelector("[data-op-note]");
    if (note) one("[data-op-note-count]").textContent = note.value.length + " / 500";

    var now = new FormData(form), changed = false;
    now.forEach(function (value, key) {
      if (key !== "csrfmiddlewaretoken" && initial.get(key) !== value) changed = true;
    });
    var hint = one("[data-op-dirty-hint]");
    if (hint) {
      hint.textContent = changed ? hint.dataset.changed : hint.dataset.clean;
      hint.classList.toggle("text-warning", changed);
      hint.classList.toggle("text-muted", !changed);
    }
  }

  var hint = one("[data-op-dirty-hint]");
  if (hint) hint.dataset.clean = hint.textContent;
  // Amounts read in thousands: "24 000 000,00" — as they are typed back (MoneyField ignores the spaces).
  form.querySelectorAll("[data-op-amount], [data-op-to-amount], [data-op-rate]").forEach(function (input) {
    function tidy() {
      var value = number(input.value);
      if (value !== null) input.value = money(value, 2);
    }
    input.addEventListener("blur", tidy);
    tidy();
  });
  initial = new FormData(form);
  form.addEventListener("input", update);
  form.addEventListener("change", update);
  if ($) {
    $(form).find("select").on("change", update); // Select2 changes come as jQuery events
  }
  update();
})();
