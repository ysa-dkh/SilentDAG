"""API de SilentDAG pour le frontend React (Snapshot & Attack Lab, Live DAG Monitor).

    uvicorn server:app --port 8000        # ou ./start.sh

Aucune logique de détection ici : les routes appellent l'ingestor, le moteur (`sleep_detector`),
le copilote et le moniteur temps réel, puis mettent le résultat en forme pour l'écran (`scene`).
"""
from __future__ import annotations

from pathlib import Path

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

import kaspa_ingestor as ingestor
import scene
from contracts import SOMPI_PER_KAS, validate_analysis
from copilot_explainer import build_sar, explain_cluster, sar_to_markdown
from live_monitor import LiveMonitor
from sleep_detector import analyze

FRONTEND_DIST = Path(__file__).resolve().parent / "frontend" / "dist"
MAX_NODE_TXS = 12
SIMULATION_NOTICE = ("SIMULATION : cellule de démonstration injectée par le moniteur. "
                     "Ce document ne décrit pas une activité réelle.")

app = FastAPI(title="SilentDAG API")

# État de la démo : une capture et un scénario à la fois (un seul présentateur).
LAB: dict = {"network": None, "background": [], "txs": [], "frames": {}, "scene": None, "attack": None}
MONITORS: dict[str, LiveMonitor] = {}


class CaptureRequest(BaseModel):
    network: str = "mainnet"
    live: bool = False      # False : instantané réel enregistré (la démo ne dépend pas du wifi)


class AttackRequest(BaseModel):
    ghosts: int = Field(22, ge=15, le=30)
    total_kas: float = Field(9_000, ge=100, le=5_000_000)
    hibernation_min: int = Field(240, ge=35, le=240)
    decoys: bool = True     # leurres légitimes : pool de minage, paie, retraits d'exchange
    seed: int = 42


def _analyze_lab(txs: list[dict], attack: dict | None) -> None:
    final = analyze(txs)
    frames = {name: analyze(txs, as_of) for name, as_of in scene.checkpoints(txs, final).items()}
    for frame in frames.values():
        validate_analysis(frame)
    LAB.update(txs=txs, frames=frames, attack=attack, scene=scene.build_scene(txs, frames))


def _lab_payload() -> dict:
    txs = LAB["txs"]
    return {
        "network": LAB["network"],
        "attack": LAB["attack"],
        "summary": {
            "tx_count": len(txs),
            "real_tx_count": sum(tx["source"] == "live" for tx in txs),
            "address_count": len(LAB["scene"]["nodes"]),
            "start_ms": txs[0]["block_time_ms"], "end_ms": txs[-1]["block_time_ms"],
        },
        **LAB["scene"],
    }


@app.get("/api/health")
def health() -> dict:
    return {"ok": True, "networks": list(ingestor.NETWORKS), "captured": LAB["network"]}


@app.post("/api/lab/capture")
def capture(request: CaptureRequest) -> dict:
    """Fige une capture réelle du trafic Kaspa : le bruit de fond légitime, sans rien d'inventé."""
    if request.network not in ingestor.NETWORKS:
        raise HTTPException(400, f"réseau inconnu : {request.network}")
    try:
        background = (ingestor._load_testnet(request.live) if request.network == "testnet-10"
                      else ingestor._load_live(request.live))
    except ValueError as exc:
        raise HTTPException(503, str(exc)) from exc
    if not background:
        raise HTTPException(503, "aucune transaction réelle disponible (ni API, ni instantané)")
    background = sorted(background, key=lambda tx: (tx["block_time_ms"], tx["tx_id"]))
    LAB.update(network=request.network, background=background)
    _analyze_lab(background, None)
    return _lab_payload()


@app.post("/api/lab/inject")
def inject(request: AttackRequest) -> dict:
    """Injecte une attaque synthétique dans la capture réelle, puis laisse le moteur la retrouver."""
    if not LAB["background"]:
        raise HTTPException(409, "capture d'abord un instantané Kaspa")
    background = LAB["background"]
    clock, start_ms, end_ms = ingestor._clock_for(background)
    txs = background + (ingestor.generate_decoys(clock, start_ms, end_ms, request.seed) if request.decoys else [])
    if LAB["network"] != "mainnet":
        txs = [_with_prefix(tx) for tx in txs]
    txs = ingestor.inject_sleeper_cell(sorted(txs, key=lambda tx: tx["block_time_ms"]), request.seed,
                                       request.ghosts, request.total_kas, request.hibernation_min * 60_000)
    if LAB["network"] != "mainnet":
        txs = [_with_prefix(tx) for tx in txs]
    _analyze_lab(txs, request.model_dump())
    return _lab_payload()


def _with_prefix(tx: dict) -> dict:
    """Les adresses synthétiques prennent le préfixe du réseau capturé (kaspatest: sur le testnet)."""
    if tx["source"] != "synthetic":
        return tx
    fix = lambda ios: [{**io, "address": io["address"].replace("kaspa:", "kaspatest:", 1)} for io in ios]
    return {**tx, "inputs": fix(tx["inputs"]), "outputs": fix(tx["outputs"])}


@app.get("/api/lab/scene")
def lab_scene() -> dict:
    if LAB["scene"] is None:
        raise HTTPException(404, "aucune capture")
    return _lab_payload()


@app.get("/api/lab/node")
def lab_node(address: str, step: str = "T3") -> dict:
    """Fiche d'une adresse à une étape : statut, cellule, contamination, transactions, rapport du copilote."""
    frame = LAB["frames"].get(step)
    if frame is None:
        raise HTTPException(404, "étape inconnue ou aucune capture")
    as_of = frame["meta"]["as_of_ms"]
    state = next((s["states"].get(address) for s in LAB["scene"]["steps"] if s["name"] == step), None)
    state = state or {"status": "LEGIT", "cluster_id": None, "taint_pct": 0.0, "role": None}
    cluster = next((c for c in frame["clusters"] if c["cluster_id"] == state["cluster_id"]), None)
    involved = [tx for tx in LAB["txs"] if tx["block_time_ms"] <= as_of
                and any(io["address"] == address for io in tx["inputs"] + tx["outputs"])]
    received = sum(o["amount_sompi"] for tx in involved for o in tx["outputs"] if o["address"] == address)
    sent = sum(i["amount_sompi"] for tx in involved for i in tx["inputs"] if i["address"] == address)
    return {
        "address": address, "step": step, **state,
        "taint": frame["taint"].get(address),
        "received_kas": round(received / SOMPI_PER_KAS, 4), "sent_kas": round(sent / SOMPI_PER_KAS, 4),
        "tx_count": len(involved),
        "transactions": [{"tx_id": tx["tx_id"], "block_time_ms": tx["block_time_ms"], "synthetic": tx["source"] == "synthetic",
                          "direction": "out" if any(i["address"] == address for i in tx["inputs"]) else "in",
                          "kas": round(sum(o["amount_sompi"] for o in tx["outputs"]) / SOMPI_PER_KAS, 4)}
                         for tx in involved[-MAX_NODE_TXS:]],
        "cluster": cluster,
        "report": explain_cluster(cluster, use_llm=False) if cluster else None,
        "sar": build_sar(cluster) if cluster else None,
    }


def _monitor(network: str) -> LiveMonitor:
    if network not in ingestor.NETWORKS:
        raise HTTPException(400, f"réseau inconnu : {network}")
    return MONITORS.setdefault(network, LiveMonitor(network))


@app.get("/api/live/poll")
def live_poll(network: str = "testnet-10", after: int | None = None) -> dict:
    """Blocs récents (ceux après le n° `after`), télémétrie, alertes et cellules surveillées.

    Sans effet de bord pour l'appelant : plusieurs écrans, ou un écran rechargé, voient la même chose.
    L'API Kaspa n'est interrogée qu'une fois toutes les 3 s, quel que soit le nombre d'appels.
    """
    return _monitor(network).poll(after=after)


@app.post("/api/live/simulate")
def live_simulate(network: str = "testnet-10") -> dict:
    """Insère une cellule de démonstration dans le flux (capturée il y a 45 min, réveil à l'écran dans 6 s)."""
    return _monitor(network).simulate_attack()


@app.get("/api/live/cell")
def live_cell(source: str, network: str = "testnet-10", as_of: int | None = None) -> dict:
    """Compte rendu d'une cellule surveillée : constat du moteur, chronologie, rapport du copilote, pré-SAR.

    `as_of` : instant affiché par l'écran (par défaut, l'horloge retardée du moniteur). Le compte rendu
    décrit la cellule à cet instant, pas en avance sur les blocs qui défilent.

    Pour une cellule de démonstration, le pré-SAR et sa version Markdown portent un avertissement
    explicite : un export ne doit jamais pouvoir passer pour le signalement d'une activité réelle.
    """
    report = _monitor(network).cell_report(source, as_of)
    if report is None:
        raise HTTPException(404, "cellule inconnue ou oubliée")
    cluster = report["cluster"]
    sar = build_sar(cluster)
    markdown = sar_to_markdown(sar)
    if report["simulated"]:
        sar = {"simulation_notice": SIMULATION_NOTICE, **sar}
        markdown = f"> **{SIMULATION_NOTICE}**\n\n{markdown}"
    return {
        **report,
        "report": explain_cluster(cluster, use_llm=False),   # gabarit déterministe : mêmes chiffres que le moteur
        "sar": sar,
        "sar_markdown": markdown,
    }


@app.get("/api/live/alerts")
def live_alerts(network: str = "testnet-10") -> list[dict]:
    return _monitor(network).alerts


if FRONTEND_DIST.exists():  # frontend compilé : servi par la même adresse que l'API
    app.mount("/assets", StaticFiles(directory=FRONTEND_DIST / "assets"), name="assets")

    @app.get("/{path:path}")
    def frontend(path: str) -> FileResponse:
        target = FRONTEND_DIST / path
        return FileResponse(target if path and target.is_file() else FRONTEND_DIST / "index.html")
