// The Mac app draws its page with the system's own WebKit, which is only as new as the Mac's
// Safari. macOS 11 (the oldest the app supports, INSTALL.md) shipped Safari 14, and a Mac that
// cannot update past macOS 11 or 12 can be stuck on 14 or 15. Vite 8 builds CSS for Safari 16.4
// by default, which turns `@media (min-width: 1024px)` into `@media (width>=1024px)`. Older WebKit
// skips such a rule entirely, so every responsive style (sm:, md:, lg:, ...) silently stopped
// applying there (the sidebar stayed icon-only at any window size).

// Used as build.cssTarget in vite.config.js. Keep Safari at the oldest the app supports.
export const CSS_TARGET = ['chrome111', 'edge111', 'firefox114', 'safari14']

// Media queries written with the range syntax (`width>=1024px`, `1024px<=width`), which Safari
// only reads from 16.4. The older `min-width`/`max-width` form never contains < or >.
export function findRangeMediaQueries(css) {
  const found = []
  for (const match of css.matchAll(/@media([^{]*)\{/g)) {
    if (/[<>]/.test(match[1])) found.push(`@media${match[1]}`.trim())
  }
  return found
}

// Fails the build if any CSS file it wrote still has range media queries, so a later Vite or
// Tailwind upgrade cannot bring the problem back unnoticed.
export function oldWebKitCssCheck() {
  return {
    name: 'old-webkit-css-check',
    apply: 'build',
    enforce: 'post',
    writeBundle(_options, bundle) {
      const problems = []
      for (const [fileName, output] of Object.entries(bundle)) {
        if (output.type !== 'asset' || !fileName.endsWith('.css')) continue
        const css = typeof output.source === 'string' ? output.source : new TextDecoder().decode(output.source)
        for (const query of new Set(findRangeMediaQueries(css))) problems.push(`${fileName}: ${query}`)
      }
      if (problems.length) {
        this.error(
          'The built CSS uses media query range syntax, which Safari before 16.4 (the Mac app on ' +
            `macOS 11 and 12) ignores. Check build.cssTarget in vite.config.js.\n  ${problems.join('\n  ')}`,
        )
      }
    },
  }
}
