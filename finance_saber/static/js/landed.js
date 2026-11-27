// Landed costs page (production/landed_cost.html): as the deliveries are ticked and the costs typed, the table
// at the bottom shows what each material gets — the same sharing out as production/landed.py — and what one
// unit comes to. The supplier chosen shows its receipts; the date brings its USD rate; choosing air freight or
// local transport shares by quantity.
(function () {
  var form = document.querySelector("[data-landed-form]");
  var source = document.getElementById("landed-data");
  if (!form || !source) return;
  var data = JSON.parse(source.textContent);
  var labels = document.querySelector("[data-landed-labels]").dataset;

  function num(input) {
    if (!input) return NaN;
    return parseFloat((input.value || "").replace(/[\s ']/g, "").replace(",", "."));
  }
  function money(value, digits) {
    if (!isFinite(value)) return "";
    return value.toLocaleString("ru-RU", { minimumFractionDigits: digits, maximumFractionDigits: digits });
  }
  function rateOn(day) {
    var found = null;
    for (var i = 0; i < data.rates.length; i++) {
      if (data.rates[i][0] <= day) found = data.rates[i][1];
      else break;
    }
    return found || (data.rates.length ? data.rates[0][1] : null);
  }
  function cell(text, cls) {
    var td = document.createElement("td");
    if (cls) td.className = cls;
    td.textContent = text;
    return td;
  }
  function th(text, cls) {
    var el = document.createElement("th");
    if (cls) el.className = cls;
    el.textContent = text;
    return el;
  }

  function recompute() {
    var day = (form.querySelector('input[name="head-date"]') || {}).value || "";
    var dayRate = rateOn(day);
    var typedRate = num(form.querySelector("[data-landed-rate]"));
    var lines = [];
    form.querySelectorAll("[data-landed-receipt]:checked").forEach(function (box) {
      var label = box.closest("[data-landed-pick]").dataset.label;
      (data.receipts[box.value] || []).forEach(function (line) { lines.push(Object.assign({ receipt: label }, line)); });
    });
    var costs = [];
    form.querySelectorAll("[data-landed-row]").forEach(function (row) {
      var kind = row.querySelector('[data-landed="kind"]').value;
      var amount = num(row.querySelector('[data-landed="amount"]'));
      if (!kind || !(amount > 0)) return;
      var currency = row.querySelector('[data-landed="currency"]').value;
      var rate = currency === "USD" && typedRate > 0 ? typedRate : dayRate;
      var usd = currency === "USD" ? amount : (rate ? amount / rate : NaN);
      var uzs = currency === "USD" ? (rate ? amount * rate : NaN) : amount;
      costs.push({ kind: kind, usd: usd, uzs: uzs, basis: row.querySelector('[data-landed="basis"]').value,
                   vat: kind === data.vat });
    });

    var head = form.querySelector("[data-landed-preview-head]");
    var body = form.querySelector("[data-landed-preview]");
    var foot = form.querySelector("[data-landed-preview-foot]");
    head.innerHTML = ""; body.innerHTML = ""; foot.innerHTML = "";
    if (!lines.length || !costs.length) {
      var empty = document.createElement("tr");
      empty.appendChild(cell(body.dataset.empty || "", "text-muted text-center py-3"));
      body.appendChild(empty);
      return;
    }
    // Each cost's parts: by value (the line's amount) or by quantity; by quantity when nothing has a value.
    costs.forEach(function (cost) {
      var weights = lines.map(function (line) { return cost.basis === "value" ? line.value : line.quantity; });
      var total = weights.reduce(function (a, b) { return a + b; }, 0);
      if (!total) {
        weights = lines.map(function (line) { return line.quantity; });
        total = weights.reduce(function (a, b) { return a + b; }, 0);
      }
      cost.parts = weights.map(function (weight) { return total ? weight / total : 0; });
    });

    var top = document.createElement("tr");
    [labels.material, labels.receipt].forEach(function (text) { top.appendChild(th(text)); });
    top.appendChild(th(labels.quantity, "num"));
    top.appendChild(th(labels.invoice, "num"));
    costs.forEach(function (cost) {
      top.appendChild(th(data.kinds[cost.kind] || cost.kind, "num" + (cost.vat ? " text-muted" : "")));
    });
    top.appendChild(th(labels.total, "num"));
    top.appendChild(th(labels.unitUsd, "num tv-total"));
    top.appendChild(th(labels.unitUzs, "num"));
    head.appendChild(top);

    var sums = { invoice: 0, total: 0, costs: costs.map(function () { return 0; }) };
    lines.forEach(function (line, index) {
      var tr = document.createElement("tr");
      tr.appendChild(cell(line.material));
      tr.appendChild(cell(line.receipt, "text-muted text-nowrap"));
      tr.appendChild(cell(money(line.quantity, 0) + " " + line.unit, "num text-nowrap"));
      tr.appendChild(cell(money(line.usd, 2), "num"));
      var extraUsd = 0, extraUzs = 0;
      costs.forEach(function (cost, c) {
        var usd = cost.usd * cost.parts[index];
        sums.costs[c] += usd;
        tr.appendChild(cell(money(usd, 2), "num" + (cost.vat ? " text-muted" : "")));
        if (!cost.vat) { extraUsd += usd; extraUzs += cost.uzs * cost.parts[index]; }
      });
      var total = (line.usd || 0) + extraUsd;
      sums.invoice += line.usd || 0;
      sums.total += total;
      tr.appendChild(cell(money(total, 2), "num fw-semibold"));
      tr.appendChild(cell(line.quantity ? money(total / line.quantity, 4) : "", "num tv-total fw-semibold"));
      tr.appendChild(cell(line.quantity ? money((line.value + extraUzs) / line.quantity, 2) : "", "num"));
      body.appendChild(tr);
    });
    var bottom = document.createElement("tr");
    bottom.className = "fw-semibold";
    var label = cell(labels.sum);
    label.colSpan = 3;
    bottom.appendChild(label);
    bottom.appendChild(cell(money(sums.invoice, 2), "num"));
    sums.costs.forEach(function (value) { bottom.appendChild(cell(money(value, 2), "num")); });
    bottom.appendChild(cell(money(sums.total, 2), "num"));
    bottom.appendChild(cell("", ""));
    bottom.appendChild(cell("", ""));
    foot.appendChild(bottom);
  }

  // Air freight and local transport go by the piece; the rest by value.
  form.addEventListener("change", function (event) {
    if (event.target.matches('[data-landed="kind"]')) {
      var basis = event.target.closest("[data-landed-row]").querySelector('[data-landed="basis"]');
      basis.value = data.byQuantity.indexOf(event.target.value) >= 0 ? "quantity" : "value";
    }
    recompute();
  });
  form.addEventListener("input", recompute);
  // The USD rate follows the date, from Справочники › Курсы валют, unless typed by hand.
  var dateInput = form.querySelector('input[name="head-date"]');
  var rateInput = form.querySelector("[data-landed-rate]");
  var autoRate = null;
  function fillRate() {
    if (!dateInput || !rateInput) return;
    var rate = rateOn(dateInput.value);
    var typed = rateInput.value.trim();
    if (rate && (!typed || (autoRate !== null && num(rateInput) === autoRate))) {
      rateInput.value = String(rate).replace(".", ",");
      rateInput.dispatchEvent(new Event("input", { bubbles: true }));
      autoRate = rate;
    }
  }
  if (dateInput) dateInput.addEventListener("change", fillRate);
  if (rateInput && rateInput.value.trim()) autoRate = num(rateInput) === rateOn(dateInput.value) ? num(rateInput) : null;
  fillRate();

  // Choosing the supplier shows its receipts; the ticked ones always stay in view.
  var supplier = form.querySelector("[data-landed-supplier]");
  function showReceipts() {
    var chosen = supplier ? supplier.value : "";
    var shown = 0;
    form.querySelectorAll("[data-landed-pick]").forEach(function (row) {
      var ticked = row.querySelector("input").checked;
      row.hidden = !(ticked || (chosen && row.dataset.supplier === chosen) || chosen === "all");
      if (!row.hidden) shown += 1;
    });
    var empty = form.querySelector("[data-landed-picks-empty]");
    if (empty) empty.hidden = shown > 0;
  }
  if (supplier) supplier.addEventListener("change", showReceipts);
  showReceipts();

  // Each row's «Paid to» gets the companies from the one list the page sends, keeping its choice.
  var companies = document.querySelector("[data-landed-companies]");
  if (companies) {
    form.querySelectorAll("select[data-landed-company]").forEach(function (select) {
      var chosen = select.value;
      Array.prototype.forEach.call(companies.options, function (option) {
        if (option.value !== chosen) select.appendChild(option.cloneNode(true));
      });
      select.value = chosen;
    });
  }
  var body = form.querySelector("[data-landed-preview]");
  body.dataset.empty = body.textContent.trim();
  recompute();
})();
