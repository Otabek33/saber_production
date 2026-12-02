// Salaries: find a person in the month's payroll (opening their department), and the salary charts.
(function () {
  "use strict";

  var search = document.querySelector("[data-pr-search]");
  if (search) {
    search.addEventListener("input", function () {
      var text = search.value.trim().toLowerCase();
      document.querySelectorAll(".pr-line").forEach(function (row) {
        var hit = !text || row.dataset.prName.indexOf(text) !== -1;
        row.classList.toggle("show", Boolean(text) && hit);
        row.classList.toggle("d-none", Boolean(text) && !hit);
      });
      if (!text) document.querySelectorAll(".pr-line").forEach(function (row) { row.classList.remove("d-none"); });
    });
  }

  // A debt window opened from a person's row chooses that person.
  document.querySelectorAll("#debt-loan, #debt-repay").forEach(function (modal) {
    modal.addEventListener("show.bs.modal", function (event) {
      var button = event.relatedTarget;
      var select = modal.querySelector("select[name='employee']");
      if (!button || !select || button.dataset.debtEmployee === undefined) return;
      select.value = button.dataset.debtEmployee;
      if (window.jQuery) window.jQuery(select).trigger("change");
    });
  });

  if (!window.ApexCharts) return;
  var ru = document.documentElement.lang === "ru";
  var dark = document.documentElement.getAttribute("data-bs-theme") === "dark";
  var grid = { borderColor: dark ? "rgba(255,255,255,0.08)" : "rgba(0,0,0,0.08)", strokeDashArray: 3 };

  function short(value) {
    var abs = Math.abs(value);
    if (abs >= 1e9) return (value / 1e9).toFixed(2) + (ru ? " млрд" : "B");
    if (abs >= 1e6) return (value / 1e6).toFixed(1) + (ru ? " млн" : "M");
    if (abs >= 1e3) return (value / 1e3).toFixed(0) + (ru ? " тыс" : "K");
    return String(Math.round(value));
  }

  function data(id) {
    var element = document.getElementById(id);
    return element ? JSON.parse(element.textContent) : null;
  }

  var person = data("pr-chart-data");
  var personTarget = document.getElementById("pr-chart");
  if (person && personTarget && person.labels.length) {
    new ApexCharts(personTarget, {
      chart: { type: "area", height: 220, toolbar: { show: false }, fontFamily: "inherit", foreColor: "#adb0bb" },
      series: [{ name: ru ? "Оклад" : "Salary", data: person.values }],
      colors: ["#5d87ff"], stroke: { width: 3, curve: "stepline" },
      fill: { type: "gradient", gradient: { opacityFrom: 0.35, opacityTo: 0.02 } },
      dataLabels: { enabled: false }, markers: { size: 3 },
      xaxis: { categories: person.labels }, yaxis: { labels: { formatter: short } },
      tooltip: { theme: dark ? "dark" : "light", y: { formatter: function (v) { return Math.round(v).toLocaleString("ru-RU"); } } },
      grid: grid,
    }).render();
  }

  var departments = data("pr-departments-data");
  var departmentsTarget = document.getElementById("pr-departments-chart");
  if (departments && departmentsTarget && departments.labels.length) {
    new ApexCharts(departmentsTarget, {
      chart: { type: "bar", stacked: true, height: 260, toolbar: { show: false }, fontFamily: "inherit", foreColor: "#adb0bb" },
      series: departments.series,
      colors: ["#5d87ff", "#13deb9", "#ffae1f", "#fa896b", "#7460ee", "#539bff", "#adb5bd", "#2a3547"],
      plotOptions: { bar: { columnWidth: "55%", borderRadius: 2 } }, dataLabels: { enabled: false },
      xaxis: { categories: departments.labels }, yaxis: { labels: { formatter: short } },
      tooltip: { theme: dark ? "dark" : "light", shared: true, intersect: false,
        y: { formatter: function (v) { return Math.round(v).toLocaleString("ru-RU"); } } },
      legend: { position: "top", horizontalAlign: "left", fontSize: "11px" }, grid: grid,
    }).render();
  }
})();
