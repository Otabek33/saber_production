// «Свод»: the chosen year month by month — revenue (bars), net profit (line), and the year before's revenue (dashed).
(function () {
  "use strict";

  var source = document.getElementById("sv-chart-data");
  var target = document.getElementById("sv-chart");
  if (!source || !target || !window.ApexCharts) return;
  var data = JSON.parse(source.textContent);
  var ru = document.documentElement.lang === "ru";
  var dark = document.documentElement.getAttribute("data-bs-theme") === "dark";
  var months = ru ? ["янв", "фев", "мар", "апр", "май", "июн", "июл", "авг", "сен", "окт", "ноя", "дек"]
    : ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"];

  function short(value) {
    var abs = Math.abs(value);
    if (abs >= 1e6) return (value / 1e6).toFixed(1) + (ru ? " млн" : "M");
    if (abs >= 1e3) return (value / 1e3).toFixed(0) + (ru ? " тыс" : "K");
    return String(Math.round(value));
  }

  var series = [
    { name: (ru ? "Выручка " : "Revenue ") + data.year, type: "column", data: data.revenue },
    { name: (ru ? "Чистая прибыль " : "Net profit ") + data.year, type: "line", data: data.net },
  ];
  var hasBefore = data.before.some(function (v) { return v !== null; });
  if (hasBefore) series.push({ name: (ru ? "Выручка " : "Revenue ") + data.previous, type: "line", data: data.before });

  new ApexCharts(target, {
    chart: { type: "line", height: 250, toolbar: { show: false }, fontFamily: "inherit", foreColor: "#adb0bb", zoom: { enabled: false } },
    series: series,
    colors: ["#5d87ff", "#13deb9", "#adb5bd"],
    stroke: { width: [0, 3, 2], curve: "smooth", dashArray: [0, 0, 5] },
    fill: { type: ["gradient", "solid", "solid"], gradient: { shade: "light", type: "vertical", opacityFrom: 0.95, opacityTo: 0.6 } },
    plotOptions: { bar: { columnWidth: "55%", borderRadius: 4 } },
    markers: { size: [0, 3, 0] },
    dataLabels: { enabled: false },
    xaxis: { categories: months },
    yaxis: { labels: { formatter: short } },
    tooltip: { theme: dark ? "dark" : "light", shared: true, intersect: false,
      y: { formatter: function (v) { return v === null || v === undefined ? "—" : "$ " + Math.round(v).toLocaleString("ru-RU"); } } },
    grid: { borderColor: dark ? "rgba(255,255,255,0.08)" : "rgba(0,0,0,0.08)", strokeDashArray: 3, padding: { left: 4, right: 4 } },
    legend: { position: "top", horizontalAlign: "left", fontSize: "11px" },
  }).render();
})();
