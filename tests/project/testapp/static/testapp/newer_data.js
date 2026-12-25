// The newer-data recipe's script, as docs/spec/recipes.md#offering-newer-data writes it.

// A refresh hands over the wrapper itself; a page or a region that contains it, something larger.
htmx.onLoad((root) => {
  if (root.matches('[data-lf-fragment="orders.changed"]')) {
    document.getElementById("orders-newer").hidden = false;
  }
});
