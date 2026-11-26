// Runs in <head> before the page paints, so a dark-mode visitor never sees a
// white flash. A saved choice wins; otherwise follow the device setting.
document.documentElement.dataset.theme =
  localStorage.getItem('theme') ||
  (matchMedia('(prefers-color-scheme: dark)').matches ? 'dark' : 'light')
