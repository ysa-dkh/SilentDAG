// Palette inspirée de Kaspa DAGViz. Les statuts viennent du moteur (contracts.NODE_STATUSES).
export const COLORS = {
  background: '#141416',
  legit: '#3B5978',
  legitBright: '#4A7096',
  link: '#2D3238',
  flow: '#49EACB',
  SUSPECT: '#FACC15',
  DORMANT: '#F59E0B',
  CRITICAL_SLEEPER_CELL: '#EF4444',
  CRITICAL: '#EF4444',
  TAINTED: '#A855F7',
  CLEARED: '#4A7096',
  FANOUT_DETECTED: '#FACC15', // statut de cluster du moteur : même jaune que SUSPECT
  CAPTURE: '#49EACB', // événement « dispersion capturée » d'une chronologie
}

export const STATUS_LABELS = {
  LEGIT: 'Légitime',
  SUSPECT: 'Dispersion suspecte',
  DORMANT: 'Fantôme en veille',
  CRITICAL_SLEEPER_CELL: 'Cellule dormante réveillée',
  CRITICAL: 'Réveil synchronisé',
  TAINTED: 'Fonds contaminés',
  CLEARED: 'Disculpée',
  FANOUT_DETECTED: 'Dispersion suspecte',
}

export const ROLE_LABELS = { source: 'Source', ghost: 'Fantôme', collector: 'Collecteur', relay: 'Relais' }

export const statusColor = (status) => COLORS[status] || COLORS.legit

export const shortAddress = (address) => {
  const [prefix, body] = address.includes(':') ? address.split(':') : ['', address]
  return `${prefix ? prefix + ':' : ''}${body.slice(0, 6)}…${body.slice(-4)}`
}

export const formatKas = (kas) => `${Number(kas).toLocaleString('fr-FR', { maximumFractionDigits: 2 })} KAS`

export const formatDuration = (ms) => {
  if (ms == null) return '—'
  if (ms < 1000) return `${Math.round(ms)} ms`
  if (ms < 60_000) return `${(ms / 1000).toFixed(1)} s`
  const minutes = ms / 60_000
  return minutes >= 90 ? `${(minutes / 60).toFixed(1)} h` : `${Math.round(minutes)} min`
}

export const formatClock = (ms) => new Date(ms).toLocaleTimeString('fr-FR')
