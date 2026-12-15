/* Interactive charts on the Library link page.
 *
 * Hover (or tap) any day or month for its exact click count.
 * Drag across a chart to zoom into that range, Shift+drag to pan,
 * Ctrl/⌘ + scroll or pinch to zoom, double-click or "Reset" to undo.
 * Uses chartjs-plugin-zoom, which registers itself with Chart.js.
 */
(function () {
  "use strict";

  const data = JSON.parse(document.getElementById("library-chart-data").textContent);
  const NAVY = "#1E395E";
  const nf = new Intl.NumberFormat();

  function parseDay(iso) {            // "2026-12-15" -> local Date, no TZ shift
    const [y, m, d] = iso.split("-").map(Number);
    return new Date(y, m - 1, d);
  }
  function parseMonth(ym) {           // "2026-12"
    const [y, m] = ym.split("-").map(Number);
    return new Date(y, m - 1, 1);
  }
  const fmtDayLong = new Intl.DateTimeFormat(undefined, { weekday: "short", year: "numeric", month: "short", day: "numeric" });
  const fmtDayShort = new Intl.DateTimeFormat(undefined, { month: "short", day: "numeric" });
  const fmtDayRange = new Intl.DateTimeFormat(undefined, { year: "numeric", month: "short", day: "numeric" });
  const fmtMonthLong = new Intl.DateTimeFormat(undefined, { year: "numeric", month: "long" });
  const fmtMonthShort = new Intl.DateTimeFormat(undefined, { year: "numeric", month: "short" });

  const clicks = (n) => nf.format(n) + (n === 1 ? " click" : " clicks");

  function zoomOptions(onChange) {
    return {
      limits: { x: { min: "original", max: "original", minRange: 2 } },
      pan: { enabled: true, mode: "x", modifierKey: "shift", onPanComplete: onChange },
      zoom: {
        mode: "x",
        drag: { enabled: true, threshold: 8, backgroundColor: "rgba(30,57,94,.15)", borderColor: NAVY, borderWidth: 1 },
        wheel: { enabled: true, modifierKey: "ctrl" },
        pinch: { enabled: true },
        onZoomComplete: onChange,
      },
    };
  }

  function baseOptions(tooltipTitle, tickLabel, onChange) {
    return {
      maintainAspectRatio: false,
      animation: false,
      interaction: { mode: "index", intersect: false },
      plugins: {
        legend: { display: false },
        tooltip: {
          displayColors: false,
          callbacks: {
            title: (items) => tooltipTitle(items[0].label),
            label: (item) => clicks(item.parsed.y),
          },
        },
        zoom: zoomOptions(onChange),
      },
      scales: {
        x: {
          grid: { display: false },
          ticks: {
            autoSkip: true,
            maxRotation: 0,
            callback: function (value) { return tickLabel(this.getLabelForValue(value)); },
          },
        },
        y: { beginAtZero: true, ticks: { precision: 0 } },
      },
    };
  }

  // Sum of the points the chart currently shows, for the line under it.
  function visibleSummary(chart, describe) {
    const x = chart.scales.x;
    const lo = Math.max(0, Math.ceil(x.min));
    const hi = Math.min(chart.data.labels.length - 1, Math.floor(x.max));
    const values = chart.data.datasets[0].data;
    let total = 0;
    for (let i = lo; i <= hi; i++) total += values[i];
    return describe(chart.data.labels[lo], chart.data.labels[hi]) + ": " + clicks(total);
  }

  function wire(chart, prefix, describe) {
    const summary = document.getElementById(prefix + "-summary");
    const reset = document.getElementById(prefix + "-reset");
    const update = () => {
      if (summary) summary.textContent = visibleSummary(chart, describe);
      if (reset) reset.disabled = !chart.isZoomedOrPanned();
    };
    if (reset) reset.addEventListener("click", () => { chart.resetZoom(); chart._libraryAfterReset(); });
    chart.canvas.addEventListener("dblclick", () => { chart.resetZoom(); chart._libraryAfterReset(); });
    chart._libraryUpdate = update;
    chart._libraryAfterReset = update;
    update();
    return update;
  }

  // ── Clicks by month (lifetime) ──────────────────────────────────────
  let monthlyChart;
  monthlyChart = new Chart(document.getElementById("monthly"), {
    type: "bar",
    data: {
      labels: data.monthly_labels,
      datasets: [{ label: "Clicks", data: data.monthly_values, backgroundColor: NAVY, hoverBackgroundColor: "#3b6aa8" }],
    },
    options: baseOptions(
      (ym) => fmtMonthLong.format(parseMonth(ym)),
      (ym) => fmtMonthShort.format(parseMonth(ym)),
      () => monthlyChart && monthlyChart._libraryUpdate()
    ),
  });
  wire(monthlyChart, "monthly", (a, b) =>
    a === b ? fmtMonthLong.format(parseMonth(a))
            : fmtMonthLong.format(parseMonth(a)) + " – " + fmtMonthLong.format(parseMonth(b)));

  // ── Clicks by day (lifetime, opens on the last 90 days) ─────────────
  const n = data.daily_labels.length;
  let dailyChart;
  dailyChart = new Chart(document.getElementById("daily"), {
    type: "line",
    data: {
      labels: data.daily_labels,
      datasets: [{
        label: "Clicks", data: data.daily_values,
        borderColor: NAVY, backgroundColor: "rgba(30,57,94,.10)", fill: true,
        tension: 0, pointRadius: n <= 120 ? 2 : 0, pointHoverRadius: 5, pointHoverBackgroundColor: NAVY,
      }],
    },
    options: baseOptions(
      (iso) => fmtDayLong.format(parseDay(iso)),
      (iso) => fmtDayShort.format(parseDay(iso)),
      () => { dailyChart && dailyChart._libraryUpdate(); markRange(null); }
    ),
  });
  const describeDays = (a, b) =>
    a === b ? fmtDayRange.format(parseDay(a))
            : fmtDayRange.format(parseDay(a)) + " – " + fmtDayRange.format(parseDay(b));
  wire(dailyChart, "daily", describeDays);

  // Range buttons: 30 days, 90 days, 1 year, All.
  const rangeButtons = document.querySelectorAll("[data-daily-range]");
  function markRange(active) {
    rangeButtons.forEach((b) => b.classList.toggle("active", b === active));
  }
  function showLast(days, button) {
    if (!days || days >= n) {
      dailyChart.resetZoom("none");
    } else {
      dailyChart.zoomScale("x", { min: n - days, max: n - 1 }, "none");
    }
    dailyChart._libraryUpdate();
    markRange(button);
  }
  rangeButtons.forEach((b) =>
    b.addEventListener("click", () => showLast(parseInt(b.dataset.dailyRange, 10), b)));
  // Reset and double-click on the daily chart go back to the full lifetime.
  dailyChart._libraryAfterReset = () => {
    dailyChart._libraryUpdate();
    markRange(document.querySelector('[data-daily-range="0"]'));
  };

  // Open on the last 90 days when there is more history than that.
  const start = document.querySelector('[data-daily-range="90"]');
  if (n > 90) showLast(90, start);
  else markRange(document.querySelector('[data-daily-range="0"]'));
})();
