// 在目标 iframe 的 load 回调中连接。切换报表或卸载组件前调用返回的清理函数。
export function connectReportFrame(frame, {reportId, version, getChoices, refresh, onCompleted, onReady}) {
  const channel = new MessageChannel();
  const port = channel.port1;
  let active = true, refreshing = false;
  port.onmessage = async ({data}) => {
    if (!active || !data) return;
    if (data.type === "ready") {
      onReady?.();
      return;
    }
    const requestId = data.requestId;
    if (typeof requestId !== "string") return;
    try {
      if (data.type === "choices") {
        const rows = await getChoices(reportId, {
          v: version, datasetId: data.datasetId, parameter: data.parameter, search: data.search
        });
        if (active) port.postMessage({type: "choicesResult", requestId, rows});
      } else if (data.type === "refresh" && !refreshing) {
        refreshing = true;
        try {
          const {filters, timeRange, dateFormat} = data.changes;
          const body = {baseVersion: version, idempotencyKey: crypto.randomUUID(), filters, timeRange, dateFormat};
          // refresh 在任务 completed 时返回结果，失败或取消时抛出中文错误。
          const completed = await refresh(reportId, body);
          if (active) await onCompleted(completed);
        } finally {
          refreshing = false;
        }
      }
    } catch (error) {
      if (active) port.postMessage({type: "error", requestId, message: error.message || "请求失败，请重试"});
    }
  };
  // sandbox 子文档使用不透明源。仅向已加载可信报表的窗口交付专用端口。
  frame.contentWindow.postMessage({type: "tdt.report.connect.v1", reportId, version}, "*", [channel.port2]);
  return () => {
    active = false;
    port.close();
  };
}
