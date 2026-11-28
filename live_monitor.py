"""Surveillance continue du BlockDAG Kaspa : flux de blocs, détection à la volée, alertes, comptes rendus.

Le moteur de détection (`sleep_detector.analyze`) est utilisé tel quel. Ce module ajoute ce qu'il
faut pour tourner en continu avec une mémoire bornée :

- une **fenêtre glissante** d'une minute de trafic, analysée à chaque lecture : elle repère les
  dispersions suspectes au moment où elles se produisent ;
- une **liste de surveillance** : pour chaque dispersion repérée, on ne garde que ses transactions
  et celles qui dépensent ensuite depuis ses adresses. C'est la capture à la volée : des heures
  plus tard, quand la cellule se réveille, le lien avec sa source existe encore ici alors que le
  nœud Kaspa l'a peut-être déjà élagué ;
- un **compte rendu** par cellule (`cell_report`) : ce que le moteur a trouvé, la chronologie des
  alertes et les transactions retenues.

Deux horloges
-------------
L'API publique livre les blocs avec ~11 à 25 s de retard (indexation, pages lues une seule fois pour
respecter ses limites de débit). Le moniteur distingue donc :

- le **temps réel** : le moteur statue dès qu'une transaction arrive (`WatchedCell.status`) ;
- l'**horloge de l'écran**, en retard de `DISPLAY_DELAY_MS` : les blocs défilent à cette heure-là.
  Tout ce qui s'affiche (alertes, cellules surveillées, compte rendu) est recalculé à cet instant
  avec `analyze(txs, as_of_ms)`. Une alerte n'apparaît donc jamais avant les blocs qui la causent.

`simulate_attack` insère une cellule de démonstration dans le flux (étiquetée « simulation »),
placée par rapport à l'horloge de l'écran : son réveil s'affiche quelques secondes après le clic.
Le scénario injecté est gardé à part : le compte rendu compare ce qui a été simulé à ce que le
moteur a retrouvé, lui qui ne lit que les montants et l'heure des blocs.
"""
from __future__ import annotations

import random
import time
from collections import deque
from typing import Callable

import kaspa_alert
import kaspa_ingestor as ingestor
from contracts import BLOCK_INTERVAL_MS, SOMPI_PER_KAS

WINDOW_MS = 60_000
MAX_WATCHED = 40
MAX_ARCHIVED = 20                      # comptes rendus gardés après la fin d'une surveillance
MAX_FOLLOW_HOPS = 3
WATCH_TTL_MS = 36 * 3_600_000          # au-delà du pruning Kaspa, on arrête de surveiller
FETCH_PERIOD_MS = 3_000                # l'API est interrogée au plus toutes les 3 s, quel que soit le nombre d'écrans
DISPLAY_DELAY_MS = 28_000              # une page (~9 s) + indexation (~11 s) + lecture (3 s) + marge
RECENT_BLOCKS_MS = 90_000              # blocs gardés pour un écran qui se (re)connecte
MAX_ALERTS = 60
SIMULATED_SLEEP_MS = 45 * 60_000       # la cellule de démo est « capturée » 45 min avant son réveil
SIMULATED_WAKE_DELAY_MS = 6_000        # son réveil arrive à l'écran 6 s après le clic
STATUS_ALERTS = {
    "FANOUT_DETECTED": ("SUSPECT", "Dispersion suspecte"),
    "DORMANT": ("DORMANT", "Cellule en veille"),
    "CRITICAL_SLEEPER_CELL": ("CRITICAL", "Réveil synchronisé"),
    "CLEARED": ("CLEARED", "Cellule disculpée"),
}


def now_ms() -> int:
    return int(time.time() * 1000)


class WatchedCell:
    """Une dispersion sous surveillance : ses transactions, et celles qui en dépensent les fonds."""

    def __init__(self, cluster: dict, txs: list[dict], scenario: dict | None = None):
        self.key = cluster["source_address"]
        self.scenario = scenario    # cellule de démonstration : ce qui a été injecté (jamais lu par le moteur)
        self.simulated = scenario is not None
        self.txs = {tx["tx_id"]: tx for tx in txs}
        self.ghosts = set(cluster["ghost_addresses"])
        self.follow = {address: 0 for address in self.ghosts}   # adresse -> nombre de sauts depuis un fantôme
        self.since_ms = min(tx["block_time_ms"] for tx in txs)
        # Temps réel : dernier verdict du moteur, et l'instant où il a attribué chaque statut.
        self.cluster = cluster
        self.status: str | None = None
        self.detected_ms: dict[str, int] = {}
        # Écran : ce qui a déjà été montré, à l'horloge retardée.
        self.shown: dict | None = None      # cluster tel qu'affiché
        self.shown_status: str | None = None
        self.shown_hop = 1                  # saut le plus lointain déjà annoncé (1 = collecteurs)
        self.shown_done = False             # disculpée à l'écran : plus rien à annoncer
        self.events: list[dict] = []        # chronologie du compte rendu

    def absorb(self, tx: dict) -> str | None:
        """Garde `tx` si elle dépense des fonds de la cellule. Renvoie le statut à afficher pour elle."""
        hops = [self.follow[i["address"]] for i in tx["inputs"] if i["address"] in self.follow]
        if not hops or tx["tx_id"] in self.txs:
            return None
        self.txs[tx["tx_id"]] = tx
        hop = min(hops)
        if hop < MAX_FOLLOW_HOPS:
            for out in tx["outputs"]:
                self.follow.setdefault(out["address"], hop + 1)
        return "CRITICAL" if hop == 0 else "TAINTED"

    def transactions(self, until_ms: int | None = None) -> list[dict]:
        txs = sorted(self.txs.values(), key=lambda tx: (tx["block_time_ms"], tx["tx_id"]))
        return txs if until_ms is None else [tx for tx in txs if tx["block_time_ms"] <= until_ms]


class LiveMonitor:
    """Un moniteur par réseau. `poll` peut être appelé par plusieurs écrans : l'état n'avance qu'avec l'heure."""

    def __init__(self, network: str = "testnet-10", fetch: Callable | None = None, analyze: Callable | None = None):
        if analyze is None:
            from sleep_detector import analyze
        self.network = network
        self.fetch = fetch or ingestor.read_chain   # (réseau, curseur) -> {"blocks", "transactions", "cursor", "tip"}
        self.analyze = analyze
        self.cursor: int | None = None
        self.tip: int | None = None
        self.last_fetch_ms = 0
        self.retry_at_ms = 0                # après un HTTP 429 : pas de lecture avant cet instant
        self.window: list[dict] = []
        self.seen: set[str] = set()
        self.watched: dict[str, WatchedCell] = {}
        self.archive: dict[str, WatchedCell] = {}   # surveillances terminées, pour relire leur compte rendu
        self.scheduled: list[dict] = []     # transactions simulées à venir
        self.blocks: deque[dict] = deque()  # blocs récents, numérotés : un écran demande « ceux après le n° X »
        self.sequence = 0
        self.alerts: list[dict] = []        # plus récentes d'abord
        self.analyzed_total = 0
        self.latency_ms = 0.0
        self.error: str | None = None

    # ------------------------------------------------------------------ #
    # Lecture du flux
    # ------------------------------------------------------------------ #

    def poll(self, at_ms: int | None = None, screen_ms: int | None = None, after: int | None = None) -> dict:
        """Fait avancer le moniteur jusqu'à `at_ms`, puis renvoie l'état à montrer à l'heure `screen_ms`.

        `after` : numéro du dernier bloc déjà reçu par l'écran (None : tous les blocs récents).
        """
        at_ms = at_ms or now_ms()
        screen_ms = at_ms - DISPLAY_DELAY_MS if screen_ms is None else screen_ms
        self._ingest(at_ms)
        self.alerts = (self._advance_screen(screen_ms) + self.alerts)[:MAX_ALERTS]

        live = [tx for tx in self.window if tx["source"] == "live"]  # la simulation ne compte pas dans les débits
        span_s = max(1.0, (live[-1]["block_time_ms"] - live[0]["block_time_ms"]) / 1000) if live else 1.0
        newest = max((block["time_ms"] for block in self.blocks if not block["simulated"]), default=None)
        return {
            "network": self.network,
            "server_time_ms": at_ms,
            "screen_ms": screen_ms,
            "display_delay_ms": DISPLAY_DELAY_MS,
            "tip": self.tip,
            "error": self.error,
            "blocks": [block for block in self.blocks if after is None or block["seq"] > after],
            "alerts": self.alerts,
            "watched": [self._describe(cell) for cell in self._cells()
                        if cell.shown is not None and not cell.shown_done],
            "telemetry": {
                # Le score DAA compte TOUS les blocs du DAG (pas seulement ceux qui portent des transactions).
                "blocks_per_s": round((live[-1]["daa_score"] - live[0]["daa_score"]) / span_s, 1) if live else 0.0,
                "tx_per_min": round(len(live) * 60 / span_s),
                "latency_ms": round(self.latency_ms, 1),
                "dormant_wallets": sum(len(c.ghosts) for c in self.watched.values()
                                       if c.status in ("FANOUT_DETECTED", "DORMANT")),
                "analyzed_total": self.analyzed_total,
                "lag_s": None if newest is None else round(max(0, at_ms - newest) / 1000, 1),
            },
        }

    def _ingest(self, at_ms: int) -> None:
        """Temps réel : lit l'API si c'est le moment, intègre les nouvelles transactions, met à jour les verdicts."""
        chain = self._read(at_ms)
        due = [tx for tx in self.scheduled if tx["block_time_ms"] <= at_ms]
        self.scheduled = [tx for tx in self.scheduled if tx["block_time_ms"] > at_ms]
        new = [tx for tx in sorted(chain["transactions"] + due, key=lambda t: (t["block_time_ms"], t["tx_id"]))
               if tx["tx_id"] not in self.seen]
        if not new and not chain["blocks"]:
            self._refresh_watched(at_ms)  # le temps passe : une dispersion devient « en veille » sans transaction
            return
        self.seen.update(tx["tx_id"] for tx in new)
        self.analyzed_total += len(new)
        newest = max((tx["block_time_ms"] for tx in self.window + new), default=at_ms)
        self.window = sorted((tx for tx in self.window + new if tx["block_time_ms"] >= newest - WINDOW_MS),
                             key=lambda tx: (tx["block_time_ms"], tx["tx_id"]))
        self.seen &= {tx["tx_id"] for tx in self.window} | {tx["tx_id"] for tx in new}

        flags: dict[str, str] = {}     # tx -> statut à afficher
        owners: dict[str, str] = {}    # tx -> cellule concernée (ouvre son compte rendu)
        for tx in new:  # dépenses depuis une cellule surveillée
            for cell in self.watched.values():
                flag = cell.absorb(tx)
                if flag:
                    flags[tx["tx_id"]], owners[tx["tx_id"]] = flag, cell.key
        started = time.perf_counter()
        window_analysis = self.analyze(self.window) if self.window else {"clusters": []}
        self.latency_ms = (time.perf_counter() - started) * 1000
        self._watch_new_fanouts(window_analysis, flags, owners)
        self._refresh_watched(max(at_ms, newest))
        self._remember_blocks(chain["blocks"], new, flags, owners)

    def _read(self, at_ms: int) -> dict:
        """Nouvelle lecture de l'API, au plus toutes les `FETCH_PERIOD_MS` et jamais pendant une limitation."""
        nothing = {"blocks": [], "transactions": []}
        if at_ms < self.retry_at_ms or at_ms - self.last_fetch_ms < FETCH_PERIOD_MS:
            return nothing
        self.last_fetch_ms = at_ms
        try:
            chain = self.fetch(self.network, self.cursor)
        except ingestor.RateLimited as exc:  # on laisse l'API respirer ; le curseur n'a pas bougé, rien n'est perdu
            self.retry_at_ms = at_ms + int(exc.retry_after_s * 1000)
            self.error = str(exc)
            return nothing
        except Exception as exc:  # noqa: BLE001 - wifi coupé, API en panne : on garde l'état et on réessaie
            self.error = f"{type(exc).__name__}: {exc}"
            return nothing
        self.cursor, self.tip, self.error = chain["cursor"], chain.get("tip", self.tip), None
        return chain

    def _remember_blocks(self, chain_blocks: list[dict], txs: list[dict], flags: dict[str, str],
                         owners: dict[str, str]) -> None:
        """Ajoute les nouveaux blocs (réels, puis ceux de la simulation) à la file numérotée des blocs récents."""
        by_block: dict[str, list[dict]] = {}
        for tx in txs:
            by_block.setdefault(tx["block_hash"], []).append(tx)
        blocks = {block["hash"]: {"hash": block["hash"], "time_ms": block["time_ms"], "daa_score": block["daa_score"],
                                  "simulated": False} for block in chain_blocks}
        for block_hash, block_txs in by_block.items():  # blocs de la simulation, ou flux sans liste de blocs
            blocks.setdefault(block_hash, {"hash": block_hash, "time_ms": block_txs[0]["block_time_ms"],
                                           "daa_score": block_txs[0]["daa_score"],
                                           "simulated": block_txs[0]["source"] == "synthetic"})
        for block in sorted(blocks.values(), key=lambda b: b["time_ms"]):
            self.sequence += 1
            self.blocks.append({
                **block, "seq": self.sequence, "short": block["hash"][:2].upper(),
                "txs": [{"id": tx["tx_id"], "short": tx["tx_id"][:2].upper(), "outputs": len(tx["outputs"]),
                         "kas": round(sum(o["amount_sompi"] for o in tx["outputs"]) / SOMPI_PER_KAS, 2),
                         "flag": flags.get(tx["tx_id"]), "cell": owners.get(tx["tx_id"])}
                        for tx in by_block.get(block["hash"], [])]})
        newest = max((block["time_ms"] for block in self.blocks), default=0)
        self.blocks = deque(block for block in self.blocks if block["time_ms"] >= newest - RECENT_BLOCKS_MS)

    # ------------------------------------------------------------------ #
    # Surveillance (temps réel)
    # ------------------------------------------------------------------ #

    def _watch_new_fanouts(self, analysis: dict, flags: dict[str, str], owners: dict[str, str]) -> None:
        """Retient chaque dispersion suspecte de la fenêtre."""
        by_id = {tx["tx_id"]: tx for tx in self.window}
        for cluster in analysis["clusters"]:
            key = cluster["source_address"]
            if key in self.watched or len(self.watched) >= MAX_WATCHED:
                continue
            txs = [by_id[i] for i in cluster["fanout_tx_ids"] if i in by_id]
            if txs:
                self.watched[key] = WatchedCell(cluster, txs)
                self.archive.pop(key, None)
                for tx in txs:
                    flags[tx["tx_id"]], owners[tx["tx_id"]] = "SUSPECT", key

    def _cluster_at(self, cell: WatchedCell, as_of_ms: int) -> dict | None:
        """Verdict du moteur sur la cellule à un instant donné (None : sa dispersion n'a pas encore eu lieu)."""
        analysis = self.analyze(list(cell.txs.values()), as_of_ms)
        return next((c for c in analysis["clusters"] if c["source_address"] == cell.key), None)

    def _refresh_watched(self, at_ms: int) -> None:
        for key, cell in list(self.watched.items()):
            cluster = self._cluster_at(cell, at_ms)
            if cluster is None or at_ms - cell.since_ms > WATCH_TTL_MS:
                self._stop_watching(key)
                continue
            cell.cluster = cluster
            if cluster["status"] != cell.status:
                cell.status = cluster["status"]
                cell.detected_ms.setdefault(cell.status, at_ms)
                if cell.status == "CLEARED":
                    self._stop_watching(key)

    def _stop_watching(self, key: str) -> None:
        """Fin de surveillance : le compte rendu reste consultable (les plus anciens sont oubliés)."""
        self.archive[key] = self.watched.pop(key)
        while len(self.archive) > MAX_ARCHIVED:
            del self.archive[next(iter(self.archive))]

    def _cells(self) -> list[WatchedCell]:
        return list(self.watched.values()) + list(self.archive.values())

    # ------------------------------------------------------------------ #
    # Écran (horloge retardée)
    # ------------------------------------------------------------------ #

    def _advance_screen(self, screen_ms: int) -> list[dict]:
        """Ce que l'écran doit annoncer maintenant : une alerte par changement visible à `screen_ms`."""
        alerts = []
        for cell in self._cells():
            if cell.shown_done:
                continue
            cluster = self._cluster_at(cell, screen_ms)
            if cluster is None:  # sa dispersion n'est pas encore arrivée à l'écran
                continue
            if cell.shown is None:
                cell.events.append({
                    "at_ms": cell.since_ms, "level": "CAPTURE", "title": "Dispersion capturée",
                    "detail": f"{cluster['ghost_count']} adresses financées en {cluster['fanout_duration_ms']} ms, "
                              f"{_kas(cluster['fanout_total_kas'])}"
                              + (" · simulation : antidatée, comme si le moniteur tournait déjà" if cell.simulated else "")})
            cell.shown = cluster
            fresh = []
            if cluster["status"] != cell.shown_status:
                cell.shown_status = cluster["status"]
                fresh.append(self._status_alert(cell, cluster, screen_ms))
            farthest = max((exit_["hop"] for exit_ in cluster["exit_taint"]), default=0)
            if farthest > cell.shown_hop:  # les fonds ont quitté les collecteurs, ou fait un saut de plus
                cell.shown_hop = farthest
                fresh.append(self._taint_alert(cell, cluster, screen_ms))
            if cluster["status"] == "CLEARED":
                cell.shown_done = True
            cell.events += [{k: alert[k] for k in ("at_ms", "level", "title", "detail")} for alert in fresh]
            alerts += fresh
        return alerts[::-1]

    def _status_alert(self, cell: WatchedCell, c: dict, at_ms: int) -> dict:
        level, title = STATUS_ALERTS[c["status"]]
        detail = f"{c['ghost_count']} adresses, {_kas(c['fanout_total_kas'])}"
        if c["status"] == "CRITICAL_SLEEPER_CELL":
            detail += (f" · {c['wake_count']} réveils en {c['wake_window_ms']} ms, "
                       f"σ = {c['wake_sigma_ms']:.0f} ms · risque {c['risk_score']:.0f}/100")
        elif c["status"] == "DORMANT":
            detail += f" · aucune dépense depuis {_minutes(c['hibernation_ms'])}"
        return {"id": f"{cell.key}:{c['status']}", "at_ms": at_ms, "level": level, "title": title, "detail": detail,
                "source": cell.key, "simulated": cell.simulated, "risk_score": c["risk_score"],
                "detected_ms": cell.detected_ms.get(c["status"])}

    def _taint_alert(self, cell: WatchedCell, c: dict, at_ms: int) -> dict:
        exits = c["exit_taint"]
        lowest, highest = min(e["taint_pct"] for e in exits), max(e["taint_pct"] for e in exits)
        spread = f"{highest:.0f} %" if lowest == highest else f"de {lowest:.0f} % à {highest:.0f} %"
        return {"id": f"{cell.key}:taint:{cell.shown_hop}", "at_ms": at_ms, "level": "TAINTED",
                "title": "Fonds contaminés suivis", "source": cell.key, "simulated": cell.simulated,
                "risk_score": c["risk_score"], "detected_ms": None,
                "detail": f"saut {cell.shown_hop} : {len(exits)} portefeuilles détiennent les fonds, contaminés {spread}"}

    def _describe(self, cell: WatchedCell) -> dict:
        c = cell.shown
        return {"source": cell.key, "status": c["status"], "ghost_count": c["ghost_count"],
                "total_kas": c["fanout_total_kas"], "since_ms": cell.since_ms, "risk_score": c["risk_score"],
                "wake_sigma_ms": c["wake_sigma_ms"], "exit_taint": c["exit_taint"], "simulated": cell.simulated}

    # ------------------------------------------------------------------ #
    # Compte rendu
    # ------------------------------------------------------------------ #

    def cell(self, source: str) -> WatchedCell | None:
        return self.watched.get(source) or self.archive.get(source)

    def cell_report(self, source: str, screen_ms: int | None = None) -> dict | None:
        """Ce que le moteur a trouvé pour une cellule, tel qu'à l'instant affiché `screen_ms`.

        Constat, mesures, chronologie, transactions retenues, délai pour agir. Pour une cellule de
        démonstration, `comparison` met côte à côte le scénario injecté et ce que le moteur a retrouvé.
        """
        cell = self.cell(source)
        if cell is None:
            return None
        screen_ms = now_ms() - DISPLAY_DELAY_MS if screen_ms is None else screen_ms
        cluster = self._cluster_at(cell, screen_ms) or cell.shown or cell.cluster
        txs = cell.transactions(screen_ms)
        fanout_ids = set(cluster["fanout_tx_ids"])

        def phase(tx: dict) -> str:
            if tx["tx_id"] in fanout_ids:
                return "fanout"
            return "wake" if any(i["address"] in cell.ghosts for i in tx["inputs"]) else "hop"

        return {
            "source": cell.key,
            "network": self.network,
            "simulated": cell.simulated,
            "watching": source in self.watched,
            "screen_ms": screen_ms,
            "status": cluster["status"],
            "headline": headline(cluster),
            "cluster": cluster,
            "captured_ms": cell.since_ms,
            "events": sorted((e for e in cell.events if e["at_ms"] <= screen_ms), key=lambda e: e["at_ms"]),
            # Temps réel : quand le moteur a rendu chaque verdict, souvent avant que l'écran n'y arrive.
            "detected_ms": dict(cell.detected_ms),
            "transactions": [
                {"tx_id": tx["tx_id"], "block_time_ms": tx["block_time_ms"], "phase": phase(tx),
                 "inputs": len(tx["inputs"]), "outputs": len(tx["outputs"]),
                 "kas": round(sum(o["amount_sompi"] for o in tx["outputs"]) / SOMPI_PER_KAS, 2)}
                for tx in txs],
            "race": kaspa_alert.race_timeline(cluster, txs),
            "scenario": cell.scenario,
            "comparison": compare_with_scenario(cell.scenario, cluster, {tx["tx_id"] for tx in txs})
                          if cell.scenario else None,
        }

    # ------------------------------------------------------------------ #
    # Démonstration
    # ------------------------------------------------------------------ #

    def simulate_attack(self, at_ms: int | None = None, screen_ms: int | None = None, ghost_count: int = 20) -> dict:
        """Insère une cellule de démonstration : capturée il y a 45 min, elle se réveille à l'écran dans 6 s.

        Le réveil est daté par rapport à l'horloge de l'écran. Pour le moteur, ce sont des blocs vieux de
        quelques secondes, comme ceux que livre l'API : il statue tout de suite, l'écran suit.
        """
        at_ms = at_ms or now_ms()
        screen_ms = at_ms - DISPLAY_DELAY_MS if screen_ms is None else screen_ms
        wake_ms = screen_ms + SIMULATED_WAKE_DELAY_MS
        wake_ms -= wake_ms % BLOCK_INTERVAL_MS
        anchor_ms = wake_ms + ingestor.AFTER_WAKE_MS
        live = [tx for tx in self.window if tx["source"] == "live"]
        anchor_daa = (live[-1]["daa_score"] + (anchor_ms - live[-1]["block_time_ms"]) // BLOCK_INTERVAL_MS
                      if live else ingestor.OFFLINE_DAA_SCORE)  # score DAA cohérent avec le flux réel
        anchor = {"tx_id": "anchor", "block_hash": "anchor", "block_time_ms": anchor_ms, "daa_score": anchor_daa,
                  "inputs": [], "outputs": [], "source": "synthetic", "label": "background"}
        seed = random.randrange(1_000_000)
        cell_txs = [tx for tx in ingestor.inject_sleeper_cell([anchor], seed, ghost_count, None, SIMULATED_SLEEP_MS)
                    if tx["tx_id"] != "anchor"]
        if self.network != "mainnet":  # mêmes préfixes d'adresse que le réseau surveillé
            for tx in cell_txs:
                for io in tx["inputs"] + tx["outputs"]:
                    io["address"] = io["address"].replace("kaspa:", "kaspatest:", 1)
        fanout = [tx for tx in cell_txs if tx["label"] == "fanout"]
        wake = [tx for tx in cell_txs if tx["label"] == "wake"]
        hops = [tx for tx in cell_txs if tx["label"] == "hop"]
        source = fanout[0]["inputs"][0]["address"]
        funded = {o["address"]: o["amount_sompi"] for tx in fanout for o in tx["outputs"] if o["address"] != source}
        scenario = {  # vérité du scénario : sert au compte rendu, jamais au moteur
            "source": source,
            "ghosts": sorted(funded),
            "total_kas": round(sum(funded.values()) / SOMPI_PER_KAS, 2),
            "collectors": sorted({o["address"] for tx in wake for o in tx["outputs"]}),
            "wake_tx_ids": [tx["tx_id"] for tx in wake],
            "hop_tx_ids": [tx["tx_id"] for tx in hops],
            "captured_at_ms": fanout[0]["block_time_ms"],
            "sleep_ms": SIMULATED_SLEEP_MS,
            "wake_at_ms": wake_ms,
            "last_hop_at_ms": max(tx["block_time_ms"] for tx in hops),
        }
        cluster = self.analyze(fanout, screen_ms)["clusters"][0]
        cell = WatchedCell(cluster, fanout, scenario)
        self.watched[cell.key] = cell
        self.archive.pop(cell.key, None)
        self.scheduled += wake + hops
        # Annonce immédiate : « cellule en veille » s'affiche sans attendre la prochaine lecture.
        self.alerts = (self._advance_screen(screen_ms) + self.alerts)[:MAX_ALERTS]
        return {"source": cell.key, "ghost_count": len(cell.ghosts), "wake_at_ms": wake_ms,
                "captured_at_ms": cell.since_ms, "screen_ms": screen_ms}


def _kas(amount: float) -> str:
    return f"{amount:,.0f} KAS".replace(",", " ")


def _minutes(ms: int) -> str:
    minutes = ms / 60_000
    return f"{minutes / 60:.1f} h" if minutes >= 90 else f"{minutes:.0f} min"


def headline(cluster: dict) -> str:
    """Le constat du moteur en une phrase, selon le statut qu'il a lui-même attribué."""
    count, total = cluster["ghost_count"], _kas(cluster["fanout_total_kas"])
    status = cluster["status"]
    if status == "CRITICAL_SLEEPER_CELL":
        return (f"{cluster['wake_count']} des {count} portefeuilles financés par la même source se sont réveillés "
                f"ensemble en {cluster['wake_window_ms']} ms (σ = {cluster['wake_sigma_ms']:.0f} ms), après "
                f"{_minutes(cluster['hibernation_ms'])} sans aucune dépense. Leurs fonds ({total}) ont été regroupés "
                f"sur {len(cluster['collectors'])} adresses.")
    if status == "DORMANT":
        return (f"{count} portefeuilles ont reçu {total} de la même source en {cluster['fanout_duration_ms']} ms, avec "
                f"des montants irréguliers, puis n'ont rien dépensé depuis {_minutes(cluster['hibernation_ms'])}. "
                "Ils sont sous surveillance : la cellule ne sera confirmée que s'ils se réveillent ensemble.")
    if status == "CLEARED":
        return (f"Les {count} portefeuilles dépensent chacun à leur rythme ({cluster['wake_count']} l'ont déjà fait) : "
                "comportement de clients indépendants, pas de bots coordonnés. Dossier classé sans alerte.")
    return (f"Une source vient de disperser {total} vers {count} portefeuilles en {cluster['fanout_duration_ms']} ms, "
            "avec des montants irréguliers. C'est peut-être le début d'une cellule dormante, peut-être un simple "
            "retrait groupé : trop tôt pour conclure.")


def compare_with_scenario(scenario: dict, cluster: dict, visible_tx_ids: set[str]) -> list[dict]:
    """Scénario simulé contre détection : une ligne par élément, avec son état (ok, pending, diff).

    Le moteur n'a jamais accès au scénario ; la comparaison est faite ici, après coup.
    `visible_tx_ids` : transactions de la cellule déjà arrivées à l'écran.
    """
    found_ghosts, true_ghosts = set(cluster["ghost_addresses"]), set(scenario["ghosts"])
    found_collectors, true_collectors = set(cluster["collectors"]), set(scenario["collectors"])
    emitted = sum(tx_id in visible_tx_ids for tx_id in scenario["wake_tx_ids"])
    woken = emitted == len(scenario["wake_tx_ids"])
    critical = cluster["status"] == "CRITICAL_SLEEPER_CELL"

    def row(label: str, simulated: str, found: str, ok: bool, pending: bool = False) -> dict:
        return {"label": label, "simulated": simulated, "found": found,
                "state": "pending" if pending else "ok" if ok else "diff"}

    wrongly_flagged = len(found_ghosts - true_ghosts) + len(found_collectors - true_collectors)
    return [
        row("Adresse source", "1 adresse", "identifiée" if cluster["source_address"] == scenario["source"] else "autre adresse",
            cluster["source_address"] == scenario["source"]),
        row("Portefeuilles fantômes", str(len(true_ghosts)), f"{len(found_ghosts & true_ghosts)} retrouvés",
            found_ghosts == true_ghosts),
        row("Montant dispersé", _kas(scenario["total_kas"]), _kas(cluster["fanout_total_kas"]),
            abs(cluster["fanout_total_kas"] - scenario["total_kas"]) < 0.01),
        row("Durée du sommeil", _minutes(scenario["sleep_ms"]),
            _minutes(cluster["hibernation_ms"]) if woken else f"{_minutes(cluster['hibernation_ms'])}, en cours",
            abs(cluster["hibernation_ms"] - scenario["sleep_ms"]) < 60_000, pending=not woken),
        row("Réveils synchronisés", str(len(scenario["wake_tx_ids"])),
            f"{cluster['wake_count']} détectés" if emitted else "pas encore émis",
            cluster["wake_count"] == len(scenario["wake_tx_ids"]), pending=not woken),
        row("Adresses collectrices", str(len(true_collectors)),
            f"{len(found_collectors & true_collectors)} retrouvées" if critical else "connues au réveil",
            found_collectors == true_collectors, pending=not critical),
        row("Adresses signalées à tort", "0", str(wrongly_flagged), wrongly_flagged == 0),
    ]
