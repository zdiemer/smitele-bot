/**
 * Shell, routing, and the freshness strip.
 *
 * Two audiences, two shells. The game is at `/`: it is what the title, the
 * description and the preview card all promise, so a shared link has to land
 * on it. The pipeline pages live under `/status`, behind one link in the
 * game's masthead, with their own tabs and the freshness strip.
 *
 * The strip is above every status view rather than tucked into one, because
 * every number there is as trustworthy as the snapshot behind it and a page
 * that renders confidently from a four-hour-old file is worse than one that
 * renders nothing. The game reads none of that snapshot, so it shows no strip
 * and does not poll for one.
 */

import { Link, match, NavLink, usePath } from './router'
import type { Players, Stats, Status } from './api'
import { useEndpoint } from './useSnapshot'
import { duration, snapshotHealth } from './format'
import { Bolt, Empty, Mark } from './components'
import Overview from './views/Overview'
import Data from './views/Data'
import ApiHealth from './views/ApiHealth'
import { PlayerDetail, PlayerList, Smite2Detail } from './views/Players'
import StatsView from './views/Stats'
import Smitele from './views/Smitele'

const TABS = [
  { to: '/', label: 'Smite-le', end: true },
  { to: '/status', label: 'Overview', end: true },
  { to: '/status/data', label: 'Data' },
  { to: '/status/corpus', label: 'Corpus' },
  { to: '/status/upstreams', label: 'Upstreams' },
  { to: '/status/players', label: 'Players' },
]

function Freshness({
  status,
  error,
  loading,
  refresh,
}: {
  status: Status | null
  error: string | null
  loading: boolean
  refresh: () => void
}) {
  if (loading && !status && !error) return null

  if (error) {
    return (
      <div className="freshness">
        <Mark health="bad" />
        <span className="broken">
          no snapshot — <b>{error}</b>
        </span>
        <button onClick={refresh}>retry</button>
      </div>
    )
  }

  const stale = status?.stale_seconds ?? null
  const health = snapshotHealth(stale)

  return (
    <div className="freshness">
      <span className={health === 'ok' ? '' : health === 'warn' ? 'stale' : 'broken'}>
        snapshot written <b>{duration(stale)}</b> ago
      </span>
      <span>· every 15 min · nothing here calls Hi-Rez or tracker.gg</span>
      <button onClick={refresh}>refresh</button>
    </div>
  )
}

function PlayersRoute({ name, smite2 }: { name?: string; smite2?: string }) {
  // Its own endpoint and its own cadence — the roster refreshes every six
  // hours, so it must not ride the liveness poll or block it.
  const { data, error, loading } = useEndpoint<Players>('/api/players')

  if (loading && !data) return <Empty>Loading the roster…</Empty>
  if (error || !data) {
    return (
      <Empty>
        No roster snapshot yet{error ? `: ${error}` : ''}. The players job runs every six
        hours and writes its own file, separately from the liveness snapshot.
      </Empty>
    )
  }
  if (smite2 !== undefined) return <Smite2Detail doc={data} handle={smite2} />
  return name === undefined ? <PlayerList doc={data} /> : <PlayerDetail doc={data} name={name} />
}

function StatsRoute() {
  // Its own endpoint and its own cadence. The aggregate behind it rebuilds
  // daily, so this snapshot runs every six hours and must not ride the
  // fifteen-minute liveness poll.
  const { data, error, loading } = useEndpoint<Stats>('/api/stats')

  if (loading && !data) return <Empty>Loading the corpus breakdown…</Empty>
  if (error || !data) {
    return (
      <Empty>
        No corpus snapshot yet{error ? `: ${error}` : ''}. The stats job runs every
        six hours and writes its own file, separately from the liveness snapshot.
      </Empty>
    )
  }
  return <StatsView stats={data} />
}

function StatusBody({ status }: { status: Status | null }) {
  const { path } = usePath()
  const waiting = <Empty>Waiting for a snapshot…</Empty>

  if (match('/status', path)) return status ? <Overview status={status} /> : waiting
  if (match('/status/data', path)) return status ? <Data status={status} /> : waiting
  if (match('/status/upstreams', path)) return status ? <ApiHealth status={status} /> : waiting
  if (match('/status/corpus', path)) return <StatsRoute />
  if (match('/status/players', path)) return <PlayersRoute />

  const player = match('/status/players/:name', path)
  if (player) return <PlayersRoute name={player.name} />

  const smite2 = match('/status/smite2/:handle', path)
  if (smite2) return <PlayersRoute smite2={smite2.handle} />

  return <Empty>No such page.</Empty>
}

function Wordmark() {
  // The mark and the name are one target back to the game — the convention
  // every site has, and the one thing a reader will try after wandering in.
  return (
    <h1 className="wordmark">
      <Link to="/" className="wordmark-link">
        <Bolt />
        <span>
          smite<span className="host">.diemer.codes</span>
        </span>
      </Link>
    </h1>
  )
}

function GameShell() {
  return (
    <div className="shell">
      <header className="masthead">
        <Wordmark />
        <Link to="/status" className="masthead-link">
          Status
        </Link>
      </header>
      <Smitele />
    </div>
  )
}

function StatusShell() {
  const { data, error, loading, refresh } = useEndpoint<Status>('/api/status')

  return (
    <div className="shell">
      {/*
        The freshness strip sits in the masthead rather than below it: every
        number on these pages is exactly as trustworthy as the snapshot behind
        it, so the age belongs next to the title, not in a bar you scroll past.
      */}
      <header className="masthead">
        <Wordmark />
        <Freshness status={data} error={error} loading={loading} refresh={refresh} />
      </header>

      <nav>
        {TABS.map((tab) => (
          <NavLink key={tab.to} to={tab.to} end={tab.end}>
            {tab.label}
          </NavLink>
        ))}
      </nav>

      <StatusBody status={data} />
    </div>
  )
}

export default function App() {
  const { path } = usePath()
  if (match('/', path)) return <GameShell />
  if (path === '/status' || path.startsWith('/status/')) return <StatusShell />
  return (
    <div className="shell">
      <header className="masthead">
        <Wordmark />
      </header>
      <Empty>No such page.</Empty>
    </div>
  )
}
