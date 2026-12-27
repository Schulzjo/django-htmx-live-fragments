// lf_report.js, a static file of yours: sends the client's own errors to the view above.
(() => {
  const url = document.currentScript.dataset.reportUrl;
  const error = console.error;
  console.error = (...args) => {
    error.apply(console, args);
    if (String(args[0]).startsWith("django-live-fragments:")) {
      navigator.sendBeacon(url, `${location.pathname}: ${args[0]}`);
    }
  };
})();
