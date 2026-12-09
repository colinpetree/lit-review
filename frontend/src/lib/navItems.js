import { Bot, ChartColumn, CircleHelp, Database, HardDrive, Info, Library, ListChecks, Palette, Scale, Settings } from 'lucide-react'

// Single source of truth for the side nav and for the icon shown beside each
// top-level page title.
export const NAV_ITEMS = [
  { to: '/datasets', label: 'Paper Datasets', icon: Database },
  { to: '/prompts', label: 'Grading Prompts', icon: ListChecks },
  { to: '/evaluations', label: 'Paper Evaluations', icon: ChartColumn },
]

// The button at the bottom of the main sidebar. It opens the settings modal.
export const SETTINGS_ITEM = { label: 'Settings', icon: Settings }

// Above Settings: the introduction to Lit Review on the author's site, in a new tab (the desktop
// window opens new-tab links in the default browser).
export const HELP_ITEM = { label: 'Help', icon: CircleHelp, href: 'https://colinpetree.com/lit-review-introduction' }

// The sections of the settings modal, top to bottom (the id is also what openSettings takes
// and the end of each section's element id). API keys come first because a new user needs them first.
export const SETTINGS_NAV = [
  { id: 'ai', label: 'AI Integrations', icon: Bot },
  { id: 'databases', label: 'Research Databases', icon: Library },
  { id: 'data', label: 'Your Data', icon: HardDrive },
  { id: 'appearance', label: 'Appearance', icon: Palette },
  { id: 'about', label: 'Software and Updates', icon: Info },
  { id: 'license', label: 'License and Notices', icon: Scale },
]

export const navIcon = (to) => NAV_ITEMS.find((item) => item.to === to)?.icon
