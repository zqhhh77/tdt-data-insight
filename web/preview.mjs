const status = document.getElementById("preview-status");
async function api(url, options) {
  const result = await fetch(url, options);
  const body = await result.json();
  if (!result.ok) throw new Error(body.message || "报表查询失败");
  return body;
}

async function openPreview() {
  const params = new URLSearchParams(location.search);
  const screen = params.get("screen") === "1";
  if (screen) {
    document.body.classList.add("report-screen");
    document.title = "报表大屏";
  }
  const id = params.get("reportId") || (await api("/api/reports")).rows[0]?.reportId;
  if (!id) throw new Error("当前账号没有报表");
  const base = "/api/reports/" + encodeURIComponent(id);
  const version = params.get("v");
  let report = (await api(base + "/preview" + (version ? "?" + new URLSearchParams({v: version}) : ""))).data;
  const canExport = screen && (await api("/api/identity").catch(() => null))?.data?.canDownload;
  let applied = {baseVersion: report.version};
  const query = async body => (await api(base + "/preview", {method: "POST", headers: {"Content-Type": "application/json"},
    body: JSON.stringify(body)})).data;
  if (report.filters.datasets.some(g => g.timeBounds.length && g.timeRange !== "fixed")) {
    status.textContent = "正在按当前时间查询报表…";
    report = await query(applied);
  }
  const ready = screen ? "" : "第 " + report.version + " 版 · 仅在本页预览。";
  const root = document.getElementById("report-view");
  let refreshing = false;
  let dayTimer;
  function scheduleDayRefresh(seconds) {
    clearTimeout(dayTimer);
    if (screen && Number.isFinite(seconds)) dayTimer = setTimeout(async () => {
      try { await refresh({}); }
      catch { scheduleDayRefresh(60); }
    }, Math.ceil(seconds * 1000) + 100);
  }
  const mounted = mountReport(root, report, {
    screen,
    downloadUrl: canExport ? base + "/download?v=" + encodeURIComponent(report.version) : undefined,
    choices: async (datasetId, parameter, search) => (await api(base + "/filter-choices?" +
      new URLSearchParams({v: report.version, datasetId, parameter, search}))).rows,
    refresh
  });
  async function refresh(changes) {
    if (refreshing) throw new Error("报表正在刷新，请稍候");
    const next = structuredClone(applied);
    for (const [key, values] of Object.entries(changes.filters || {})) {
      next.filters ??= {};
      Object.assign(next.filters[key] ??= {}, values);
    }
    if (changes.dateFormat) next.dateFormat = changes.dateFormat;
    if (changes.timeRange) {
      next.timeRange = changes.timeRange;
      if (next.timeRange !== "fixed") {
        for (const group of report.filters.datasets)
          for (const bound of group.timeBounds) delete next.filters?.[group.datasetId]?.[bound];
      }
    }
    refreshing = true;
    root.setAttribute("aria-busy", "true");
    if (!screen) status.textContent = "正在查询报表数据…";
    try {
      const updated = await query(next);
      mounted.updateReport(updated);
      report = updated;
      applied = next;
      scheduleDayRefresh(updated.nextDayRefreshSeconds);
      status.textContent = ready;
    } catch (error) {
      status.textContent = error.message;
      throw error;
    } finally {
      root.removeAttribute("aria-busy");
      refreshing = false;
    }
  }
  scheduleDayRefresh(report.nextDayRefreshSeconds);
  status.textContent = ready;
}
openPreview().catch(error => { status.textContent = error.message; });
