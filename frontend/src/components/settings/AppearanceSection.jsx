import { useRef } from 'react'
import { flushSync } from 'react-dom'
import { Monitor, Moon, Sun } from 'lucide-react'
import SettingsPanel from './SettingsPanel'
import { useTheme } from '../../lib/theme'
import { useTextSize } from '../../lib/textSize'
import Combobox from '../Combobox'
import SettingsSection from './SettingsSection'

const THEME_OPTIONS = [
  { value: 'light', label: 'Light', icon: Sun },
  { value: 'dark', label: 'Dark', icon: Moon },
  { value: 'system', label: 'System', icon: Monitor },
]

const TEXT_SIZE_OPTIONS = [
  { value: 'standard', label: 'Standard' },
  { value: 'large', label: 'Large' },
  { value: 'xlarge', label: 'Extra large' },
]

export default function AppearanceSection() {
  const [theme, setTheme] = useTheme()
  const [textSize, setTextSize] = useTextSize()
  const sizePicker = useRef(null)

  // Every section above this one changes height with the text, so scroll by as much as the picker
  // moved: it stays under the pointer instead of jumping away.
  const chooseTextSize = (size) => {
    const picker = sizePicker.current
    const before = picker.getBoundingClientRect().top
    flushSync(() => setTextSize(size))
    const scroller = picker.closest('[data-settings-scroll]')
    if (scroller) scroller.scrollTop += picker.getBoundingClientRect().top - before
  }

  return (
    <SettingsPanel
      title="Appearance"
      id="appearance"
      description="Choose the colors and the size of the text. Saved in this browser."
    >
      <div className="flex flex-col gap-8">
        <SettingsSection title="Theme" description="Light, dark, or match your computer.">
          <div className="max-w-xs">
            <Combobox options={THEME_OPTIONS} value={theme} onChange={setTheme} placeholder="Theme" searchable={false} />
          </div>
        </SettingsSection>
        <SettingsSection
          title="Text size"
          description="Makes everything larger, not only the text. It also grows by itself when the window is very wide."
        >
          <div ref={sizePicker} className="max-w-xs">
            <Combobox
              options={TEXT_SIZE_OPTIONS}
              value={textSize}
              onChange={chooseTextSize}
              placeholder="Text size"
              searchable={false}
            />
          </div>
        </SettingsSection>
      </div>
    </SettingsPanel>
  )
}
