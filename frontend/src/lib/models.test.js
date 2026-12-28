import { describe, expect, it } from 'vitest'
import { modelName, modelNameList } from './models'

describe('modelNameList', () => {
  it('lists three models with commas and a final "and"', () => {
    expect(modelNameList('anthropic')).toBe('Claude Haiku 5.5, Claude Sonnet 5.6, and Claude Opus 5.6')
  })

  it('has nothing to say about a provider it does not know', () => {
    expect(modelNameList('nobody')).toBe('')
  })
})

describe('modelName', () => {
  it('names a current model, an older one, and falls back to the id', () => {
    expect(modelName('anthropic', 'claude-opus-5-6')).toBe('Claude Opus 5.6')
    expect(modelName('anthropic', 'claude-haiku-4-5')).toBe('Claude Haiku 4.5')
    expect(modelName('anthropic', 'claude-unknown')).toBe('claude-unknown')
  })
})
