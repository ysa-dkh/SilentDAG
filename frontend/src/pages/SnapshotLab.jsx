import { useEffect, useMemo, useState } from 'react'
import DagVisualizer from '../components/DagVisualizer.jsx'
import NodeDrawer from '../components/NodeDrawer.jsx'
import { api } from '../api.js'
import { COLORS, formatDuration } from '../theme.js'

/* Page 1 : capture réelle du trafic Kaspa, injection d'une attaque, relecture étape par étape. */

const LEGEND = [
  ['Trafic légitime', COLORS.legit],
  ['Flux actif', COLORS.flow],
  ['Dispersion suspecte', COLORS.SUSPECT],
  ['Fantôme en veille', COLORS.DORMANT],
  ['Cellule réveillée', COLORS.CRITICAL],
  ['Fonds contaminés', COLORS.TAINTED],
]

function Kpi({ label, value, accent }) {
  return (
    <div className="min-w-[120px] border-l border-line pl-3">
      <div className="text-[11px] uppercase tracking-wide text-muted">{label}</div>
      <div className="font-mono text-xl font-semibold" style={{ color: accent || '#fff' }}>{value}</div>
    </div>
  )
}

function Slider({ label, value, min, max, step, onChange, format }) {
  return (
    <label className="block">
      <div className="mb-1 flex justify-between text-xs">
        <span className="text-muted">{label}</span>
        <span className="font-mono text-white">{format ? format(value) : value}</span>
      </div>
      <input type="range" className="w-full" min={min} max={max} step={step} value={value} onChange={(e) => onChange(Number(e.target.value))} />
    </label>
  )
}

export default function SnapshotLab() {
  const [scene, setScene] = useState(null)
  const [stepIndex, setStepIndex] = useState(3)
  const [playing, setPlaying] = useState(false)
  const [busy, setBusy] = useState(null)
  const [error, setError] = useState(null)
  const [network, setNetwork] = useState('mainnet')
  const [live, setLive] = useState(false)
  const [attack, setAttack] = useState({ ghosts: 22, total_kas: 9000, hibernation_min: 240, decoys: true })
  const [selected, setSelected] = useState(null)
  const [detail, setDetail] = useState(null)

  const step = scene?.steps[stepIndex]
  const run = async (label, call, after) => {
    setBusy(label)
    setError(null)
    try {
      setScene(await call())
      setSelected(null)
      after?.()
    } catch (problem) {
      setError(problem.message)
    } finally {
      setBusy(null)
    }
  }
  const capture = () => run('capture', () => api.capture(network, live), () => { setStepIndex(3); setPlaying(false) })
  const inject = () => run('inject', () => api.inject(attack), () => { setStepIndex(0); setPlaying(true) })

  useEffect(() => {
    if (!playing || !scene) return
    const timer = setTimeout(() => (stepIndex >= 3 ? setPlaying(false) : setStepIndex(stepIndex + 1)), 2600)
    return () => clearTimeout(timer)
  }, [playing, stepIndex, scene])

  useEffect(() => {
    if (!selected || !step) return setDetail(null)
    let cancelled = false
    api.node(selected, step.name).then((data) => !cancelled && setDetail(data)).catch(() => !cancelled && setDetail(null))
    return () => { cancelled = true }
  }, [selected, step?.name, scene])

  const cell = useMemo(() => step && [...step.clusters].sort((a, b) => b.risk_score - a.risk_score)[0], [step])
  const cleared = step ? step.clusters.filter((c) => c.status === 'CLEARED').length : 0

  return (
    <div className="flex h-full">
      {/* Panneau de contrôle */}
      <aside className="flex w-[300px] shrink-0 flex-col gap-5 overflow-y-auto border-r border-line bg-panel px-4 py-4">
        <section>
          <h2 className="mb-2 text-xs font-semibold uppercase tracking-wide text-kaspa">1 · Capture réelle</h2>
          <div className="mb-2 grid grid-cols-2 gap-1 rounded-md bg-ink p-1 text-xs">
            {[['mainnet', 'Mainnet'], ['testnet-10', 'Testnet-10']].map(([value, label]) => (
              <button key={value} onClick={() => setNetwork(value)} className={`rounded px-2 py-1.5 ${network === value ? 'bg-white/10 text-white' : 'text-muted hover:text-white'}`}>
                {label}
              </button>
            ))}
          </div>
          <label className="mb-3 flex items-center gap-2 text-xs text-muted">
            <input type="checkbox" checked={live} onChange={(e) => setLive(e.target.checked)} />
            Interroger l'API Kaspa en direct (sinon : instantané réel enregistré)
          </label>
          <button onClick={capture} disabled={!!busy} className="w-full rounded-md bg-kaspa px-3 py-2 text-sm font-semibold text-ink hover:brightness-110 disabled:opacity-50">
            {busy === 'capture' ? 'Capture en cours…' : 'Capture Kaspa Snapshot'}
          </button>
          {scene && (
            <p className="mt-2 text-xs text-muted">
              {scene.summary.real_tx_count.toLocaleString('fr-FR')} transactions réelles · {scene.network} · {formatDuration(scene.summary.end_ms - scene.summary.start_ms)} de trafic
            </p>
          )}
        </section>

        <section className={scene ? '' : 'pointer-events-none opacity-40'}>
          <h2 className="mb-2 text-xs font-semibold uppercase tracking-wide text-kaspa">2 · Injection d'une attaque</h2>
          <div className="space-y-3">
            <Slider label="Portefeuilles fantômes" min={15} max={30} step={1} value={attack.ghosts} onChange={(ghosts) => setAttack({ ...attack, ghosts })} />
            <Slider label="Montant total dispersé" min={1000} max={100000} step={500} value={attack.total_kas} onChange={(total_kas) => setAttack({ ...attack, total_kas })} format={(v) => `${v.toLocaleString('fr-FR')} KAS`} />
            <Slider label="Hibernation simulée" min={35} max={240} step={5} value={attack.hibernation_min} onChange={(hibernation_min) => setAttack({ ...attack, hibernation_min })} format={(v) => formatDuration(v * 60000)} />
            <label className="flex items-center gap-2 text-xs text-muted">
              <input type="checkbox" checked={attack.decoys} onChange={(e) => setAttack({ ...attack, decoys: e.target.checked })} />
              Ajouter des leurres légitimes (pool, paie, exchange)
            </label>
            <button onClick={inject} disabled={!!busy} className="w-full rounded-md border border-[#ef4444]/60 px-3 py-2 text-sm font-semibold text-[#ef4444] hover:bg-[#ef4444]/10 disabled:opacity-50">
              {busy === 'inject' ? 'Injection…' : 'Injecter et rejouer l\'attaque'}
            </button>
          </div>
          <p className="mt-2 text-[11px] leading-relaxed text-muted">
            Le moteur ne sait rien du scénario : il le retrouve à partir des montants et de l'heure des blocs.
          </p>
        </section>

        <section className={scene?.attack ? '' : 'pointer-events-none opacity-40'}>
          <h2 className="mb-2 text-xs font-semibold uppercase tracking-wide text-kaspa">3 · Analyser</h2>
          <ol className="space-y-1.5 text-xs text-muted">
            <li><span className="text-white">Regarder</span> l'attaque se rejouer : dispersion, sommeil, réveil, puis argent sale.</li>
            <li><span className="text-white">Cliquer</span> une adresse rouge ou violette : son détail et le rapport du copilote.</li>
            <li><span className="text-white">Demander à Claude</span> une synthèse de l'alerte, puis exporter le pré-SAR.</li>
          </ol>
        </section>

        <section className="mt-auto">
          <h2 className="mb-2 text-xs font-semibold uppercase tracking-wide text-muted">Légende</h2>
          <div className="space-y-1.5 text-xs">
            {LEGEND.map(([label, color]) => (
              <div key={label} className="flex items-center gap-2">
                <span className="h-3 w-3 rounded-[3px]" style={{ background: color }} />
                <span className="text-[#c7ccd4]">{label}</span>
              </div>
            ))}
          </div>
          <p className="mt-2 text-[11px] text-muted">Molette : zoom · glisser : déplacer · double-clic : recadrer · clic : fiche de l'adresse.</p>
        </section>
      </aside>

      {/* Graphe, indicateurs, Time-Lapse */}
      <main className="relative flex min-w-0 flex-1 flex-col">
        {error && <div className="border-b border-[#ef4444]/40 bg-[#ef4444]/10 px-4 py-2 text-sm text-[#fca5a5]">{error}</div>}
        {scene && step ? (
          <>
            <div className="flex flex-wrap gap-x-4 gap-y-2 px-5 py-3">
              <Kpi label="Blocs analysés" value={step.meta.blocks_analyzed.toLocaleString('fr-FR')} />
              <Kpi label="Latence d'analyse" value={`${step.meta.analysis_latency_ms.toFixed(0)} ms`} />
              <Kpi label="Risque max" value={`${step.meta.max_risk_score.toFixed(0)}/100`} accent={step.meta.max_risk_score >= 70 ? COLORS.CRITICAL : step.meta.max_risk_score >= 40 ? COLORS.DORMANT : undefined} />
              <Kpi label="Fantômes" value={cell && cell.status !== 'CLEARED' ? cell.ghost_count : 0} />
              <Kpi label="σ du réveil" value={cell?.wake_sigma_ms != null && cell.status === 'CRITICAL_SLEEPER_CELL' ? `${cell.wake_sigma_ms.toFixed(0)} ms` : '—'} accent={cell?.status === 'CRITICAL_SLEEPER_CELL' ? COLORS.CRITICAL : undefined} />
              <Kpi label="Faux positifs écartés" value={cleared} accent={cleared ? COLORS.flow : undefined} />
            </div>
            <div className="flex min-h-0 flex-1">
              <div className="min-w-0 flex-1">
                <DagVisualizer nodes={scene.nodes} edges={scene.edges} states={step.states} nowMs={step.as_of_ms} selected={selected} onSelect={setSelected} viewKey={`${scene.summary.tx_count}-${stepIndex}-${selected ? 1 : 0}`} />
              </div>
              <NodeDrawer detail={selected ? detail : null} loading={!!selected && !detail} onClose={() => setSelected(null)} />
            </div>
            <div className="border-t border-line bg-panel px-5 py-3">
              <div className="flex items-center gap-4">
                <button onClick={() => { if (stepIndex >= 3) setStepIndex(0); setPlaying(!playing) }} className="w-28 rounded-md border border-line px-3 py-2 text-sm hover:bg-white/5">
                  {playing ? '⏸ Pause' : '▶ Lecture'}
                </button>
                <div className="grid flex-1 grid-cols-4 gap-1">
                  {scene.steps.map((item, index) => {
                    const active = index === stepIndex
                    const color = [COLORS.SUSPECT, COLORS.DORMANT, COLORS.CRITICAL, COLORS.TAINTED][index]
                    return (
                      <button key={item.name} onClick={() => { setPlaying(false); setStepIndex(index) }} className="border-t-[3px] px-2 pb-1 pt-2 text-left transition-colors" style={{ borderColor: index <= stepIndex ? (scene.attack ? color : COLORS.flow) : COLORS.link }}>
                        <div className={`text-sm font-semibold ${active ? 'text-white' : 'text-muted'}`}>
                          {scene.attack ? `Étape ${index + 1} · ${item.label}` : `Capture · ${(index + 1) * 25} %`}
                        </div>
                        <div className="font-mono text-[11px] text-muted">
                          {index === 0 ? 'début' : `+${formatDuration(item.as_of_ms - scene.steps[0].as_of_ms)}`}
                        </div>
                      </button>
                    )
                  })}
                </div>
              </div>
              <input type="range" className="mt-2 w-full" min={0} max={3} step={1} value={stepIndex} onChange={(e) => { setPlaying(false); setStepIndex(Number(e.target.value)) }} />
            </div>
          </>
        ) : (
          <div className="flex flex-1 flex-col items-center justify-center gap-3 text-center">
            <div className="text-lg font-semibold">Aucune capture</div>
            <p className="max-w-md text-sm text-muted">
              Commence par figer une capture réelle du trafic Kaspa. Tu pourras ensuite y injecter une cellule dormante et rejouer sa détection étape par étape.
            </p>
            <button onClick={capture} disabled={!!busy} className="rounded-md bg-kaspa px-4 py-2 text-sm font-semibold text-ink hover:brightness-110 disabled:opacity-50">
              {busy === 'capture' ? 'Capture en cours…' : 'Capture Kaspa Snapshot'}
            </button>
          </div>
        )}
      </main>
    </div>
  )
}
