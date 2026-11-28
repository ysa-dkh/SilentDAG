// Appels au backend FastAPI (server.py). Toutes les routes sont sous /api.
async function request(path, options) {
  const response = await fetch(`/api${path}`, options)
  if (!response.ok) {
    const body = await response.json().catch(() => ({}))
    throw new Error(body.detail || `Erreur ${response.status}`)
  }
  return response.json()
}

const post = (path, body) =>
  request(path, { method: 'POST', headers: { 'content-type': 'application/json' }, body: JSON.stringify(body ?? {}) })

export const api = {
  capture: (network, live) => post('/lab/capture', { network, live }),
  inject: (attack) => post('/lab/inject', attack),
  node: (address, step) => request(`/lab/node?step=${step}&address=${encodeURIComponent(address)}`),
  livePoll: (network, after) => request(`/live/poll?network=${network}${after == null ? '' : `&after=${after}`}`),
  liveSimulate: (network) => post(`/live/simulate?network=${network}`),
  liveCell: (network, source, asOf) => request(`/live/cell?network=${network}&as_of=${asOf}&source=${encodeURIComponent(source)}`),
}
