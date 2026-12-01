// The widgets recipe's lifecycle script, as docs/spec/recipes.md#client-side-widgets writes it.

// First paint and every swap: htmx fires htmx:load on all new content.
htmx.onLoad((root) => {
  root.querySelectorAll("[data-chart]").forEach((el) => {
    const data = document.getElementById(el.id + "-data") ?? el.nextElementSibling;
    const option = JSON.parse(data.textContent);
    const chart = echarts.getInstanceByDom(el) ?? echarts.init(el);   // B: the same instance
    chart.setOption(option, { replaceMerge: ["series"] });
  });
});

// Dispose a widget once its element has really left the page. The check is deferred
// because a preserved element is detached during the swap and attached again after it.
document.addEventListener("htmx:beforeCleanupElement", (e) => {
  const el = e.target;
  if (!el.matches?.("[data-chart]")) return;
  setTimeout(() => { if (!el.isConnected) echarts.getInstanceByDom(el)?.dispose(); });
});
