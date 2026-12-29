import { useEffect, useRef } from 'react'
import { Outlet, useLocation } from 'react-router-dom'
import Sidebar from './Sidebar'
import { SettingsModalProvider } from './SettingsModalProvider'
import { JobsProvider } from './JobsProvider'
import { rememberAppPath } from '../lib/lastAppPath'
import UpdateBanner from './UpdateBanner'
import UpdateModal from './UpdateModal'
import { UpdateProvider } from './UpdateProvider'
import { useThemeSync } from '../lib/theme'
import { useTextSizeSync } from '../lib/textSize'
import { startFocusOn } from '../lib/startFocus'
import useNotConnected from '../lib/useNotConnected'
import { NOT_CONNECTED_MESSAGE } from '../lib/session'

export default function AppLayout() {
  useThemeSync()
  useTextSizeSync()
  const notConnected = useNotConnected()
  // So the Deleted Items page knows where its way back goes.
  const { pathname, search } = useLocation()
  useEffect(() => rememberAppPath({ pathname, search }), [pathname, search])
  const mainRef = useRef(null)
  useEffect(() => startFocusOn(mainRef.current), [])
  return (
    <UpdateProvider>
      <JobsProvider>
      <SettingsModalProvider>
        <div className="flex h-screen bg-page">
          <Sidebar />
          {/* The page scrolls here, so it keeps the browser's own scrollbar (see index.css). */}
          <main ref={mainRef} tabIndex={-1} className="page-scroll flex-1 overflow-auto outline-none">
            {notConnected ? (
              <p
                role="alert"
                className="mx-auto mt-4 max-w-3xl rounded-md border border-amber-300 bg-amber-50 px-4 py-3 text-sm text-amber-900 dark:border-amber-800 dark:bg-amber-900/20 dark:text-amber-200"
              >
                {NOT_CONNECTED_MESSAGE}
              </p>
            ) : null}
            <UpdateBanner />
            <Outlet />
          </main>
        </div>
        <UpdateModal />
      </SettingsModalProvider>
      </JobsProvider>
    </UpdateProvider>
  )
}
