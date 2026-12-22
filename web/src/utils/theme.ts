// The one place that knows how the colour scheme is stored and applied.
// Browsers throw on any localStorage access when storage is blocked, so every
// access is guarded: without storage the theme still works for the open page.

const KEY = 'theme';
const LIGHT = '#fafaf9';
const DARK = '#0a0a0a';

/** Applies the saved or preferred theme before first paint; inlined in <head>. */
export const themeInitScript = `(function () {
  var saved = null;
  try { saved = localStorage.getItem('${KEY}'); } catch (error) {}
  if (saved === 'dark' || (!saved && matchMedia('(prefers-color-scheme: dark)').matches)) {
    document.documentElement.classList.add('dark');
    document.getElementById('theme-color')?.setAttribute('content', '${DARK}');
  }
})();`;

/** Wires #theme-toggle: icons, aria-pressed, browser chrome colour and storage. */
export function bindThemeToggle(onChange?: (theme: 'dark' | 'light') => void): void {
  const toggle = document.getElementById('theme-toggle');
  const sync = () => {
    const dark = document.documentElement.classList.contains('dark');
    toggle?.querySelector('.sun-icon')?.classList.toggle('hidden', !dark);
    toggle?.querySelector('.moon-icon')?.classList.toggle('hidden', dark);
    toggle?.setAttribute('aria-pressed', String(dark));
  };
  sync();
  toggle?.addEventListener('click', () => {
    const dark = document.documentElement.classList.toggle('dark');
    const theme = dark ? 'dark' : 'light';
    try {
      localStorage.setItem(KEY, theme);
    } catch {
      // Blocked storage: the choice lasts until the reader leaves the page.
    }
    document.getElementById('theme-color')?.setAttribute('content', dark ? DARK : LIGHT);
    sync();
    onChange?.(theme);
  });
}
