// Apply the saved or requested theme before the first paint.
// A separate file (not inline) so the CSP can stay script-src 'self'.
(function () {
  var q = new URLSearchParams(location.search).get('theme');
  var t = q || localStorage.getItem('shirasu-theme');
  if (t === 'light' || t === 'dark') document.documentElement.dataset.theme = t;
})();
