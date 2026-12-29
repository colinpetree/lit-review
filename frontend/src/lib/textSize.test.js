// @vitest-environment jsdom
import { readdirSync, readFileSync } from 'node:fs'
import { join } from 'node:path'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { applyTextSize, getTextSize, remToPx, setTextSize, TEXT_SIZES } from './textSize'

const attribute = () => document.documentElement.getAttribute('data-text-size')

afterEach(() => {
  vi.unstubAllGlobals()
  localStorage.clear()
  document.documentElement.removeAttribute('data-text-size')
})

describe('the text size choice', () => {
  it('is standard, with no attribute, until one is chosen', () => {
    applyTextSize()
    expect(getTextSize()).toBe('standard')
    expect(attribute()).toBeNull()
  })

  it('is applied and remembered, and standard clears it', () => {
    setTextSize('xlarge')
    expect(getTextSize()).toBe('xlarge')
    expect(attribute()).toBe('xlarge')
    setTextSize('standard')
    expect(attribute()).toBeNull()
  })

  it('ignores a damaged value', () => {
    localStorage.setItem('text-size', 'huge')
    applyTextSize()
    expect(getTextSize()).toBe('standard')
    expect(attribute()).toBeNull()
  })

  it('still applies when storage is blocked', () => {
    const blocked = () => {
      throw new Error('blocked')
    }
    vi.stubGlobal('localStorage', { getItem: blocked, setItem: blocked, clear() {} })
    expect(getTextSize()).toBe('standard')
    setTextSize('large')
    expect(attribute()).toBe('large')
  })
})

it('remToPx follows the root font size, and is 16px a rem when that is unknown', () => {
  expect(remToPx(2)).toBe(32)
  document.documentElement.style.fontSize = '20px'
  expect(remToPx(2)).toBe(40)
  document.documentElement.style.fontSize = ''
})

// These are written in more than one file, and nothing else would notice one being left out.
describe('what must be kept in step', () => {
  const SRC = join(import.meta.dirname, '..')
  const css = readFileSync(join(SRC, 'index.css'), 'utf8')
  const html = readFileSync(join(SRC, '..', 'index.html'), 'utf8')
  const tailwind = readFileSync(join(SRC, '..', 'tailwind.config.js'), 'utf8')

  it('every size but standard is in index.css, index.html and the side-panel variant', () => {
    for (const size of TEXT_SIZES.filter((s) => s !== 'standard')) {
      expect(css).toContain(`html[data-text-size='${size}']`)
      expect(html).toContain(`'${size}'`)
      expect(tailwind).toContain(`[data-text-size="${size}"]`)
    }
  })

  it('every icon size used has a rule in index.css, so the icon grows with the text', () => {
    const sizes = new Set(['24']) // lucide's own default
    for (const file of readdirSync(SRC, { recursive: true }).map(String)) {
      if (!file.endsWith('.jsx') || file.endsWith('.test.jsx')) continue
      for (const [, size] of readFileSync(join(SRC, file), 'utf8').matchAll(/\bsize\s*=\s*\{?(\d+)/g)) sizes.add(size)
    }
    expect(sizes.size).toBeGreaterThan(3)
    for (const size of sizes) {
      expect(css).toContain(`:where(svg, img):where([width='${size}']) { width: ${size / 16}rem; }`)
      expect(css).toContain(`:where(svg, img):where([height='${size}']) { height: ${size / 16}rem; }`)
    }
  })
})
