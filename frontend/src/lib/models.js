// Mirrors the model ids in backend/llm.py's MODELS (per provider) - kept in
// sync by hand since there's no shared schema between the two. Adding a
// provider or model here also means adding it to the backend, and a key card
// for the provider in components/settings/AiIntegrationsSection.jsx.
import { AnthropicIcon, GeminiIcon, OpenAIIcon } from '../components/ProviderIcons'

export const PROVIDER_LABELS = {
  anthropic: 'Anthropic',
  openai: 'OpenAI',
  gemini: 'Google Gemini',
}

// Each provider's models are listed cheapest first: the model picker shows the
// position as a price tier ("$" for the first, "$$" for the second, and so on).
// Only the models offered for new work are here; a replaced one moves to OLDER_MODELS.
export const MODELS_BY_PROVIDER = {
  anthropic: [
    { id: 'claude-haiku-5-5', label: 'Claude Haiku 5.5' },
    { id: 'claude-sonnet-5-6', label: 'Claude Sonnet 5.6' },
    { id: 'claude-opus-5-6', label: 'Claude Opus 5.6' },
  ],
  openai: [
    { id: 'gpt-6-luna', label: 'GPT-6 Luna' },
    { id: 'gpt-6.2-sol', label: 'GPT-6.2 Sol' },
    { id: 'gpt-6.3-astra', label: 'GPT-6.3 Astra' },
  ],
  gemini: [
    { id: 'gemini-3.5-flash-lite', label: 'Gemini 3.5 Flash-Lite' },
    { id: 'gemini-helium', label: 'Gemini Helium' },
    { id: 'gemini-4-carbon', label: 'Gemini Carbon' },
  ],
}

// No longer offered for new work, but datasets and runs made with them still show
// their names (and the backend can still resume those runs). `replacedBy` is the model a
// remembered choice of this one moves to: same provider, same price tier.
export const OLDER_MODELS = {
  anthropic: [
    { id: 'claude-haiku-4-5', label: 'Claude Haiku 4.5', replacedBy: 'claude-haiku-5-5' },
    { id: 'claude-sonnet-5', label: 'Claude Sonnet 5', replacedBy: 'claude-sonnet-5-6' },
    { id: 'claude-opus-5', label: 'Claude Opus 5', replacedBy: 'claude-opus-5-6' },
  ],
  openai: [
    { id: 'gpt-6.1-sol', label: 'GPT-6.1 Sol', replacedBy: 'gpt-6.2-sol' },
    { id: 'gpt-6-astra', label: 'GPT-6 Astra', replacedBy: 'gpt-6.3-astra' },
  ],
  gemini: [
    { id: 'gemini-3.5-flash', label: 'Gemini 3.5 Flash', replacedBy: 'gemini-helium' },
    { id: 'gemini-3.1-pro-preview', label: 'Gemini 3.1 Pro (preview)', replacedBy: 'gemini-4-carbon' },
  ],
}

// "A, B, and C": a provider's model names as a sentence, cheapest first.
export function modelNameList(aiApi) {
  const names = (MODELS_BY_PROVIDER[aiApi] ?? []).map((m) => m.label)
  if (names.length < 3) return names.join(' and ')
  return `${names.slice(0, -1).join(', ')}, and ${names[names.length - 1]}`
}

export const PROVIDER_ICONS = {
  anthropic: AnthropicIcon,
  openai: OpenAIIcon,
  gemini: GeminiIcon,
}

export function providerIcon(aiApi) {
  return PROVIDER_ICONS[aiApi]
}

// Just the model's display name ("Claude Haiku 5.5"), for places where the
// provider's logo already shows who makes it.
export function modelName(aiApi, aiModel) {
  const known = [...(MODELS_BY_PROVIDER[aiApi] ?? []), ...(OLDER_MODELS[aiApi] ?? [])]
  return known.find((m) => m.id === aiModel)?.label ?? aiModel
}
