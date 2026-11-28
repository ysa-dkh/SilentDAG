"""Tests du backend du frontend React : scène graphique, moniteur temps réel, routes de l'API."""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import kaspa_ingestor as ki  # noqa: E402
import scene  # noqa: E402
import server  # noqa: E402
from live_monitor import DISPLAY_DELAY_MS, SIMULATED_WAKE_DELAY_MS, LiveMonitor  # noqa: E402
from sleep_detector import analyze  # noqa: E402


def _demo_scene():
    txs = ki.build_demo_dataset(use_live=False)
    final = analyze(txs)
    frames = {name: analyze(txs, as_of) for name, as_of in scene.checkpoints(txs, final).items()}
    return txs, final, frames, scene.build_scene(txs, frames)


def test_scene_flows_left_to_right_and_fans_out_the_cell():
    _, final, _, built = _demo_scene()
    position = {node["id"]: node for node in built["nodes"]}
    rightward = sum(position[e["source"]]["col"] < position[e["target"]]["col"] for e in built["edges"])
    assert rightward >= 0.95 * len(built["edges"])  # l'argent s'écoule vers la droite
    cell = max(final["clusters"], key=lambda c: c["risk_score"])
    ghosts = [position[g] for g in cell["ghost_addresses"]]
    assert len({g["col"] for g in ghosts}) == 1 and len({g["row"] for g in ghosts}) == len(ghosts)  # un éventail
    assert position[cell["source_address"]]["col"] < ghosts[0]["col"] < position[cell["collectors"][0]]["col"]
    assert len({(n["col"], n["row"]) for n in built["nodes"]}) == len(built["nodes"])  # aucun carré superposé


def test_scene_steps_follow_the_attack():
    _, final, _, built = _demo_scene()
    cell = max(final["clusters"], key=lambda c: c["risk_score"])
    statuses = [{state["status"] for a, state in step["states"].items() if a in cell["ghost_addresses"]}
                for step in built["steps"]]
    assert statuses == [{"SUSPECT"}, {"DORMANT"}, {"CRITICAL_SLEEPER_CELL"}, {"CRITICAL_SLEEPER_CELL"}]
    assert [step["as_of_ms"] for step in built["steps"]] == sorted(step["as_of_ms"] for step in built["steps"])
    last = built["steps"][-1]["states"]
    assert all(last[c]["status"] == "CRITICAL_SLEEPER_CELL" and last[c]["role"] == "collector" for c in cell["collectors"])
    assert any(state["role"] == "relay" for state in last.values())
    assert any(state["status"] == "TAINTED" and 0 < state["taint_pct"] < 100 for state in last.values())  # fonds mélangés


def test_lab_api_captures_real_traffic_then_finds_the_injected_attack():
    captured = server.capture(server.CaptureRequest(network="mainnet", live=False))
    assert captured["attack"] is None and captured["summary"]["real_tx_count"] == captured["summary"]["tx_count"]
    assert all(not step["states"] for step in captured["steps"])  # trafic réel seul : aucune alerte

    result = server.inject(server.AttackRequest(ghosts=18, total_kas=6_000, hibernation_min=60))
    final = result["steps"][-1]
    cell = max(final["clusters"], key=lambda c: c["risk_score"])
    assert cell["status"] == "CRITICAL_SLEEPER_CELL" and cell["ghost_count"] == 18
    assert abs(cell["fanout_total_kas"] - 6_000) < 1 and 55 * 60_000 < cell["hibernation_ms"] < 65 * 60_000

    detail = server.lab_node(cell["ghost_addresses"][0], "T3")
    assert detail["status"] == "CRITICAL_SLEEPER_CELL" and detail["role"] == "ghost"
    assert detail["cluster"]["cluster_id"] == cell["cluster_id"] and "Verdict" in detail["report"]
    assert detail["tx_count"] == 2 and detail["received_kas"] == detail["sent_kas"]
    assert server.lab_node(cell["ghost_addresses"][0], "T1")["status"] == "DORMANT"


def _quiet_chain(network, cursor):
    """Flux réel muet : rien de neuf sur la chaîne."""
    return {"blocks": [], "transactions": [], "cursor": (cursor or 1_000) + 100, "tip": (cursor or 1_000) + 250}


START = 1_800_000_000_000


def test_simulated_attack_is_announced_when_it_reaches_the_screen():
    """Le moteur statue dès que les blocs arrivent ; l'écran, en retard, l'annonce quand ils y défilent."""
    monitor = LiveMonitor("testnet-10", fetch=_quiet_chain)
    launched = monitor.simulate_attack(START)
    assert launched["wake_at_ms"] - launched["screen_ms"] == SIMULATED_WAKE_DELAY_MS  # réveil 6 s après le clic
    assert [a["level"] for a in monitor.alerts] == ["DORMANT"]  # annoncée tout de suite, sans attendre une lecture

    early = monitor.poll(START + 1_000)
    assert monitor.cell(launched["source"]).status == "CRITICAL_SLEEPER_CELL"  # temps réel : déjà détectée
    assert [c["status"] for c in early["watched"]] == ["DORMANT"]              # écran : pas encore
    assert [a["level"] for a in early["alerts"]] == ["DORMANT"]
    flags = {tx["flag"] for block in early["blocks"] for tx in block["txs"]}
    assert flags == {"CRITICAL"} and all(block["simulated"] for block in early["blocks"])  # blocs livrés d'avance
    assert all(tx["cell"] == launched["source"] for block in early["blocks"] for tx in block["txs"])

    woke = monitor.poll(START + 9_000, after=max(block["seq"] for block in early["blocks"]))
    assert woke["blocks"] == []  # rien de neuf à livrer : seul l'écran a avancé
    assert [c["status"] for c in woke["watched"]] == ["CRITICAL_SLEEPER_CELL"]
    assert [a["level"] for a in woke["alerts"]] == ["CRITICAL", "DORMANT"] and woke["alerts"][0]["simulated"]
    assert woke["alerts"][0]["detected_ms"] == START + 1_000  # le moteur l'avait vue 8 s avant l'écran

    later = monitor.poll(START + 80_000)  # les collecteurs évacuent : contamination suivie
    assert [a["level"] for a in later["alerts"]] == ["TAINTED", "CRITICAL", "DORMANT"]
    assert len(later["blocks"]) > len(early["blocks"])  # sans `after`, un écran rechargé reçoit tous les blocs récents


def test_cell_report_says_what_was_simulated_and_what_was_found():
    monitor = LiveMonitor("testnet-10", fetch=_quiet_chain)
    server.MONITORS["testnet-10"] = monitor
    source = monitor.simulate_attack(START)["source"]

    asleep = server.live_cell(source, as_of=monitor.poll(START + 1_000)["screen_ms"])
    assert asleep["simulated"] and asleep["status"] == "DORMANT" and "sous surveillance" in asleep["headline"]
    assert [row["state"] for row in asleep["comparison"]] == ["ok", "ok", "ok", "pending", "pending", "pending", "ok"]
    assert [e["level"] for e in asleep["events"]] == ["CAPTURE", "DORMANT"] and asleep["race"] is None
    assert {tx["phase"] for tx in asleep["transactions"]} == {"fanout"}  # le réveil n'est pas encore à l'écran

    awake = server.live_cell(source, as_of=monitor.poll(START + 9_000)["screen_ms"])
    assert awake["status"] == "CRITICAL_SLEEPER_CELL" and "se sont réveillés ensemble" in awake["headline"]
    assert all(row["state"] == "ok" for row in awake["comparison"])  # tout le scénario est retrouvé, rien de plus
    found = {row["label"]: row["found"] for row in awake["comparison"]}
    assert found["Portefeuilles fantômes"] == "20 retrouvés" and found["Adresses signalées à tort"] == "0"
    assert [e["level"] for e in awake["events"]] == ["CAPTURE", "DORMANT", "CRITICAL"]
    assert {tx["phase"] for tx in awake["transactions"]} == {"fanout", "wake"} and awake["race"]["exit_ms"] is None
    assert "Verdict" in awake["report"] and awake["cluster"]["wake_count"] == 20

    done = server.live_cell(source, as_of=monitor.poll(START + 400_000)["screen_ms"])
    assert done["race"]["margin_ms"] > 30_000 and len(done["cluster"]["exit_taint"]) >= 3
    assert {tx["phase"] for tx in done["transactions"]} == {"fanout", "wake", "hop"}
    # Un export ne doit jamais passer pour le signalement d'une activité réelle.
    assert "SIMULATION" in done["sar"]["simulation_notice"] and done["sar_markdown"].startswith("> **SIMULATION")
    assert done["sar"]["network"] == "kaspa-testnet-10"

    frozen = server.live_cell(source, as_of=START - DISPLAY_DELAY_MS + 2_000)  # écran en pause 2 s après le lancement
    assert frozen["status"] == "DORMANT" and [e["level"] for e in frozen["events"]] == ["CAPTURE", "DORMANT"]
    try:
        server.live_cell("kaspatest:inconnue")
    except server.HTTPException as missing:
        assert missing.status_code == 404
    else:
        raise AssertionError("une cellule inconnue doit répondre 404")


def test_live_monitor_watches_a_fanout_seen_in_the_stream():
    """Une dispersion vue dans le flux réel est retenue, puis suivie avec une mémoire bornée."""
    txs = ki.build_demo_dataset(use_live=False)
    fanout = [tx for tx in txs if tx["label"] == "fanout"]
    wake = [tx for tx in txs if tx["label"] == "wake"]
    feed = iter([fanout, wake])
    monitor = LiveMonitor("mainnet", fetch=lambda network, cursor: {"blocks": [], "transactions": next(feed, []), "cursor": 5, "tip": 9})
    fanout_ms, wake_ms = fanout[-1]["block_time_ms"], wake[-1]["block_time_ms"]

    seen = monitor.poll(fanout_ms + 1_000)
    assert len(monitor.watched) == 1 and seen["alerts"] == []  # retenue par le moteur, pas encore à l'écran
    assert {tx["flag"] for block in seen["blocks"] for tx in block["txs"]} == {"SUSPECT"}
    shown = monitor.poll(fanout_ms + DISPLAY_DELAY_MS + 5_000)
    assert [a["level"] for a in shown["alerts"]] == ["SUSPECT"] and not shown["alerts"][0]["simulated"]

    woke = monitor.poll(wake_ms + 4_000)  # 4 h plus tard : le fan-out n'est plus dans la fenêtre d'une minute
    assert len(monitor.window) == len(wake)  # la fenêtre a oublié la dispersion ; la surveillance garde le lien
    assert monitor.cell(seen["blocks"][0]["txs"][0]["cell"]).status == "CRITICAL_SLEEPER_CELL"
    assert [a["level"] for a in woke["alerts"]] == ["DORMANT", "SUSPECT"]  # l'écran en est encore à la veille
    assert [a["level"] for a in monitor.poll(wake_ms + DISPLAY_DELAY_MS + 4_000)["alerts"]][0] == "CRITICAL"
    report = monitor.cell_report(woke["watched"][0]["source"], wake_ms + 4_000)
    assert report["comparison"] is None and report["scenario"] is None and not report["simulated"]  # trafic non simulé


def test_live_monitor_reads_the_api_sparingly_and_survives_its_failures():
    calls = []

    def flaky(network, cursor):
        calls.append(cursor)
        if len(calls) == 2:
            raise ki.RateLimited(30)
        if len(calls) == 3:
            raise ConnectionError("wifi coupé")
        return _quiet_chain(network, cursor)

    monitor = LiveMonitor("testnet-10", fetch=flaky)
    for second in range(0, 12):  # un écran qui interroge toutes les secondes
        monitor.poll(START + second * 1_000)
    assert len(calls) == 2  # lecture toutes les 3 s au plus ; puis l'API demande 30 s de répit
    limited = monitor.poll(START + 12_000)
    assert "limitée" in limited["error"] and limited["blocks"] == [] and limited["telemetry"]["tx_per_min"] == 0
    assert "wifi coupé" in monitor.poll(START + 34_000)["error"] and len(calls) == 3
    recovered = monitor.poll(START + 38_000)
    assert recovered["error"] is None and calls == [None, 1100, 1100, 1100]  # le curseur n'a pas bougé : rien n'est perdu
    assert recovered["display_delay_ms"] == DISPLAY_DELAY_MS
