// An application's theme, as the custom properties the shared stylesheet reads
// (SCOPE_artifact_reference.md@b8b5681 §4.5). The sandbox sets them on the application
// region only — its chrome stays Migratis' — and a generated application sets
// them on <html> from the installer's `moduleTheme`. Both call THIS file
// (mirrored into base), so the preview and the shipped page cannot disagree.
//
// A theme is a declared palette, never CSS: the backend validates it
// (`generator/theme.py`) — legible or refused, generic font stacks only.
//
// v1 applies the LIGHT palette. A dark palette is stored and validated, but
// the framework's stylesheet has no dark mode yet, and a half-dark page (dark
// variables over white cards) reads worse than a light one.

export const FONT_STACKS = {
  sans: "-apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, 'Helvetica Neue', Arial, sans-serif",
  serif: "Georgia, 'Times New Roman', Times, serif",
  mono: "'SF Mono', Menlo, Consolas, 'Liberation Mono', monospace",
};

export const MIN_CONTRAST = 4.5;

const hexToRgb = (hex) => {
  const h = String(hex || '').trim().replace('#', '');
  const full = h.length === 3 ? h.split('').map((c) => c + c).join('') : h;
  if (!/^[0-9a-fA-F]{6}$/.test(full)) return null;
  return [0, 2, 4].map((i) => parseInt(full.slice(i, i + 2), 16));
};

const luminance = (hex) => {
  const rgb = hexToRgb(hex);
  if (!rgb) return null;
  const [r, g, b] = rgb.map((c) => {
    const v = c / 255;
    return v <= 0.03928 ? v / 12.92 : ((v + 0.055) / 1.055) ** 2.4;
  });
  return 0.2126 * r + 0.7152 * g + 0.0722 * b;
};

/** WCAG contrast ratio, rounded to 2 decimals; null for an unreadable colour. */
export const contrastRatio = (a, b) => {
  const la = luminance(a);
  const lb = luminance(b);
  if (la === null || lb === null) return null;
  const hi = Math.max(la, lb);
  const lo = Math.min(la, lb);
  return Math.round(((hi + 0.05) / (lo + 0.05)) * 100) / 100;
};

/** The custom properties a theme sets, or {} for the default look. */
export const themeVars = (theme) => {
  const p = theme && theme.light;
  if (!p || !p.primary) return {};
  const vars = {};
  const set = (names, value) => {
    if (value === undefined || value === null || value === '') return;
    names.forEach((n) => { vars[n] = value; });
  };
  const rgb = hexToRgb(p.primary);
  set(['--color-primary', '--color-accent', '--color-orange', '--bs-primary',
       '--bs-link-color', '--color-action'], p.primary);
  if (rgb) set(['--color-primary-rgb', '--bs-primary-rgb', '--bs-link-color-rgb'], rgb.join(', '));
  set(['--bs-link-hover-color'], p.primary);
  set(['--color-on-action'], p.on_primary);
  set(['--color-bg-body', '--color-light', '--bs-body-bg'], p.bg);
  set(['--color-bg-card'], p.surface);
  set(['--color-text-dark', '--color-dark', '--bs-body-color'], p.text);
  set(['--color-text-soft', '--color-text-muted', '--bs-secondary-color'], p.muted);
  set(['--color-border', '--bs-border-color'], p.border);
  set(['--color-success', '--color-green', '--bs-success'], p.success);
  set(['--color-warning', '--bs-warning'], p.warning);
  set(['--color-danger', '--bs-danger'], p.danger);
  if (theme.font_body && FONT_STACKS[theme.font_body]) {
    set(['--font-stack-body', '--bs-body-font-family'], FONT_STACKS[theme.font_body]);
  }
  if (theme.font_display && FONT_STACKS[theme.font_display]) {
    set(['--font-stack-heading'], FONT_STACKS[theme.font_display]);
  }
  if (typeof theme.radius === 'number') {
    const r = Math.max(0, Math.min(32, theme.radius));
    set(['--border-radius', '--bs-border-radius'], `${r}px`);
    set(['--border-radius-sm', '--bs-border-radius-sm'], `${Math.max(0, r - 2)}px`);
    set(['--border-radius-lg', '--bs-border-radius-lg'], `${r + 4}px`);
  }
  return vars;
};

/** A React `style` for a themed region: the variables, plus the region's own
 *  background, ink and body font, which nothing inside it would otherwise set. */
export const themeStyle = (theme) => {
  const vars = themeVars(theme);
  if (!Object.keys(vars).length) return undefined;
  return {
    ...vars,
    backgroundColor: 'var(--color-bg-body)',
    color: 'var(--color-text-dark)',
    fontFamily: 'var(--font-stack-body)',
  };
};

/** Set (or, for an empty theme, clear) the variables on an element —
 *  `document.documentElement` in a generated application. Returns a cleanup. */
export const applyTheme = (element, theme) => {
  if (!element || !element.style) return () => {};
  const vars = themeVars(theme);
  Object.entries(vars).forEach(([k, v]) => element.style.setProperty(k, v));
  return () => Object.keys(vars).forEach((k) => element.style.removeProperty(k));
};
