// The replacing-polling recipe's script, as docs/spec/recipes.md#replacing-polling writes it.

// Once in the app's own JS: first paint and every swap.
htmx.onLoad((root) => {
  for (const el of root.querySelectorAll("[data-refresh-in]")) {
    setTimeout(() => {
      if (el.isConnected) htmx.trigger(el, "lf:refresh");
    }, Number(el.dataset.refreshIn) * 1000);
  }
});
