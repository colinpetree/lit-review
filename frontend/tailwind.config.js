import defaultTheme from 'tailwindcss/defaultTheme'
import plugin from 'tailwindcss/plugin'

/** @type {import('tailwindcss').Config} */
export default {
  content: ['./index.html', './src/**/*.{js,jsx,ts,tsx}'],
  darkMode: 'class',
  theme: {
    extend: {
      colors: {
        page: 'rgb(var(--page) / <alpha-value>)',
        sidebar: 'rgb(var(--sidebar) / <alpha-value>)',
        surface: 'rgb(var(--surface) / <alpha-value>)',
        gray: Object.fromEntries(
          [50, 100, 200, 300, 400, 500, 600, 700, 800, 900].map((n) => [n, `rgb(var(--gray-${n}) / <alpha-value>)`])
        ),
        stone: Object.fromEntries(
          [200, 500, 700].map((n) => [n, `rgb(var(--stone-${n}) / <alpha-value>)`])
        ),
      },
      fontFamily: {
        sans: ['"Source Sans 3"', ...defaultTheme.fontFamily.sans],
        mono: ['"Source Code Pro"', ...defaultTheme.fontFamily.mono],
      },
    },
  },
  plugins: [
    plugin(({ addVariant }) => {
      // A window wide enough for the sidebar, the page's column and a panel beside it. Those need
      // about 1520px times the text scale, plus a scrollbar. The automatic scaling (index.css)
      // always leaves that much, but a larger Text size does not until its growth has stopped.
      addVariant('side-panel', [
        '@media (min-width: 1560px) { html:not([data-text-size]) & }',
        '@media (min-width: 2640px) { html[data-text-size="large"] & }',
        '@media (min-width: 3000px) { html[data-text-size="xlarge"] & }',
      ])
    }),
  ],
}
