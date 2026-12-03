// Shared client code: range selector, comparison chart, sortable tables, heatmap toggle.
(function () {
  const FONT = '"Plex Thai", "Noto Sans Thai", "Segoe UI", system-ui, sans-serif';
  if (window.Chart) Chart.defaults.font.family = FONT;
  const RANGES = { "1W": 7, "1M": 30, "3M": 91, "YTD": "ytd", "1Y": 365, "ALL": null };

  function startIndex(dates, key) {
    if (!dates.length) return 0;
    const lastDate = new Date(dates[dates.length - 1] + "T00:00:00Z");
    let from;
    if (RANGES[key] === null) return 0;
    if (RANGES[key] === "ytd") from = new Date(Date.UTC(lastDate.getUTCFullYear(), 0, 1));
    else from = new Date(lastDate.getTime() - RANGES[key] * 864e5);
    const iso = from.toISOString().slice(0, 10);
    // last point on or before the range start, so the return covers the whole range
    let i = 0;
    for (let k = 0; k < dates.length; k++) if (dates[k] <= iso) i = k;
    return i;
  }
  function rel(vals, i0) {
    let base = null;
    for (let k = i0; k < vals.length && base == null; k++) if (vals[k] != null) base = vals[k];
    return vals.slice(i0).map((v) => (v == null || base == null ? null : (v / base - 1) * 100));
  }
  function pctText(x) {
    if (x == null || Number.isNaN(x)) return "–";
    const v = Math.abs(x) < 0.005 ? 0 : x;
    return (v > 0 ? "+" : v < 0 ? "−" : "") + Math.abs(v).toFixed(2) + "%";
  }
  function cls(x) { return x == null ? "" : x > 0.005 ? "up" : x < -0.005 ? "down" : ""; }

  // series: [{d, s, b, i}], el: canvas id, cards: {s: el, b: el, i: el}
  window.HT = {
    comparison(canvasId, series, opts = {}) {
      const dates = series.map((p) => p.d);
      const sets = [
        { key: "s", label: "พอร์ตของเรา", color: "#0f7b5f", width: 2.2 },
        { key: "b", label: opts.benchName || "ซื้อแล้วถือ (benchmark)", color: "#e0a43a", width: 1.8 },
        { key: "i", label: opts.indexName || "ดัชนีตลาด", color: "#5ab4e5", width: 1.8 },
      ].filter((s) => series.some((p) => p[s.key] != null));
      const chart = new Chart(document.getElementById(canvasId), {
        type: "line",
        data: { labels: [], datasets: sets.map((s) => ({ label: s.label, data: [], borderColor: s.color, borderWidth: s.width,
          pointRadius: 0, tension: .15, spanGaps: true })) },
        options: {
          maintainAspectRatio: false, animation: false, interaction: { mode: "index", intersect: false },
          plugins: { legend: { display: false },
            tooltip: { callbacks: { label: (c) => `${c.dataset.label}: ${pctText(c.parsed.y)}` } } },
          scales: {
            y: { grid: { color: "#eef0f3" }, border: { display: false },
                 ticks: { callback: (v) => Number(v).toFixed(Math.abs(v) < 10 ? 1 : 0) + "%", color: "#8a919c", font: { family: FONT, size: 11 } } },
            x: { grid: { display: false }, border: { color: "#e7e9ee" },
                 ticks: { maxTicksLimit: opts.compact ? 4 : 9, color: "#8a919c", font: { family: FONT, size: 11 } } },
          },
        },
      });
      function apply(key) {
        const i0 = startIndex(dates, key);
        chart.data.labels = dates.slice(i0);
        sets.forEach((s, n) => (chart.data.datasets[n].data = rel(series.map((p) => p[s.key]), i0)));
        const few = chart.data.labels.length < 3;
        chart.data.datasets.forEach((ds) => (ds.pointRadius = few ? 3 : 0));
        chart.update();
        // update the comparison cards for this range
        sets.forEach((s, n) => {
          const el = document.querySelector(`[data-range-ret="${opts.scope || ""}${s.key}"]`);
          if (!el) return;
          const data = chart.data.datasets[n].data.filter((x) => x != null);
          const v = data.length ? data[data.length - 1] : null;
          el.textContent = pctText(v);
          el.className = "val " + cls(v);
        });
        document.querySelectorAll(`[data-range-label="${opts.scope || ""}"]`).forEach((el) => (el.textContent = el.dataset[key.toLowerCase()] || key));
      }
      if (document.fonts && document.fonts.ready) document.fonts.ready.then(() => chart.update());
      return { apply };
    },
    rangeSelector(groupId, onChange, initial = "ALL") {
      const group = document.getElementById(groupId);
      if (!group) return;
      const buttons = [...group.querySelectorAll("button")];
      const set = (key) => {
        buttons.forEach((b) => b.setAttribute("aria-pressed", String(b.dataset.range === key)));
        onChange(key);
      };
      buttons.forEach((b) => b.addEventListener("click", () => set(b.dataset.range)));
      set(initial);
    },
    sortable(tableId) {
      const table = document.getElementById(tableId);
      if (!table) return;
      const ths = [...table.querySelectorAll("th.sortable")];
      ths.forEach((th) => th.addEventListener("click", () => {
        const idx = [...th.parentNode.children].indexOf(th);
        const desc = th.getAttribute("aria-sort") !== "descending";
        ths.forEach((x) => x.removeAttribute("aria-sort"));
        th.setAttribute("aria-sort", desc ? "descending" : "ascending");
        const text = th.dataset.type === "text";
        const rows = [...table.tBodies[0].rows];
        rows.sort((a, b) => {
          const x = a.cells[idx].dataset.v, y = b.cells[idx].dataset.v;
          if (text) return desc ? y.localeCompare(x) : x.localeCompare(y);
          const nx = x === "" ? -Infinity : Number(x), ny = y === "" ? -Infinity : Number(y);
          return desc ? ny - nx : nx - ny;
        });
        rows.forEach((r) => table.tBodies[0].appendChild(r));
      }));
    },
    heatToggle(groupId, heatId) {
      const group = document.getElementById(groupId);
      if (!group) return;
      group.querySelectorAll("button").forEach((btn) => btn.addEventListener("click", () => {
        const mode = btn.dataset.mode;
        group.querySelectorAll("button").forEach((b) => b.setAttribute("aria-pressed", String(b === btn)));
        document.querySelectorAll(`#${heatId} .tile`).forEach((t) => {
          t.style.background = t.dataset[mode + "Color"];
          t.classList.toggle("dark", t.dataset[mode + "Dark"] === "1");
          t.querySelector(".t-chg").textContent = t.dataset[mode];
        });
      }));
    },
  };
})();
