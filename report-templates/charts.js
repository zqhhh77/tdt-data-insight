(() => {
  const plots = new Map();
  function resize() {
    for (const [element, chart] of plots) {
      if (element.clientWidth && element.clientHeight) chart.resize();
    }
  }
  const observer = typeof ResizeObserver === "function" && new ResizeObserver(entries => {
    for (const {target, contentRect} of entries) {
      if (contentRect.width && contentRect.height) plots.get(target)?.resize();
    }
  });
  for (const element of document.querySelectorAll(".chart[data-option]")) {
    try {
      const option = JSON.parse(element.dataset.option);
      option.animation = !window.matchMedia("(prefers-reduced-motion: reduce)").matches;
      option.tooltip = {trigger: "item", renderMode: "richText", confine: true,
        formatter: point => point.data?.detail || ""};
      element.textContent = "";
      const chart = echarts.init(element, "dark", {renderer: "canvas", locale: "ZH"});
      chart.setOption(option);
      plots.set(element, chart);
      if (observer) observer.observe(element);
    } catch {
      window.echarts?.getInstanceByDom(element)?.dispose();
      element.textContent = "图表加载失败，请重新打开报表。";
    }
  }
  if (!observer) window.addEventListener("resize", resize);
  for (const view of document.querySelectorAll(".chart[data-option], .table")) {
    const card = view.parentElement, title = card.querySelector("h2")?.textContent || view.getAttribute("aria-label");
    const expand = document.createElement("button");
    expand.type = "button";
    expand.className = "expand-view";
    expand.textContent = "放大";
    expand.setAttribute("aria-label", "放大" + title);
    card.prepend(expand);
    expand.onclick = () => {
      const dialog = document.createElement("dialog"), close = document.createElement("button");
      dialog.className = "report-dialog";
      dialog.setAttribute("aria-label", title);
      const heading = document.createElement("h2");
      heading.textContent = title;
      close.type = "button";
      close.textContent = "关闭";
      close.onclick = () => dialog.close();
      const sibling = view.nextSibling;
      dialog.append(close, heading, view);
      document.body.append(dialog);
      dialog.onclose = () => {
        card.insertBefore(view, sibling);
        dialog.remove();
        plots.get(view)?.resize();
        expand.focus();
      };
      dialog.showModal();
      plots.get(view)?.resize();
    };
  }
})();
