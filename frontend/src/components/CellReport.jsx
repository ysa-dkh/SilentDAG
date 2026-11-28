import { useState } from 'react'
import { Markdown } from './NodeDrawer.jsx'
import { COLORS, STATUS_LABELS, statusColor, shortAddress, formatKas, formatDuration, formatClock } from '../theme.js'

/*
 * Compte rendu de détection d'une cellule surveillée (Live DAG Monitor).
 *
 * Il répond à trois questions, dans cet ordre :
 *   1. qu'a trouvé le moteur ?            (verdict, constat en une phrase, mesures)
 *   2. qu'est-ce qui était simulé ?       (scénario injecté contre détection, ligne par ligne)
 *   3. que s'est-il passé, et ensuite ?   (chronologie, sorties contaminées, rapport du copilote, pré-SAR)
 *
 * Tous les chiffres viennent du serveur (moteur + copilote) : ce composant ne calcule rien.
 */

const STATE_STYLE = {
  ok: { icon: '✓', color: COLORS.flow, label: 'retrouvé' },
  pending: { icon: '…', color: COLORS.DORMANT, label: 'en attente' },
  diff: { icon: '✕', color: COLORS.CRITICAL, label: 'écart' },
}
const PHASE = {
  fanout: ['Dispersion', COLORS.SUSPECT],
  wake: ['Réveil', COLORS.CRITICAL],
  hop: ['Sortie', COLORS.TAINTED],
}

function Section({ title, children, aside }) {
  return (
    <section className="border-t border-line px-4 py-3">
      <div className="mb-2 flex items-baseline justify-between">
        <h3 className="text-[11px] font-semibold uppercase tracking-wide text-kaspa">{title}</h3>
        {aside && <span className="text-[11px] text-muted">{aside}</span>}
      </div>
      {children}
    </section>
  )
}

function Tile({ label, value, accent }) {
  return (
    <div className="rounded-md bg-white/[0.03] px-2.5 py-2">
      <div className="text-[10px] uppercase tracking-wide text-muted">{label}</div>
      <div className="font-mono text-[15px] font-semibold" style={{ color: accent || '#fff' }}>{value}</div>
    </div>
  )
}

function Fold({ title, children }) {
  const [open, setOpen] = useState(false)
  return (
    <div className="border-t border-line">
      <button onClick={() => setOpen(!open)} className="flex w-full items-center justify-between px-4 py-2.5 text-left text-[11px] font-semibold uppercase tracking-wide text-muted hover:text-white">
        {title}
        <span>{open ? '−' : '+'}</span>
      </button>
      {open && <div className="px-4 pb-3">{children}</div>}
    </div>
  )
}

function download(name, text, type) {
  const link = Object.assign(document.createElement('a'), { href: URL.createObjectURL(new Blob([text], { type })), download: name })
  link.click()
  URL.revokeObjectURL(link.href)
}

export default function CellReport({ report, viewNow, displayDelayMs, onClose }) {
  if (!report || report.missing) {
    return (
      <div className="flex h-full flex-col">
        <div className="flex items-center justify-between border-b border-line px-4 py-3">
          <span className="text-sm font-semibold">Compte rendu de détection</span>
          <button onClick={onClose} className="rounded px-2 py-1 text-muted hover:bg-white/5 hover:text-white">✕</button>
        </div>
        <div className="p-4 text-sm text-muted">
          {report?.missing ? 'Compte rendu indisponible : cette cellule n\'est plus en mémoire (seules les dernières surveillances sont gardées).' : 'Chargement…'}
        </div>
      </div>
    )
  }
  const { cluster, comparison, scenario, race } = report
  const color = statusColor(cluster.status)
  const critical = cluster.status === 'CRITICAL_SLEEPER_CELL'
  const found = comparison?.filter((row) => row.state === 'ok').length
  const pending = comparison?.filter((row) => row.state === 'pending').length
  const differing = comparison?.filter((row) => row.state === 'diff').length
  // `viewNow` est l'horloge de l'écran, en retard sur le réseau : le réveil y arrive quand elle atteint son instant.
  const wakeOnScreenIn = scenario ? Math.ceil((scenario.wake_at_ms - viewNow) / 1000) : null
  const filePrefix = `${report.simulated ? 'SIMULATION-' : ''}${report.sar.report_id}`

  return (
    <div className="flex h-full flex-col">
      <div className="flex items-start justify-between gap-3 border-b border-line px-4 py-3">
        <div className="min-w-0">
          <div className="text-sm font-semibold">Compte rendu de détection</div>
          <div className="mt-1 flex flex-wrap items-center gap-1.5 text-[11px]">
            {report.simulated ? (
              <span className="rounded bg-[#f59e0b]/15 px-1.5 py-0.5 font-semibold text-[#fcd34d]">SIMULATION</span>
            ) : (
              <span className="rounded bg-kaspa/15 px-1.5 py-0.5 font-semibold text-kaspa">TRAFIC RÉEL</span>
            )}
            <span className="rounded border border-line px-1.5 py-0.5 font-mono text-muted">{report.network}</span>
            <span className="truncate font-mono text-muted" title={report.source}>source {shortAddress(report.source)}</span>
          </div>
        </div>
        <button onClick={onClose} className="shrink-0 rounded px-2 py-1 text-sm text-muted hover:bg-white/5 hover:text-white">← Fil d'alertes</button>
      </div>

      <div className="flex-1 overflow-y-auto">
        {/* 1. Ce que le moteur a trouvé */}
        <div className="border-l-[3px] px-4 py-3" style={{ borderColor: color }}>
          <div className="flex items-baseline justify-between gap-3">
            <span className="text-[15px] font-semibold" style={{ color }}>{STATUS_LABELS[cluster.status]}</span>
            <span className="font-mono text-sm text-white">risque {cluster.risk_score.toFixed(0)}/100</span>
          </div>
          <div className="mt-1.5 h-1.5 overflow-hidden rounded bg-white/[0.07]">
            <div className="h-full transition-all duration-500" style={{ width: `${cluster.risk_score}%`, background: color }} />
          </div>
          <div className="mt-2.5 text-[11px] font-semibold uppercase tracking-wide text-muted">Ce que le moteur a trouvé</div>
          <p className="mt-1 text-[13px] leading-relaxed text-[#d6dae0]">{report.headline}</p>
          {!report.watching && <p className="mt-1.5 text-[11px] text-muted">Surveillance terminée : ce compte rendu est figé.</p>}
        </div>
        <div className="grid grid-cols-3 gap-1.5 px-4 pb-3">
          <Tile label="Fantômes" value={cluster.ghost_count} />
          <Tile label="Montant dispersé" value={formatKas(cluster.fanout_total_kas)} />
          <Tile label="Sommeil" value={formatDuration(cluster.hibernation_ms)} />
          <Tile label="Réveils" value={`${cluster.wake_count} / ${cluster.ghost_count}`} accent={critical ? COLORS.CRITICAL : undefined} />
          <Tile label="σ du réveil" value={cluster.wake_sigma_ms != null ? `${cluster.wake_sigma_ms.toFixed(0)} ms` : '—'} accent={critical ? COLORS.CRITICAL : undefined} />
          <Tile label="Collecteurs" value={critical ? cluster.collectors.length : '—'} />
        </div>

        {/* 2. Simulation contre détection */}
        {comparison && (
          <Section title="Simulé / trouvé" aside={differing ? `${differing} écart(s)` : pending ? `${found} retrouvés · ${pending} en attente` : `${found} sur ${comparison.length} retrouvés`}>
            <p className="mb-2 text-[12px] leading-relaxed text-muted">
              Cette cellule est une démonstration injectée dans le flux. Le moteur ne connaît pas le scénario : il n'a lu que les
              montants et l'heure des blocs. Voici ce qui a été simulé, et ce qu'il a retrouvé.
            </p>
            <table className="w-full text-[12px]">
              <thead>
                <tr className="text-left text-[10px] uppercase tracking-wide text-muted">
                  <th className="py-1 font-medium">Élément</th>
                  <th className="py-1 font-medium">Simulé</th>
                  <th className="py-1 font-medium">Trouvé par le moteur</th>
                  <th />
                </tr>
              </thead>
              <tbody>
                {comparison.map((row) => {
                  const style = STATE_STYLE[row.state]
                  return (
                    <tr key={row.label} className="border-t border-line/60">
                      <td className="py-1.5 pr-2 text-[#c7ccd4]">{row.label}</td>
                      <td className="py-1.5 pr-2 font-mono text-white">{row.simulated}</td>
                      <td className="py-1.5 pr-2 font-mono" style={{ color: row.state === 'pending' ? COLORS.DORMANT : '#fff' }}>{row.found}</td>
                      <td className="py-1.5 text-right font-semibold" style={{ color: style.color }} title={style.label}>{style.icon}</td>
                    </tr>
                  )
                })}
              </tbody>
            </table>
            {pending > 0 && wakeOnScreenIn > 0 && (
              <p className="mt-2 text-[12px] text-[#fcd34d]">Réveil simulé à l'écran dans environ {wakeOnScreenIn} s.</p>
            )}
          </Section>
        )}

        {/* 3. Chronologie */}
        <Section title="Chronologie">
          <ol className="space-y-2">
            {report.events.map((event, index) => (
              <li key={index} className="flex gap-2.5 text-[12px]">
                <span className="mt-1 h-2.5 w-2.5 shrink-0 rounded-[2px]" style={{ background: statusColor(event.level) }} />
                <div className="min-w-0">
                  <div className="flex items-baseline gap-2">
                    <span className="font-semibold" style={{ color: statusColor(event.level) }}>{event.title}</span>
                    <span className="font-mono text-[11px] text-muted">{formatClock(event.at_ms)}</span>
                  </div>
                  <div className="text-[#c7ccd4]">{event.detail}</div>
                </div>
              </li>
            ))}
            {scenario && !critical && report.watching && (
              <li className="flex gap-2.5 text-[12px] opacity-60">
                <span className="mt-1 h-2.5 w-2.5 shrink-0 rounded-[2px] border border-dashed border-[#ef4444]" />
                <div>
                  <span className="font-semibold text-[#ef4444]">Réveil prévu par la simulation</span>
                  <span className="ml-2 font-mono text-[11px] text-muted">{formatClock(scenario.wake_at_ms + displayDelayMs)} à l'écran</span>
                </div>
              </li>
            )}
          </ol>
        </Section>

        {/* 4. Où sont partis les fonds */}
        <Section title="Où sont partis les fonds" aside={cluster.exit_taint.length ? `${cluster.exit_taint.length} portefeuilles` : null}>
          {cluster.exit_taint.length ? (
            <div className="space-y-1.5">
              {cluster.exit_taint.map((exit) => (
                <div key={exit.address} className="text-[12px]">
                  <div className="flex items-baseline justify-between gap-2">
                    <span className="truncate font-mono text-[11px] text-white" title={exit.address}>{shortAddress(exit.address)}</span>
                    <span className="shrink-0 text-muted">saut {exit.hop} · {formatKas(exit.tainted_kas)} contaminés</span>
                    <span className="w-14 shrink-0 text-right font-mono font-semibold text-[#c084fc]">{exit.taint_pct.toFixed(1)} %</span>
                  </div>
                  <div className="mt-0.5 h-1 overflow-hidden rounded bg-white/[0.07]">
                    <div className="h-full bg-[#a855f7]" style={{ width: `${exit.taint_pct}%` }} />
                  </div>
                </div>
              ))}
              <p className="pt-1 text-[11px] text-muted">Un pourcentage sous 100 % signale un mélange avec des fonds propres.</p>
            </div>
          ) : (
            <p className="text-[12px] text-muted">
              {critical ? 'Les fonds sont encore chez les collecteurs.' : 'Rien à suivre tant que la cellule ne s\'est pas réveillée : la contamination part du réveil.'}
            </p>
          )}
        </Section>

        {/* 5. Course contre la montre */}
        {race && (
          <Section title="Délai pour agir">
            <div className="space-y-1 text-[12px]">
              <div className="flex justify-between"><span className="text-[#c7ccd4]">Signature complète (fin de la rafale de réveil)</span><span className="font-mono text-white">{formatClock(race.detected_ms)}</span></div>
              <div className="flex justify-between"><span className="text-[#c7ccd4]">Alerte confirmable sur Kaspa (hypothèse : ~1 s)</span><span className="font-mono text-white">+{formatDuration(race.alert_delay_ms)}</span></div>
              <div className="flex justify-between"><span className="text-[#c7ccd4]">Premier mouvement des fonds collectés</span><span className="font-mono text-white">{race.exit_delay_ms != null ? `+${formatDuration(race.exit_delay_ms)}` : 'pas encore'}</span></div>
              {race.margin_ms != null && (
                <div className="flex justify-between border-t border-line/60 pt-1 font-semibold"><span className="text-kaspa">Marge pour bloquer un dépôt</span><span className="font-mono text-kaspa">{formatDuration(race.margin_ms)}</span></div>
              )}
            </div>
            <p className="mt-2 text-[11px] text-muted">
              Le réveil s'étale sur {race.wake_window_blocks_kaspa.toFixed(0)} blocs Kaspa de 100 ms, contre {race.wake_window_blocks_ethereum.toFixed(2)} bloc Ethereum :
              sur une chaîne à 12 s par bloc, cet écart-type ne serait pas mesurable.
            </p>
          </Section>
        )}

        {/* 6. Rapport du copilote */}
        <Section title="Rapport du copilote" aside="gabarit déterministe, sans LLM">
          <div className="rounded-md border border-line bg-ink/60 p-3">
            <Markdown text={report.report} />
          </div>
          <div className="mt-2 grid grid-cols-2 gap-2">
            <button onClick={() => download(`${filePrefix}.json`, JSON.stringify(report.sar, null, 2), 'application/json')} className="rounded-md border border-kaspa/50 px-2 py-1.5 text-[12px] text-kaspa hover:bg-kaspa/10">
              Exporter le pré-SAR (JSON)
            </button>
            <button onClick={() => download(`${filePrefix}.md`, report.sar_markdown, 'text/markdown')} className="rounded-md border border-kaspa/50 px-2 py-1.5 text-[12px] text-kaspa hover:bg-kaspa/10">
              Exporter le pré-SAR (Markdown)
            </button>
          </div>
          {report.simulated && <p className="mt-1.5 text-[11px] text-[#fcd34d]">Les exports portent la mention « SIMULATION » : ils ne décrivent pas une activité réelle.</p>}
        </Section>

        <Fold title={`Transactions retenues (${report.transactions.length})`}>
          <div className="space-y-1">
            {report.transactions.map((tx) => {
              const [label, phaseColor] = PHASE[tx.phase]
              return (
                <div key={tx.tx_id} className="flex items-center gap-2 rounded bg-white/[0.03] px-2 py-1 font-mono text-[11px]">
                  <span className="w-[68px] shrink-0 font-sans font-semibold" style={{ color: phaseColor }}>{label}</span>
                  <span className="flex-1 truncate" title={tx.tx_id}>{tx.tx_id}</span>
                  <span className="shrink-0 text-muted">{formatClock(tx.block_time_ms)}</span>
                  <span className="w-[86px] shrink-0 text-right">{formatKas(tx.kas)}</span>
                </div>
              )
            })}
          </div>
        </Fold>
        <Fold title={`Adresses (${cluster.ghost_count} fantômes, ${cluster.collectors.length} collecteurs)`}>
          <div className="space-y-2 font-mono text-[11px]">
            <div><div className="font-sans text-[10px] uppercase tracking-wide text-muted">Source</div><div className="break-all text-white">{cluster.source_address}</div></div>
            <div>
              <div className="font-sans text-[10px] uppercase tracking-wide text-muted">Fantômes</div>
              {cluster.ghost_addresses.map((address) => <div key={address} className="break-all text-[#c7ccd4]">{address}</div>)}
            </div>
            {cluster.collectors.length > 0 && (
              <div>
                <div className="font-sans text-[10px] uppercase tracking-wide text-muted">Collecteurs</div>
                {cluster.collectors.map((address) => <div key={address} className="break-all text-[#c7ccd4]">{address}</div>)}
              </div>
            )}
          </div>
        </Fold>
      </div>
    </div>
  )
}
