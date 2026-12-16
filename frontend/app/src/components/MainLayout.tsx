import type { ReactNode } from 'react'
import { useLocation } from 'react-router-dom'
import { useGlobalSse } from '../hooks/useGlobalSse'
import AppSidebar from './AppSidebar'
import AppTopbar from './AppTopbar'

const WIDE_PATHS = /^\/(scan|bulk|queue)(\/|$)/

export default function MainLayout({ children }: { children: ReactNode }) {
  useGlobalSse()
  const { pathname } = useLocation()
  const wide = WIDE_PATHS.test(pathname)

  return (
    <div className="app-shell">
      <AppSidebar />
      <div className="app-shell__main">
        <AppTopbar />
        <div className="app-shell__content shell-content">
          <div className={`app-shell__page${wide ? ' app-shell__page--wide' : ''}`}>{children}</div>
        </div>
        <p className="app-mobile-nvd-notice">
          This product uses the{' '}
          <a href="https://nvd.nist.gov/" target="_blank" rel="noopener noreferrer">
            NVD API
          </a>{' '}
          but is not endorsed or certified by the NVD.
        </p>
      </div>
    </div>
  )
}
