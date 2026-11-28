import { useEffect, useState } from 'react'
import { COLORS, STATUS_LABELS, ROLE_LABELS, statusColor, formatKas, formatDuration, formatClock } from '../theme.js'

/* Panneau latéral droit : fiche technique d'une adresse et rapport du copilote. */

function Row({ label, children }) {
  return (
    <div className="flex items-baseline justify-between gap-3 border-b border-line/60 py-1.5 text-sm">
      <span className="text-muted">{label}</span>
      <span className="text-right font-mono text-[13px]">{children}</span>
    </div>
  )
}

/** Rendu minimal du Markdown produit par copilot_explainer (titres, listes, tableaux, gras, code). */
export function Markdown({ text }) {
  const inline = (line) =>
    line.split(/(\*\*[^*]+\*\*|`[^`]+`)/g).map((part, index) =>
      part.startsWith('**') ? (
        <strong key={index} className="text-white">{part.slice(2, -2)}</strong>
      ) : part.startsWith('`') ? (
        <code key={index} className="break-all font-mono text-[11px] text-kaspa">{part.slice(1, -1)}</code>
      ) : (
        part
      ),
    )
  const blocks = []
  let table = []
  const flushTable = () => {
    if (!table.length) return
    const rows = table.filter((row) => !/^\|[\s|:-]+\|$/.test(row)).map((row) => row.split('|').slice(1, -1))
    blocks.push(
      <div key={`t${blocks.length}`} className="my-2 overflow-x-auto">
        <table className="w-full text-left text-[11px]">
          <tbody>
            {rows.map((cells, r) => (
              <tr key={r} className="border-b border-line/60">
                {cells.map((cell, c) => (
                  <td key={c} className={`px-1.5 py-1 align-top ${r === 0 ? 'text-muted' : ''}`}>{inline(cell.trim())}</td>
                ))}
              </tr>
            ))}
          </tbody>
        </table>
      </div>,
    )
    table = []
  }
  for (const line of text.split('\n')) {
    if (line.startsWith('|')) {
      table.push(line.trim())
      continue
    }
    flushTable()
    const key = blocks.length
    if (line.startsWith('### ')) blocks.push(<h4 key={key} className="mt-3 text-xs font-semibold uppercase tracking-wide text-muted">{line.slice(4)}</h4>)
    else if (line.startsWith('## ')) blocks.push(<h3 key={key} className="text-sm font-semibold text-white">{inline(line.slice(3))}</h3>)
    else if (line.startsWith('- ')) blocks.push(<li key={key} className="ml-4 list-disc text-[13px] leading-relaxed">{inline(line.slice(2))}</li>)
    else if (line.trim()) blocks.push(<p key={key} className="text-[13px] leading-relaxed">{inline(line)}</p>)
  }
  flushTable()
  return <div className="space-y-1 text-[#c7ccd4]">{blocks}</div>
}

// Pont local vers Claude Code (scripts/claude_bridge.py) : lancé sur la machine du présentateur.
const CLAUDE_BRIDGE = 'http://127.0.0.1:8787'

function AskClaude({ cluster }) {
  const [state, setState] = useState({ status: 'idle', text: '' })
  useEffect(() => setState({ status: 'idle', text: '' }), [cluster])
  async function ask() {
    setState({ status: 'loading', text: '' })
    try {
      const response = await fetch(`${CLAUDE_BRIDGE}/ask`, {
        method: 'POST', headers: { 'content-type': 'application/json' }, body: JSON.stringify({ cluster }),
      })
      const body = await response.json()
      if (!response.ok) throw new Error(body.error || `Erreur ${response.status}`)
      setState({ status: 'done', text: body.text })
    } catch (error) {
      const offline = error instanceof TypeError  // pont injoignable
      setState({ status: 'error', text: offline ? 'Claude Code non connecté sur cette machine.' : error.message })
    }
  }
  return (
    <div className="mt-3">
      <button onClick={ask} disabled={state.status === 'loading'}
        className="w-full rounded-md border border-[#d97757]/60 px-3 py-2 text-sm text-[#d97757] hover:bg-[#d97757]/10 disabled:opacity-50">
        {state.status === 'loading' ? 'Claude analyse l\'alerte…' : 'Demander à Claude'}
      </button>
      {state.status === 'done' && (
        <div className="mt-2 rounded-md border border-[#d97757]/40 bg-ink/60 p-3">
          <div className="mb-1 text-[11px] uppercase tracking-wide text-muted">Synthèse de Claude (à partir des métriques)</div>
          <Markdown text={state.text} />
        </div>
      )}
      {state.status === 'error' && <div className="mt-2 text-xs text-muted">{state.text}</div>}
    </div>
  )
}

export default function NodeDrawer({ detail, loading, onClose }) {
  if (!detail && !loading) return null
  const cluster = detail?.cluster
  const color = detail ? statusColor(detail.status) : COLORS.legit
  return (
    <aside className="flex h-full w-[400px] shrink-0 flex-col border-l border-line bg-panel">
      <div className="flex items-center justify-between border-b border-line px-4 py-3">
        <div className="flex items-center gap-2">
          <span className="h-3 w-3 rounded-[3px]" style={{ background: color, boxShadow: `0 0 10px ${color}` }} />
          <span className="text-sm font-semibold">{detail ? STATUS_LABELS[detail.status] : 'Chargement…'}</span>
          {detail?.role && <span className="rounded border border-line px-1.5 py-0.5 text-[11px] text-muted">{ROLE_LABELS[detail.role]}</span>}
        </div>
        <button onClick={onClose} className="rounded px-2 py-1 text-muted hover:bg-white/5 hover:text-white">✕</button>
      </div>
      {detail && (
        <div className="flex-1 overflow-y-auto px-4 py-3">
          <div className="text-[11px] uppercase tracking-wide text-muted">Adresse</div>
          <div className="mb-3 break-all font-mono text-[12px] text-white">{detail.address}</div>

          <Row label="Score de risque">{cluster ? `${cluster.risk_score.toFixed(0)} / 100` : '—'}</Row>
          <Row label="Taux de contamination">
            {detail.taint ? `${detail.taint.taint_pct.toFixed(2)} % (saut ${detail.taint.hop})` : detail.status === 'LEGIT' ? '0 %' : '—'}
          </Row>
          <Row label="Écart-type du réveil σΔt">{cluster?.wake_sigma_ms != null ? `${cluster.wake_sigma_ms.toFixed(1)} ms` : '—'}</Row>
          <Row label="Hibernation">{cluster ? formatDuration(cluster.hibernation_ms) : '—'}</Row>
          <Row label="Reçu / envoyé">{formatKas(detail.received_kas)} / {formatKas(detail.sent_kas)}</Row>
          <Row label="Cellule">{cluster ? `${cluster.cluster_id} · ${cluster.ghost_count} fantômes` : '—'}</Row>

          <div className="mt-4 text-[11px] uppercase tracking-wide text-muted">Transactions UTXO ({detail.tx_count})</div>
          <div className="mt-1 space-y-1">
            {detail.transactions.map((tx) => (
              <div key={tx.tx_id} className="flex items-center justify-between gap-2 rounded bg-white/[0.03] px-2 py-1 font-mono text-[11px]">
                <span className={tx.direction === 'out' ? 'text-[#f59e0b]' : 'text-kaspa'}>{tx.direction === 'out' ? '↗' : '↙'}</span>
                <span className="flex-1 truncate" title={tx.tx_id}>{tx.tx_id}</span>
                <span className="text-muted">{formatClock(tx.block_time_ms)}</span>
                <span>{formatKas(tx.kas)}</span>
              </div>
            ))}
            {!detail.transactions.length && <div className="text-xs text-muted">Aucune transaction à cette étape.</div>}
          </div>

          <div className="mt-4 text-[11px] uppercase tracking-wide text-muted">Rapport du copilote</div>
          {detail.report ? (
            <div className="mt-1 rounded-md border border-line bg-ink/60 p-3">
              <Markdown text={detail.report} />
            </div>
          ) : (
            <div className="mt-1 text-xs text-muted">Adresse sans alerte : aucun rapport. Le copilote n'explique que les cellules signalées par le moteur.</div>
          )}
          {detail.cluster && <AskClaude cluster={detail.cluster} />}
          {detail.sar && (
            <button
              onClick={() => {
                const blob = new Blob([JSON.stringify(detail.sar, null, 2)], { type: 'application/json' })
                const link = Object.assign(document.createElement('a'), { href: URL.createObjectURL(blob), download: `${detail.sar.report_id}.json` })
                link.click()
                URL.revokeObjectURL(link.href)
              }}
              className="mt-3 w-full rounded-md border border-kaspa/50 px-3 py-2 text-sm text-kaspa hover:bg-kaspa/10"
            >
              Exporter le pré-SAR (JSON)
            </button>
          )}
        </div>
      )}
    </aside>
  )
}
