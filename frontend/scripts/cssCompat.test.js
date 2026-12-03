import { describe, expect, it } from 'vitest'
import { findRangeMediaQueries, oldWebKitCssCheck } from './cssCompat.js'

describe('findRangeMediaQueries', () => {
  it('finds the range syntax in either order', () => {
    const css = '.a{color:red}@media (width>=1024px){.b{display:none}}@media (640px<=width<1024px){.c{}}'
    expect(findRangeMediaQueries(css)).toEqual(['@media (width>=1024px)', '@media (640px<=width<1024px)'])
  })

  it('accepts min-width and max-width', () => {
    const css = '@media (min-width:1024px){.b{}}@media (max-width:1023.98px){.c{}}@media print{.d{}}'
    expect(findRangeMediaQueries(css)).toEqual([])
  })

  it('ignores > outside media queries', () => {
    expect(findRangeMediaQueries('.a>.b{color:red}.c>*{margin:0}')).toEqual([])
  })
})

describe('oldWebKitCssCheck', () => {
  const run = (bundle) => {
    const plugin = oldWebKitCssCheck()
    plugin.writeBundle.call(
      { error: (message) => { throw new Error(message) } },
      {},
      bundle,
    )
  }

  it('fails a build whose CSS uses range queries', () => {
    expect(() => run({ 'assets/index.css': { type: 'asset', source: '@media (width>=1024px){.b{}}' } }))
      .toThrow(/assets\/index\.css: @media \(width>=1024px\)/)
  })

  it('passes older syntax, byte sources and non-CSS files', () => {
    expect(() =>
      run({
        'assets/index.css': { type: 'asset', source: new TextEncoder().encode('@media (min-width:1024px){.b{}}') },
        'assets/index.js': { type: 'chunk', code: 'a>=b' },
        'assets/data.json': { type: 'asset', source: '{"q":"(width>=1)"}' },
      }),
    ).not.toThrow()
  })
})
