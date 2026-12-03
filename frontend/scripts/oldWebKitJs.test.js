import { readdirSync, readFileSync } from 'node:fs'
import { join } from 'node:path'
import { describe, expect, it } from 'vitest'

// The Mac app draws its page with the system's WebKit, which can be as old as Safari 14 on
// macOS 11 (see cssCompat.js). The build rewrites newer syntax but cannot add missing built-in
// functions, so calling one of these throws on such a Mac. Each is listed with the Safari that
// added it. Only the app's own code is checked here, not its dependencies.
const TOO_NEW = [
  [/\.at\(/, 'Array/String .at() (Safari 15.4): use .slice(-1)[0] or [i]'],
  [/\.findLast(Index)?\(/, '.findLast()/.findLastIndex() (Safari 15.4)'],
  [/\bObject\.hasOwn\(/, 'Object.hasOwn() (Safari 15.4): use Object.prototype.hasOwnProperty.call'],
  [/\bstructuredClone\(/, 'structuredClone() (Safari 15.4)'],
  [/\.(toSorted|toReversed|toSpliced)\(/, '.toSorted()/.toReversed()/.toSpliced() (Safari 16): copy, then sort'],
  [/\b(Object|Map)\.groupBy\(/, 'Object.groupBy()/Map.groupBy() (Safari 17.4)'],
  [/\bPromise\.withResolvers\(/, 'Promise.withResolvers() (Safari 17.4)'],
  [/\bArray\.fromAsync\(/, 'Array.fromAsync() (Safari 16.4)'],
]

const SRC = join(import.meta.dirname, '..', 'src')

function appSources() {
  return readdirSync(SRC, { recursive: true })
    .map(String)
    .filter((file) => /\.(js|jsx)$/.test(file) && !/\.test\.(js|jsx)$/.test(file))
}

describe('app code runs on older Mac WebKit', () => {
  it('finds the app sources', () => {
    expect(appSources().length).toBeGreaterThan(10)
  })

  it('calls no built-in function that Safari 14 lacks', () => {
    const problems = []
    for (const file of appSources()) {
      readFileSync(join(SRC, file), 'utf8')
        .split('\n')
        .forEach((line, i) => {
          if (/^\s*(\/\/|\*)/.test(line)) return
          for (const [pattern, what] of TOO_NEW) {
            if (pattern.test(line)) problems.push(`src/${file.replaceAll('\\', '/')}:${i + 1} ${what}`)
          }
        })
    }
    expect(problems).toEqual([])
  })
})
