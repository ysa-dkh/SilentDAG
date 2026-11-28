import { useEffect, useRef, useState } from 'react'
import { COLORS, STATUS_LABELS, ROLE_LABELS, statusColor, shortAddress, formatKas } from '../theme.js'

/*
 * Rendu Canvas façon Kaspa DAGViz : petits carrés arrondis portant un identifiant hexadécimal,
 * écoulement de gauche à droite, fondu vers le passé.
 *
 *   <DagVisualizer />  graphe d'adresses du laboratoire (colonnes = temps, positions calculées par scene.py)
 *   <DagStream />      flux continu des blocs de chaîne et de leurs transactions (Live DAG Monitor)
 *
 * Les deux partagent drawSquare / drawLink. Tout l'état d'animation vit dans des refs : React ne
 * re-rend rien pendant le défilement, la boucle requestAnimationFrame dessine à 60 images/s.
 */

const COL_W = 46
const ROW_H = 30
const NODE = 22
const FADE_COLS = 26
const DARK_TEXT = new Set([COLORS.SUSPECT, COLORS.DORMANT])

const clamp = (value, low, high) => Math.max(low, Math.min(high, value))
const lerp = (a, b, t) => a + (b - a) * t

function hexToRgb(hex) {
  const n = parseInt(hex.slice(1), 16)
  return [(n >> 16) & 255, (n >> 8) & 255, n & 255]
}
const rgb = ([r, g, b]) => `rgb(${r | 0},${g | 0},${b | 0})`

export function drawSquare(ctx, x, y, size, color, { label, alpha = 1, glow = 0, outline, dashed } = {}) {
  if (alpha <= 0.01 || size < 1) return
  ctx.save()
  ctx.globalAlpha = alpha
  if (glow > 0) {
    ctx.shadowColor = color
    ctx.shadowBlur = glow
  }
  ctx.fillStyle = color
  ctx.beginPath()
  ctx.roundRect(x - size / 2, y - size / 2, size, size, Math.max(1.5, size * 0.18))
  ctx.fill()
  ctx.shadowBlur = 0
  if (outline) {
    ctx.strokeStyle = outline
    ctx.lineWidth = 2
    if (dashed) ctx.setLineDash([3, 3])
    ctx.stroke()
  }
  if (label && size >= 15) {
    ctx.fillStyle = DARK_TEXT.has(color) ? '#141416' : 'rgba(255,255,255,0.94)'
    ctx.font = `600 ${Math.round(size * 0.46)}px ui-monospace, Menlo, Consolas, monospace`
    ctx.textAlign = 'center'
    ctx.textBaseline = 'middle'
    ctx.fillText(label, x, y + 0.5)
  }
  ctx.restore()
}

export function drawLink(ctx, x1, y1, x2, y2, color, { width = 1, alpha = 1, glow = 0, dash } = {}) {
  if (alpha <= 0.01) return
  ctx.save()
  ctx.globalAlpha = alpha
  ctx.strokeStyle = color
  ctx.lineWidth = width
  if (glow > 0) {
    ctx.shadowColor = color
    ctx.shadowBlur = glow
  }
  if (dash) {
    ctx.setLineDash(dash.pattern)
    ctx.lineDashOffset = dash.offset
  }
  const bend = Math.max(12, Math.abs(x2 - x1) * 0.5)
  ctx.beginPath()
  ctx.moveTo(x1, y1)
  ctx.bezierCurveTo(x1 + bend, y1, x2 - bend, y2, x2, y2)
  ctx.stroke()
  ctx.restore()
}

/** Ajuste le canvas à son conteneur (écrans haute densité compris). Renvoie [largeur, hauteur] en px CSS. */
function fitCanvas(canvas) {
  const ratio = window.devicePixelRatio || 1
  const width = canvas.clientWidth
  const height = canvas.clientHeight
  if (canvas.width !== Math.round(width * ratio) || canvas.height !== Math.round(height * ratio)) {
    canvas.width = Math.round(width * ratio)
    canvas.height = Math.round(height * ratio)
  }
  const ctx = canvas.getContext('2d')
  ctx.setTransform(ratio, 0, 0, ratio, 0, 0)
  return [ctx, width, height]
}

function fadeLeftEdge(ctx, height) {
  const gradient = ctx.createLinearGradient(0, 0, 150, 0)
  gradient.addColorStop(0, COLORS.background)
  gradient.addColorStop(1, 'rgba(20,20,22,0)')
  ctx.fillStyle = gradient
  ctx.fillRect(0, 0, 150, height)
}

function Tooltip({ tip }) {
  if (!tip) return null
  return (
    <div
      className="pointer-events-none absolute z-10 rounded-md border border-line bg-panel/95 px-3 py-2 text-xs shadow-xl"
      style={{ left: tip.x + 14, top: tip.y + 14, maxWidth: 280 }}
    >
      {tip.lines.map((line, index) => (
        <div key={index} className={index === 0 ? 'font-mono text-[11px] text-white' : 'text-muted'}>
          {line}
        </div>
      ))}
    </div>
  )
}

// --------------------------------------------------------------------------- //
// Laboratoire : graphe d'adresses, une colonne par instant
// --------------------------------------------------------------------------- //

export default function DagVisualizer({ nodes, edges, states, nowMs, selected, onSelect, viewKey }) {
  const canvasRef = useRef(null)
  const model = useRef({ camera: { x: 0, y: 0, zoom: 0.8, manual: false }, anim: new Map(), hits: [], drag: null })
  const [tip, setTip] = useState(null)
  model.current.props = { nodes, edges, states, nowMs, selected }

  useEffect(() => {
    model.current.camera.manual = false // nouvelle étape ou nouvelle scène : la caméra recadre toute seule
  }, [viewKey])

  useEffect(() => {
    const canvas = canvasRef.current
    const m = model.current
    let raf

    const frame = (time) => {
      raf = requestAnimationFrame(frame)
      const [ctx, W, H] = fitCanvas(canvas)
      if (!W || !H) return
      const { nodes, edges, states, nowMs, selected } = m.props
      ctx.fillStyle = COLORS.background
      ctx.fillRect(0, 0, W, H)

      const visible = nodes.filter((node) => node.first_ms <= nowMs)
      if (!visible.length) return
      const byId = new Map(visible.map((node) => [node.id, node]))
      const nowCol = visible.reduce((max, node) => Math.max(max, node.col), 0)
      const flagged = visible.filter((node) => states[node.id])

      // Caméra : cadre la cellule jusqu'à « maintenant », sinon les dernières colonnes.
      const cam = m.camera
      if (!cam.manual) {
        const focus = flagged.length ? flagged : visible.filter((node) => node.col >= nowCol - 22)
        const minCol = Math.min(...focus.map((n) => n.col)) - 2
        const maxCol = nowCol + 2
        const minRow = Math.min(...focus.map((n) => n.row), -5)
        const maxRow = Math.max(...focus.map((n) => n.row), 5)
        const zoom = clamp(Math.min((W - 60) / ((maxCol - minCol) * COL_W), (H - 70) / ((maxRow - minRow + 2) * ROW_H)), 0.28, 1.25)
        cam.x = lerp(cam.x, ((minCol + maxCol) / 2) * COL_W, 0.08)
        cam.y = lerp(cam.y, ((minRow + maxRow) / 2) * ROW_H, 0.08)
        cam.zoom = lerp(cam.zoom, zoom, 0.08)
      }
      const sx = (col) => W / 2 + (col * COL_W - cam.x) * cam.zoom
      const sy = (row) => H / 2 + (row * ROW_H - cam.y) * cam.zoom
      const size = NODE * cam.zoom
      const fade = (node) => (states[node.id] ? 1 : clamp(1 - (nowCol - node.col - 4) / FADE_COLS, 0.13, 1))

      // Arêtes
      for (const edge of edges) {
        if (edge.first_ms > nowMs) continue
        const a = byId.get(edge.source)
        const b = byId.get(edge.target)
        if (!a || !b) continue
        const x1 = sx(a.col) + size / 2
        const x2 = sx(b.col) - size / 2
        if ((x1 < -50 && x2 < -50) || (x1 > W + 50 && x2 > W + 50)) continue
        const from = states[a.id]
        const to = states[b.id]
        if (from && to) {
          const critical = to.status === 'CRITICAL_SLEEPER_CELL'
          drawLink(ctx, x1, sy(a.row), x2, sy(b.row), statusColor(to.status), {
            width: critical ? 1.8 : 1.4,
            alpha: 0.9,
            glow: critical ? 8 : 0,
            dash: critical ? { pattern: [7, 5], offset: -time / 28 } : null,
          })
        } else if (nowCol - b.col <= 1) {
          drawLink(ctx, x1, sy(a.row), x2, sy(b.row), COLORS.flow, { width: 1.8, alpha: 0.8 }) // flux actif
        } else {
          drawLink(ctx, x1, sy(a.row), x2, sy(b.row), COLORS.link, { alpha: Math.max(0.35, Math.min(fade(a), fade(b))) })
        }
      }

      // Nœuds
      m.hits = []
      const alive = new Set()
      for (const node of visible) {
        alive.add(node.id)
        const x = sx(node.col)
        const y = sy(node.row)
        const state = states[node.id]
        const target = hexToRgb(state ? statusColor(state.status) : nowCol - node.col <= 1 ? COLORS.legitBright : COLORS.legit)
        let anim = m.anim.get(node.id)
        if (!anim) {
          anim = { born: time, color: target }
          m.anim.set(node.id, anim)
        }
        anim.color = anim.color.map((channel, i) => lerp(channel, target[i], 0.12))
        if (x < -30 || x > W + 30 || y < -30 || y > H + 30) continue
        const scale = clamp((time - anim.born) / 350, 0, 1)
        const pulse = 0.5 + 0.5 * Math.sin(time / 420 + node.col)
        const glow = !state ? 0 : state.status === 'DORMANT' ? 6 + 8 * pulse : state.status === 'CRITICAL_SLEEPER_CELL' ? 14 : 8
        drawSquare(ctx, x, y, size * (0.4 + 0.6 * scale), rgb(anim.color), {
          label: node.short,
          alpha: fade(node) * scale,
          glow,
          outline: node.id === selected ? '#ffffff' : null,
        })
        m.hits.push({ id: node.id, x, y, r: Math.max(size / 2, 6) })
      }
      for (const id of m.anim.keys()) if (!alive.has(id)) m.anim.delete(id) // retour en arrière : réapparition animée
      fadeLeftEdge(ctx, H)
    }
    raf = requestAnimationFrame(frame)

    const pick = (event) => {
      const box = canvas.getBoundingClientRect()
      const px = event.clientX - box.left
      const py = event.clientY - box.top
      const hit = m.hits.findLast((h) => Math.abs(h.x - px) <= h.r && Math.abs(h.y - py) <= h.r)
      return [hit, px, py]
    }
    const onMove = (event) => {
      if (m.drag) {
        m.camera.manual = true
        m.camera.x -= event.movementX / m.camera.zoom
        m.camera.y -= event.movementY / m.camera.zoom
        m.drag.moved = true
        return
      }
      const [hit, px, py] = pick(event)
      canvas.style.cursor = hit ? 'pointer' : 'grab'
      if (!hit) return setTip(null)
      const state = m.props.states[hit.id]
      const lines = [shortAddress(hit.id), STATUS_LABELS[state?.status || 'LEGIT']]
      if (state?.role) lines.push(`Rôle : ${ROLE_LABELS[state.role]}`)
      if (state?.status === 'TAINTED' && state.role !== 'relay') lines.push(`Contamination : ${state.taint_pct.toFixed(1)} %`)
      setTip({ x: px, y: py, lines })
    }
    const onDown = () => (m.drag = { moved: false })
    const onUp = (event) => {
      const wasDrag = m.drag?.moved
      m.drag = null
      if (wasDrag) return
      const [hit] = pick(event)
      if (hit) onSelectRef.current?.(hit.id)
    }
    const onWheel = (event) => {
      event.preventDefault()
      m.camera.manual = true
      m.camera.zoom = clamp(m.camera.zoom * (event.deltaY < 0 ? 1.12 : 0.89), 0.2, 3)
    }
    const onLeave = () => {
      m.drag = null
      setTip(null)
    }
    const onDouble = () => (m.camera.manual = false)
    canvas.addEventListener('mousemove', onMove)
    canvas.addEventListener('mousedown', onDown)
    canvas.addEventListener('mouseup', onUp)
    canvas.addEventListener('mouseleave', onLeave)
    canvas.addEventListener('dblclick', onDouble)
    canvas.addEventListener('wheel', onWheel, { passive: false })
    return () => {
      cancelAnimationFrame(raf)
      canvas.removeEventListener('mousemove', onMove)
      canvas.removeEventListener('mousedown', onDown)
      canvas.removeEventListener('mouseup', onUp)
      canvas.removeEventListener('mouseleave', onLeave)
      canvas.removeEventListener('dblclick', onDouble)
      canvas.removeEventListener('wheel', onWheel)
    }
  }, [])

  const onSelectRef = useRef(onSelect)
  onSelectRef.current = onSelect

  return (
    <div className="relative h-full w-full">
      <canvas ref={canvasRef} className="block h-full w-full" />
      <Tooltip tip={tip} />
    </div>
  )
}

// --------------------------------------------------------------------------- //
// Temps réel : les blocs de chaîne entrent à droite et glissent vers la gauche
// --------------------------------------------------------------------------- //

export const STREAM_DELAY_MS = 28_000 // retard d'affichage : absorbe l'indexation de l'API et l'intervalle de lecture
const SPEED = 110 // pixels par seconde
const RIGHT_PAD = 70
const BLOCK = 20
const TX = 9
const MAX_TX = 12

const LANES = [0, -1, 1, -2, 2] // rangées de blocs : comme dans un DAG, les blocs proches se décalent
const LANE_H = 28
const MAX_LINK_GAP_MS = 3000

export function DagStream({ bufferRef, clockOffsetRef, delayRef, frozenNowRef, onSelect }) {
  const canvasRef = useRef(null)
  const hitsRef = useRef([])
  const [tip, setTip] = useState(null)
  const onSelectRef = useRef(onSelect)
  onSelectRef.current = onSelect

  useEffect(() => {
    const canvas = canvasRef.current
    let raf
    const frame = (time) => {
      raf = requestAnimationFrame(frame)
      const [ctx, W, H] = fitCanvas(canvas)
      if (!W || !H) return
      ctx.fillStyle = COLORS.background
      ctx.fillRect(0, 0, W, H)
      // En pause, l'écran reste figé sur l'instant où l'on a appuyé.
      const viewNow = frozenNowRef?.current ?? Date.now() + clockOffsetRef.current - (delayRef?.current ?? STREAM_DELAY_MS)
      const mid = H / 2
      const hits = []
      let previous = null
      const lastX = new Map() // dernière abscisse occupée dans chaque rangée
      for (const block of bufferRef.current) {
        const age = viewNow - block.time_ms
        if (age < 0) break // pas encore à l'écran
        const x = W - RIGHT_PAD - (age * SPEED) / 1000
        if (x < -40) continue
        if (block.lane === undefined) {
          // Première rangée libre : un bloc ne recouvre jamais son voisin, même à 10 blocs/s.
          block.lane = LANES.find((l) => block.time_ms - (lastX.get(l) ?? -Infinity) >= 260) ?? LANES[0]
        }
        lastX.set(block.lane, block.time_ms)
        const y = mid + block.lane * LANE_H
        const alpha = clamp((x - 10) / (W * 0.42), 0, 1)
        const scale = clamp(age / 260, 0, 1)
        if (previous && previous.x > -40 && block.time_ms - previous.time_ms < MAX_LINK_GAP_MS) {
          drawLink(ctx, previous.x + BLOCK / 2, previous.y, x - BLOCK / 2, y, COLORS.flow, {
            width: 2.4,
            alpha: Math.min(alpha, previous.alpha) * 0.85,
          })
        }
        const shown = block.txs.slice(0, MAX_TX)
        // Les transactions s'empilent à l'extérieur de la bande des blocs : en haut ou en bas selon la rangée.
        const up = mid - 2 * LANE_H - BLOCK / 2 - 12
        const down = mid + 2 * LANE_H + BLOCK / 2 + 12
        const sideOf = (index) => (block.lane < 0 ? -1 : block.lane > 0 ? 1 : index % 2 ? 1 : -1)
        const rank = (index) => (block.lane === 0 ? Math.floor(index / 2) : index)
        shown.forEach((tx, index) => {
          const side = sideOf(index)
          const ty = (side < 0 ? up : down) + side * rank(index) * (TX + 4)
          const flagColor = tx.flag ? statusColor(tx.flag) : null
          if (index < (block.lane === 0 ? 2 : 1)) {
            ctx.save()
            ctx.globalAlpha = alpha * 0.9
            ctx.strokeStyle = COLORS.link
            ctx.beginPath()
            ctx.moveTo(x, y + side * (BLOCK / 2))
            ctx.lineTo(x, side < 0 ? up : down)
            ctx.stroke()
            ctx.restore()
          }
          if (flagColor) {
            const ring = ((time / 900 + index * 0.2) % 1) * 16
            ctx.save()
            ctx.globalAlpha = alpha * (1 - ring / 16) * 0.8
            ctx.strokeStyle = flagColor
            ctx.lineWidth = 1.5
            ctx.strokeRect(x - 7 - ring / 2, ty - 7 - ring / 2, 14 + ring, 14 + ring)
            ctx.restore()
          }
          drawSquare(ctx, x, ty, (flagColor ? 14 : TX) * scale, flagColor || COLORS.legit, { alpha, glow: flagColor ? 12 : 0 })
          hits.push({ kind: 'tx', item: tx, block, x, y: ty, r: flagColor ? 8 : 6 })
        })
        const flaggedBlock = block.txs.find((tx) => tx.flag)
        drawSquare(ctx, x, y, BLOCK * (0.4 + 0.6 * scale), flaggedBlock ? statusColor(flaggedBlock.flag) : COLORS.legitBright, {
          label: block.short,
          alpha,
          glow: flaggedBlock ? 14 : 0,
          outline: block.simulated ? '#ffffff' : null,
          dashed: block.simulated,
        })
        hits.push({ kind: 'block', item: block, block, x, y, r: BLOCK / 2 })
        previous = { x, y, alpha, time_ms: block.time_ms }
      }
      hitsRef.current = hits
      fadeLeftEdge(ctx, H)
    }
    raf = requestAnimationFrame(frame)

    const pick = (event) => {
      const box = canvas.getBoundingClientRect()
      const px = event.clientX - box.left
      const py = event.clientY - box.top
      return [hitsRef.current.findLast((h) => Math.abs(h.x - px) <= h.r + 2 && Math.abs(h.y - py) <= h.r + 2), px, py]
    }
    const onMove = (event) => {
      const [hit, px, py] = pick(event)
      canvas.style.cursor = hit ? 'pointer' : 'default'
      if (!hit) return setTip(null)
      const lines =
        hit.kind === 'block'
          ? [`Bloc ${hit.item.hash.slice(0, 16)}…`, `${hit.item.txs.length} transactions · score DAA ${hit.item.daa_score}`]
          : [`Tx ${hit.item.id.slice(0, 16)}…`, `${hit.item.outputs} sorties · ${formatKas(hit.item.kas)}`]
      if (hit.item.flag) lines.push(STATUS_LABELS[hit.item.flag])
      if (hit.block.simulated) lines.push('Simulation de démonstration')
      setTip({ x: px, y: py, lines })
    }
    const onClick = (event) => {
      const [hit] = pick(event)
      if (hit) onSelectRef.current?.(hit)
    }
    const onLeave = () => setTip(null)
    canvas.addEventListener('mousemove', onMove)
    canvas.addEventListener('click', onClick)
    canvas.addEventListener('mouseleave', onLeave)
    return () => {
      cancelAnimationFrame(raf)
      canvas.removeEventListener('mousemove', onMove)
      canvas.removeEventListener('click', onClick)
      canvas.removeEventListener('mouseleave', onLeave)
    }
  }, [bufferRef, clockOffsetRef, frozenNowRef])

  return (
    <div className="relative h-full w-full">
      <canvas ref={canvasRef} className="block h-full w-full" />
      <Tooltip tip={tip} />
    </div>
  )
}
