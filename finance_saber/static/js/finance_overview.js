// Finance dashboard: the year's revenue and profit, the bridge from revenue to net profit;
// and «Печать / PDF». All in USD; each bar or slice opens the page behind it.
(function () {
  "use strict";

  function data(id) {
    var element = document.getElementById(id);
    return element ? JSON.parse(element.textContent) : null;
  }

  var printButton = document.querySelector("[data-fo-print]");
  if (printButton) printButton.addEventListener("click", function () { window.print(); });
  if (!window.ApexCharts) return;

  var ru = document.documentElement.lang === "ru";
  var dark = document.documentElement.getAttribute("data-bs-theme") === "dark";
  var grid = { borderColor: dark ? "rgba(255,255,255,0.08)" : "rgba(0,0,0,0.08)", strokeDashArray: 3 };
  var base = { toolbar: { show: false }, fontFamily: "inherit", foreColor: "#adb0bb" };

  function short(value) {
    var abs = Math.abs(value);
    if (abs >= 1e6) return (value / 1e6).toFixed(1) + (ru ? " млн" : "M");
    if (abs >= 1e3) return (value / 1e3).toFixed(0) + (ru ? " тыс" : "K");
    return String(Math.round(value));
  }

  function dollars(value) {
    return "$ " + Math.round(value).toLocaleString("ru-RU");
  }

  // A year of revenue and profit
  var trend = data("finance-chart-data");
  var trendTarget = document.getElementById("finance-chart");
  if (trend && trendTarget && trend.labels.length) {
    new ApexCharts(trendTarget, {
      chart: Object.assign({ type: "line", height: 300 }, base),
      series: [
        { name: ru ? "Выручка" : "Revenue", type: "column", data: trend.revenue },
        { name: ru ? "Валовая прибыль" : "Gross profit", type: "line", data: trend.gross },
        { name: ru ? "Чистая прибыль" : "Net profit", type: "line", data: trend.net },
      ],
      colors: ["#5d87ff", "#13deb9", "#ffae1f"],
      stroke: { width: [0, 3, 3], curve: "smooth" },
      fill: { type: ["gradient", "solid", "solid"], gradient: { shade: "light", type: "vertical", opacityFrom: 0.95, opacityTo: 0.55 } },
      plotOptions: { bar: { columnWidth: "50%", borderRadius: 4 } },
      markers: { size: 3 },
      dataLabels: { enabled: false },
      xaxis: { categories: trend.labels.map(function (label, i) { return trend.sources[i] === "workbook" ? label + "*" : label; }) },
      yaxis: { labels: { formatter: short } },
      tooltip: { theme: dark ? "dark" : "light", shared: true, intersect: false, y: { formatter: dollars } },
      grid: grid,
      legend: { position: "top", horizontalAlign: "right" },
    }).render();
  }

  // From revenue to net profit: floating bars, totals in blue, what adds in green, what takes away in red
  var bridge = data("fo-bridge-data");
  var bridgeTarget = document.getElementById("fo-bridge");
  if (bridge && bridgeTarget && bridge.length) {
    var colors = { total: "#5d87ff", up: "#13deb9", down: "#fa896b" };
    new ApexCharts(bridgeTarget, {
      chart: Object.assign({
        type: "rangeBar", height: 320,
        events: { dataPointSelection: function (event, context, config) {
          var step = bridge[config.dataPointIndex];
          if (step && step.url) window.location.href = step.url;
        } },
      }, base),
      series: [{
        name: ru ? "Сумма" : "Amount",
        data: bridge.map(function (step) {
          var low = Math.min(step.start, step.end), high = Math.max(step.start, step.end);
          return { x: step.label, y: [low, high], fillColor: step.kind === "total" && step.end < 0 ? colors.down : colors[step.kind] };
        }),
      }],
      plotOptions: { bar: { horizontal: false, columnWidth: "60%", borderRadius: 3 } },
      dataLabels: {
        enabled: true,
        formatter: function (value, options) { return short(bridge[options.dataPointIndex].amount); },
        style: { fontSize: "11px", colors: ["#fff"] },
      },
      xaxis: { labels: { rotate: -30, trim: true, style: { fontSize: "11px" } } },
      yaxis: { labels: { formatter: short } },
      tooltip: {
        theme: dark ? "dark" : "light",
        custom: function (options) {
          var step = bridge[options.dataPointIndex];
          return '<div class="px-2 py-1"><b>' + step.label + "</b><br>" + (step.kind === "total" ? "" : (step.amount > 0 ? "+" : "")) +
            dollars(step.amount) + (step.kind === "total" ? "" : " → " + dollars(step.end)) + "</div>";
        },
      },
      grid: grid,
      states: { hover: { filter: { type: "darken", value: 0.9 } } },
    }).render();
    bridgeTarget.style.cursor = "pointer";
  }

})();
