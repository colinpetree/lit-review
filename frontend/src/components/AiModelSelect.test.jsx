import { describe, expect, it } from 'vitest'
import { usableAiChoice } from './AiModelSelect'
import { MODELS_BY_PROVIDER, OLDER_MODELS } from '../lib/models'

const both = { anthropic: true, openai: true }

describe('usableAiChoice', () => {
  it('keeps a model that is still offered', () => {
    const choice = { ai_api: 'openai', ai_model: 'gpt-6-luna' }
    expect(usableAiChoice(choice, both)).toEqual(choice)
  })

  it('moves a replaced model to its successor, with the same provider', () => {
    expect(usableAiChoice({ ai_api: 'openai', ai_model: 'gpt-6.1-sol' }, both)).toEqual({
      ai_api: 'openai',
      ai_model: 'gpt-6.2-sol',
    })
    expect(usableAiChoice({ ai_api: 'anthropic', ai_model: 'claude-opus-5' }, both).ai_model).toBe('claude-opus-5-6')
  })

  it('has nothing for an unknown model, no choice, or a provider without a key', () => {
    expect(usableAiChoice({ ai_api: 'openai', ai_model: 'gone' }, both)).toBeNull()
    expect(usableAiChoice(null, both)).toBeNull()
    expect(usableAiChoice({ ai_api: 'gemini', ai_model: 'gemini-3.5-flash' }, both)).toBeNull()
  })

  it('every older model names a successor that is offered', () => {
    for (const [provider, models] of Object.entries(OLDER_MODELS)) {
      const offered = MODELS_BY_PROVIDER[provider].map((m) => m.id)
      for (const m of models) expect(offered).toContain(m.replacedBy)
    }
  })
})
