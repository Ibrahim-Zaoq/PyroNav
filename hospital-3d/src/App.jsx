import { Component, Fragment, useEffect } from 'react'
import { useDecisionFeed } from './hooks/useDecisionFeed'
import { publisher } from './mqtt/publisher'
import HospitalScene from './scene/HospitalScene'
import { useSimStore } from './state/useSimStore'
import ControlPanel from './ui/ControlPanel'
import TopBar from './ui/TopBar'
import ViewControls from './ui/ViewControls'

/** Keeps the sensor panel usable even if the 3D view fails (e.g. WebGL disabled). */
// A GPU reset while the scene starts up makes three.js throw (e.g. "reading
// 'precision'"); the GPU is usually back a moment later, so the scene is
// rebuilt automatically a few times before giving up.
const SCENE_RETRIES = 3
const SCENE_RETRY_MS = 2000

class SceneBoundary extends Component {
  constructor(props) {
    super(props)
    this.state = { error: null, attempt: 0 }
    this.timer = null
  }

  static getDerivedStateFromError(error) {
    return { error }
  }

  componentDidCatch() {
    if (this.state.attempt < SCENE_RETRIES) {
      clearTimeout(this.timer)
      this.timer = setTimeout(
        () => this.setState((s) => ({ error: null, attempt: s.attempt + 1 })),
        SCENE_RETRY_MS,
      )
    }
  }

  componentWillUnmount() {
    clearTimeout(this.timer)
  }

  render() {
    const { error, attempt } = this.state
    if (!error) return <Fragment key={attempt}>{this.props.children}</Fragment>
    const retrying = attempt < SCENE_RETRIES
    return (
      <div className="gpu-notice" role="alert">
        <strong>{retrying ? 'Restarting the 3D view...' : '3D view unavailable'}</strong>
        <p>{error.message}</p>
        <p>The sensor controls on the right still publish over MQTT.</p>
        {!retrying && (
          <button type="button" onClick={() => window.location.reload()}>Reload 3D view</button>
        )}
      </div>
    )
  }
}

export default function App() {
  // MQTT publisher (sliders → Mosquitto) and Decision Engine feedback (WebSocket)
  useEffect(() => {
    publisher.start()
    return () => publisher.stop()
  }, [])
  useDecisionFeed()

  useEffect(() => {
    const onKey = (e) => {
      if (e.key === 'Escape') useSimStore.getState().clearSelection()
    }
    window.addEventListener('keydown', onKey)
    return () => window.removeEventListener('keydown', onKey)
  }, [])

  return (
    <div className="app">
      <main className="viewport" aria-label="3D hospital model">
        <SceneBoundary>
          <HospitalScene />
        </SceneBoundary>
        <TopBar />
        <ViewControls />
      </main>
      <ControlPanel />
    </div>
  )
}
