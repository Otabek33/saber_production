// Production and sales forms: long material, product and client lists become searchable (Select2).
(function () {
  "use strict";

  if (!(window.jQuery && jQuery.fn.select2)) return;

  function makeSearchable(root) {
    $(root).find("select[data-searchable]").each(function () {
      if (this.name && this.name.indexOf("__prefix__") !== -1) return; // empty formset template
      // data-tags="true": a value that isn't in the list can be typed in (e.g. a new client).
      $(this).select2({ width: "100%", language: document.documentElement.lang, tags: this.dataset.tags === "true" });
    });
  }

  makeSearchable(document);

  // Finished goods' opening balance: today's count fills the opening (count - books now); the
  // last column shows the stock after it.
  document.querySelectorAll("[data-opening-row]").forEach(function (row) {
    var books = Number(row.dataset.books) || 0;
    var counted = row.querySelector("[data-counted]");
    var opening = row.querySelector("[data-opening]");
    var after = row.querySelector("[data-stock-after]");
    function show() {
      var value = opening.value === "" ? 0 : Number(opening.value);
      after.textContent = (books + value).toLocaleString("ru-RU");
      after.classList.toggle("text-danger", books + value < 0);
    }
    counted.addEventListener("input", function () {
      if (counted.value === "") return;
      var worked = Number(counted.value) - books;
      opening.value = worked >= 0 ? worked : "";
      opening.classList.toggle("is-invalid", worked < 0);
      show();
    });
    opening.addEventListener("input", show);
    show();
  });

  // A receipt's currency: the rate shows for anything but UZS, and the amounts say their currency.
  document.querySelectorAll("[data-receipt-currency]").forEach(function (select) {
    function show() {
      document.querySelectorAll("[data-receipt-rate]").forEach(function (box) { box.hidden = select.value === "UZS"; });
      document.querySelectorAll("[data-currency-code]").forEach(function (label) { label.textContent = select.value; });
    }
    // An invoice in a foreign currency is an import: no VAT on it (the VAT is paid at customs, a landed cost
    // apart). Changing the currency sets the lines' VAT rate, and the rate of lines added later.
    function vatRates() {
      var rate = select.value && select.value !== "UZS" ? "0" : "12";
      document.querySelectorAll('select[data-line-role="vat-rate"]').forEach(function (rateSelect) {
        if (rateSelect.value === rate) return;
        rateSelect.value = rate;
        rateSelect.dispatchEvent(new Event("change", { bubbles: true }));
      });
      document.querySelectorAll("template").forEach(function (template) {
        template.content.querySelectorAll('select[data-line-role="vat-rate"] option').forEach(function (option) {
          if (option.value === rate) option.setAttribute("selected", ""); else option.removeAttribute("selected");
        });
      });
    }
    select.addEventListener("change", show);
    select.addEventListener("change", vatRates);
    show();
  });

  // Document lines priced per unit (receipts, supplier orders): quantity x price = amount, filled
  // as either is typed; typing the amount instead fills the price. The total sums the lines.
  function readNumber(input) {
    if (!input) return NaN;
    return parseFloat((input.value || "").replace(/[\s ']/g, "").replace(",", "."));
  }
  function setNumber(input, value, decimals) {
    // Up to ``decimals`` places, no trailing zeros; app.js then groups the digits.
    input.value = isFinite(value) ? String(parseFloat(value.toFixed(decimals))).replace(".", ",") : "";
    input.dispatchEvent(new Event("input", { bubbles: true }));
  }
  function lineTotal(body) {
    var total = document.querySelector('[data-lines-total="' + body.dataset.lines + '"]');
    if (!total) return;
    var sum = 0, any = false;
    body.querySelectorAll("tr:not([hidden])").forEach(function (row) {
      var amount = readNumber(row.querySelector('[data-line-role="amount"]'));
      if (amount > 0) { sum += amount; any = true; }
    });
    total.textContent = any
      ? sum.toLocaleString("ru-RU", { minimumFractionDigits: 2, maximumFractionDigits: 2 })
      : "—";
  }
  function sumOf(body, role, selector) {
    var cell = document.querySelector("[" + selector + '="' + body.dataset.lines + '"]');
    if (!cell) return;
    var sum = 0, any = false;
    body.querySelectorAll("tr:not([hidden])").forEach(function (row) {
      var value = readNumber(row.querySelector('[data-line-role="' + role + '"]'));
      if (value > 0) { sum += value; any = true; }
    });
    cell.textContent = any ? sum.toLocaleString("ru-RU", { minimumFractionDigits: 2, maximumFractionDigits: 2 }) : "—";
  }
  // A receipt line as on the invoice and in 1C: quantity × price without VAT = amount without VAT; with the
  // VAT % on it, the VAT and the total with VAT. Typing the total instead works the others back from it.
  function vatLine(row, role) {
    var field = function (name) { return row.querySelector('[data-line-role="' + name + '"]'); };
    var q = readNumber(field("quantity")), p = readNumber(field("price")), n = readNumber(field("net"));
    var a = readNumber(field("amount")), r = readNumber(field("vat-rate")) || 0;
    if (role === "amount") {
      if (!(a >= 0)) return;
      n = a * 100 / (100 + r);
      setNumber(field("net"), n, 2);
      if (q > 0) setNumber(field("price"), n / q, 4);
    } else {
      if (role === "net") {
        if (q > 0 && n >= 0) setNumber(field("price"), n / q, 4);
      } else if ((role === "quantity" || role === "price") && q > 0 && p >= 0 && field("price").value !== "") {
        n = q * p;
        setNumber(field("net"), n, 2);
      } else if (role === "quantity" && q > 0 && n > 0) {
        setNumber(field("price"), n / q, 4);
      }
      if (!(n >= 0)) return;
      a = n * (100 + r) / 100;
      setNumber(field("amount"), a, 2);
    }
    setNumber(field("vat"), Math.round(a * r / (100 + r) * 100) / 100, 2);
  }
  var settingLine = false;
  document.addEventListener("input", vatInput);
  document.addEventListener("change", vatInput);
  function vatInput(event) {
    var role = event.target.dataset && event.target.dataset.lineRole;
    if (!role || settingLine) return;
    var row = event.target.closest("tr");
    var body = event.target.closest("[data-lines]");
    if (!row || !body || !row.querySelector('[data-line-role="vat-rate"]')) return;
    if (event.type === "change" && role !== "vat-rate") return;
    settingLine = true;
    vatLine(row, role);
    settingLine = false;
    lineTotal(body);
    sumOf(body, "net", "data-lines-net");
    sumOf(body, "vat", "data-lines-vat");
  }
  document.addEventListener("input", function (event) {
    var role = event.target.dataset && event.target.dataset.lineRole;
    if (!role || settingLine) return;
    var row = event.target.closest("tr");
    var body = event.target.closest("[data-lines]");
    if (!row || !body || row.querySelector('[data-line-role="vat-rate"]')) return;
    var quantity = row.querySelector('[data-line-role="quantity"]');
    var price = row.querySelector('[data-line-role="price"]');
    var amount = row.querySelector('[data-line-role="amount"]');
    var q = readNumber(quantity), p = readNumber(price), a = readNumber(amount);
    settingLine = true;
    if ((role === "quantity" || role === "price") && q > 0 && p >= 0 && price.value !== "") {
      setNumber(amount, q * p, 2);
    } else if (role === "quantity" && q > 0 && a > 0 && price.value === "") {
      setNumber(price, a / q, 4);
    } else if (role === "amount" && q > 0) {
      if (a >= 0 && amount.value !== "") setNumber(price, a / q, 4);
    }
    settingLine = false;
    lineTotal(body);
  });
  document.querySelectorAll("[data-lines]").forEach(function (body) {
    lineTotal(body);
    sumOf(body, "net", "data-lines-net");
    sumOf(body, "vat", "data-lines-vat");
  });
  // A removed line leaves the total.
  document.addEventListener("click", function (event) {
    if (event.target.closest && event.target.closest("[data-remove-line]")) {
      var body = event.target.closest("[data-lines]");
      if (body) setTimeout(function () {
        lineTotal(body);
        sumOf(body, "net", "data-lines-net");
        sumOf(body, "vat", "data-lines-vat");
      }, 0);
    }
  });

  // A production defect needs its reason: the reason list shows once a defect is typed.
  function showReason(defect) {
    var reason = defect.closest("td") && defect.closest("td").querySelector("[data-defect-reason]");
    if (!reason) return;
    var amount = parseFloat((defect.value || "").replace(/\s/g, "").replace(",", "."));
    reason.hidden = !(amount > 0) && !reason.value;
  }
  document.addEventListener("input", function (event) {
    if (event.target.matches && event.target.matches('[data-calc="defect"]')) showReason(event.target);
  });
  document.querySelectorAll('[data-calc="defect"]').forEach(showReason);

  // "Add a line" (recipes, receipts): copies the formset's empty form. The button names the
  // formset prefix; its rows are in [data-lines="<prefix>"], the empty form in #<prefix>-empty-line.
  document.querySelectorAll("[data-add-line]").forEach(function (button) {
    var prefix = button.dataset.addLine;
    button.addEventListener("click", function () {
      var total = document.getElementById("id_" + prefix + "-TOTAL_FORMS");
      var template = document.getElementById(prefix + "-empty-line");
      var body = document.querySelector("[data-lines='" + prefix + "']");
      var index = Number(total.value);
      var row = document.createElement("tbody");
      row.innerHTML = template.innerHTML.replace(/__prefix__/g, index);
      var line = row.firstElementChild;
      body.appendChild(line);
      total.value = index + 1;
      makeSearchable(line);
      showUnits(line);
      numberLines(body);
      $(line).find("select[data-searchable]").first().select2("open"); // straight on to choosing
    });
  });

  // "Remove the line": the line is hidden and its DELETE set, so the formset skips it (forms
  // keep their numbers). The last line left is only cleared: a receipt always has one to fill.
  function numberLines(body) {
    var number = 0;
    $(body).children("tr").each(function () {
      if (!this.hidden) $(this).find("[data-line-number]").text(++number);
    });
  }
  document.querySelectorAll("[data-lines]").forEach(numberLines);
  $(document).on("click", "[data-remove-line]", function () {
    var row = this.closest("tr");
    var body = row.parentElement;
    var shown = $(body).children("tr").filter(function () { return !this.hidden; });
    if (shown.length > 1) {
      $(row).find("[data-delete]").val("on");
      row.hidden = true;
    } else {
      $(row).find("select").val(null).trigger("change");
      $(row).find("input:not([type=hidden])").val("");
    }
    numberLines(body);
  });

  // Receipt form: each line shows its material's unit.
  var units = document.getElementById("material-units");
  var unitOf = units ? JSON.parse(units.textContent) : {};
  function showUnits(root) {
    $(root).find("select[name$='-material']").each(function () {
      var cell = $(this).closest("tr").find("[data-unit]");
      var update = function () { cell.text(unitOf[this.value] || ""); }.bind(this);
      $(this).on("change", update);
      update();
    });
  }
  showUnits(document);

  // Documents whose lines come after their party (a receipt's supplier, a shipment's customer):
  // the lines appear once [data-choose-first] has a value.
  var party = document.querySelector("[data-choose-first]");
  if (party) {
    var lines = document.querySelector("[data-after-choice]");
    var reveal = function () {
      lines.hidden = !party.value;
    };
    $(party).on("change", reveal); // Select2 reports changes through jQuery
    reveal();
  }

  // Production calculation: recompute every line as norms, defects and quantities are typed,
  // the same way the server writes them off (see RunLine in production/models.py).
  var calculation = document.querySelector("[data-calculation]");
  if (calculation) {
    var materials = JSON.parse(document.getElementById("calc-materials").textContent);
    var volume = Number(calculation.dataset.volume);
    var formatter = function (digits) {
      return new Intl.NumberFormat(document.documentElement.lang || "ru", { maximumFractionDigits: digits });
    };
    var amount = formatter(4);
    var norm = formatter(10);

    // "0,04752", "0.04752" or a fraction like "1/12", as NormField reads them.
    var parse = function (text) {
      text = String(text || "").replace(/[\s  ']/g, "").replace(",", ".");
      var fraction = text.match(/^(\d+(?:\.\d+)?)\/(\d+(?:\.\d+)?)$/);
      if (fraction) return Number(fraction[2]) ? Number(fraction[1]) / Number(fraction[2]) : NaN;
      return text === "" ? NaN : Number(text);
    };
    var field = function (row, name) {
      return row.querySelector("[data-calc='" + name + "']");
    };
    var out = function (row, name, text) {
      var cell = row.querySelector("[data-calc-out='" + name + "']");
      if (cell) cell.textContent = text;
      return cell;
    };

    var recalc = function () {
      var quantity = parse(calculation.querySelector("[data-calc='quantity']").value) || 0;
      var brewed = parse(calculation.querySelector("[data-calc='batch']").value) || quantity;
      var litres = calculation.querySelector("[data-calc-out='litres']");
      litres.textContent = brewed ? amount.format(brewed * volume) : "—";
      var number = 0;
      calculation.querySelectorAll("[data-calc-line]").forEach(function (row) {
        var removed = row.querySelector("input[name$='-DELETE']");
        row.classList.toggle("opacity-50", Boolean(removed && removed.checked));
        number += 1;
        out(row, "number", number);
        var material = materials[field(row, "material").value];
        var entered = parse(field(row, "norm").value);
        var useField = field(row, "use");
        if (!material || isNaN(entered)) {
          ["basis", "per-unit", "use-note", "total", "loss"].forEach(function (name) { out(row, name, ""); });
          if (useField) useField.placeholder = "";
          return;
        }
        var raw = material.kind === "raw";
        out(row, "basis", raw ? calculation.dataset.basisRaw : calculation.dataset.basisUnit);
        var perUnit = raw ? (entered * volume) / 1000 : entered;
        var normUse = perUnit * (raw ? brewed : quantity);
        // The field shows the norm's use as its placeholder; a typed figure replaces it.
        var typed = useField ? parse(useField.value) : NaN;
        var edited = !isNaN(typed);
        var use = edited ? typed : normUse;
        if (useField) {
          useField.placeholder = amount.format(normUse);
          useField.classList.toggle("border-warning", edited);
        }
        var note = out(row, "use-note", edited
          ? calculation.dataset.editedNote.replace("{norm}", amount.format(normUse) + " " + material.unit)
          : material.unit);
        if (note) {
          note.classList.toggle("text-warning", edited);
          note.classList.toggle("text-muted", !edited);
        }
        var defect = parse(field(row, "defect").value) || 0;
        var allowed = parse(field(row, "allowed").value);
        if (isNaN(allowed)) allowed = 2;
        out(row, "per-unit", norm.format(perUnit));
        out(row, "total", amount.format(use + defect) + " " + material.unit);
        // Everything over the norm (more used than it says, and the defect), as % of the norm's use.
        var over = use + defect - normUse;
        var loss = normUse ? (over / normUse) * 100 : 0;
        var lossCell = out(row, "loss", Math.abs(over) > 1e-9 ? formatter(2).format(loss) + "%" : "—");
        lossCell.classList.toggle("text-danger", loss > allowed);
        lossCell.classList.toggle("text-success", loss < 0); // less used than the norm says
        lossCell.classList.toggle("fw-semibold", loss > allowed);
      });
    };

    // Select2 reports changes through jQuery, so listen there too.
    $(calculation).on("input change", recalc);
    recalc();

    var addCalcLine = document.querySelector("[data-calc-add-line]");
    if (addCalcLine) {
      addCalcLine.addEventListener("click", function () {
        var total = document.getElementById("id_lines-TOTAL_FORMS");
        var template = document.getElementById("calc-empty-line");
        var body = calculation.querySelector("[data-calc-lines]");
        var index = Number(total.value);
        var holder = document.createElement("tbody");
        holder.innerHTML = template.innerHTML.replace(/__prefix__/g, index);
        var line = holder.firstElementChild;
        body.appendChild(line);
        total.value = index + 1;
        makeSearchable(line);
        recalc();
      });
    }
  }

  // The production calculation's services: quantity = finished units × norm, at the chosen contractor's tariff
  // (calc-service-prices: {contractor: {service: UZS per unit without VAT}}).
  var serviceCard = document.querySelector("[data-calc-services]");
  if (serviceCard) {
    var prices = JSON.parse(document.getElementById("calc-service-prices").textContent || "{}");
    var units = document.getElementById("id_quantity");
    var contractor = document.getElementById("id_contractor");
    var note = serviceCard.querySelector("[data-service-note]");
    var format = function (value, digits) {
      return value.toLocaleString("ru-RU", { maximumFractionDigits: digits });
    };
    var showServices = function () {
      var made = Number(units && units.value) || 0;
      var own = (contractor && prices[contractor.value]) || {};
      var missing = false;
      serviceCard.querySelectorAll("[data-service]").forEach(function (row) {
        var quantity = made * Number(row.dataset.norm);
        var price = own[row.dataset.service];
        if (price === undefined) missing = true;
        row.querySelector('[data-service-out="quantity"]').textContent = made ? format(quantity, 3) : "—";
        row.querySelector('[data-service-out="price"]').textContent = price === undefined ? "—" : format(price, 2);
        row.querySelector('[data-service-out="total"]').textContent =
          price === undefined || !made ? "—" : format(quantity * price, 0);
      });
      if (note) note.hidden = !missing;
    };
    if (units) units.addEventListener("input", showServices);
    if (contractor) contractor.addEventListener("change", showServices);
    showServices();
  }
})();
