"""Module 1 — Connecteur Kaspa & générateur de scénario hybride.

Rôle : produire la liste de transactions (format `contracts.Transaction`) que le
reste de SilentDAG analyse. Elle mélange :

1. du **trafic réel** lu sur l'API REST publique `https://api.kaspa.org` ;
2. des **leurres légitimes** synthétiques (pool de minage, paie, retraits d'exchange)
   qui servent à prouver que le détecteur ne produit pas de faux positifs ;
3. une **cellule dormante** injectée de façon déterministe (fan-out -> hibernation ->
   réveil synchronisé -> 3 sauts avec mélange de fonds).

Pourquoi capturer à la volée : un nœud Kaspa élague (pruning) son historique brut
au bout d'environ 36 h. Une cellule qui dort plus longtemps que cette fenêtre
n'est détectable que si le fan-out a été capturé au moment où il s'est produit.

Utilisation :
    python kaspa_ingestor.py              # API réelle (repli automatique si hors-ligne)
    python kaspa_ingestor.py --offline    # 100 % synthétique, reproductible
    python kaspa_ingestor.py --snapshot   # enregistre le trafic réel dans data/live_snapshot.json
"""
from __future__ import annotations

import argparse
import gzip
import hashlib
import json
import os
import random
import statistics
import threading
import time
from collections import Counter, deque
from concurrent.futures import ThreadPoolExecutor
from functools import partial
from pathlib import Path

import requests
from requests.adapters import HTTPAdapter

from contracts import BLOCK_INTERVAL_MS, SOMPI_PER_KAS, Transaction, outpoint, validate_transactions

API_BASE = "https://api.kaspa.org"
TESTNET_API_BASE = "https://api-tn10.kaspa.org"   # testnet-10 : cellule dormante réelle (scripts/testnet_cell.py)
API_BASES = {"mainnet": API_BASE, "testnet-10": TESTNET_API_BASE}
DATASET_ENV = "SILENTDAG_DATASET"                # chemin d'un jeu de données capturé à rejouer tel quel
CONNECT_TIMEOUT_S = 5
HTTP_TIMEOUT_S = 20
MAX_HTTP_ATTEMPTS = 5
PARALLEL_DOWNLOADS = 4
CHAIN_SLICE_BLOCKS = 100             # taille maximale d'une page de /virtual-chain

# Limites de l'API publique (communautaire, sans clé) : 50 requêtes par 100 s sur les endpoints
# lourds, « souple » ailleurs, HTTP 429 en cas d'excès. On reste en dessous : ce budget est partagé
# par tout ce qui tourne derrière la même adresse IP (app Streamlit, serveur, coéquipiers).
RATE_WINDOW_S = 100
HEAVY_REQUESTS_PER_WINDOW = 40       # /virtual-chain
LIGHT_REQUESTS_PER_WINDOW = 120      # /info, /transactions

# Lecture continue (temps réel) : une page n'est lue qu'une fois terminée ET indexée par l'API
# (retard d'indexation mesuré : ~8 s), puis plus jamais. ~1 requête lourde toutes les 9 s.
LIVE_SAFETY_BLOCKS = 120             # ~11 s derrière la pointe
LIVE_BACKFILL_BLOCKS = 300           # au démarrage : la dernière demi-minute
LIVE_MAX_CATCH_UP_BLOCKS = 1200      # après une coupure, on ne rattrape pas plus de ~2 min
BLOCKS_PER_SECOND = 1000 // BLOCK_INTERVAL_MS
SNAPSHOT_PATH = Path(__file__).resolve().parent / "data" / "live_snapshot.json"
TESTNET_SNAPSHOT_PATH = SNAPSHOT_PATH.with_name("testnet_snapshot.json.gz")
TESTNET_MAX_BLOCKS = 700    # le testnet porte ~40 fois plus de trafic que le mainnet : ~10 000 tx suffisent
NETWORKS = ("mainnet", "testnet-10")

# Chronologie du scénario (ms)
HIBERNATION_MS = 4 * 3_600_000      # le réveil a lieu 4 h après le fan-out
WAKE_WINDOW_MS = 3_000              # tous les fantômes se réveillent en moins de 3 s
WAKE_SIGMA_MAX_MS = 800             # écart-type maximal des instants de réveil
AFTER_WAKE_MS = 15 * 60_000         # durée observée après le réveil (les 3 sauts)
SCENARIO_SPAN_MS = HIBERNATION_MS + AFTER_WAKE_MS
LEAD_IN_MS = 30 * 60_000            # bruit de fond observé avant le fan-out

FEE_SOMPI = 20_000                  # frais forfaitaires des transactions synthétiques
OFFLINE_END_MS = 1_795_800_000_000  # fin de fenêtre fixe en mode hors-ligne => reproductible
OFFLINE_DAA_SCORE = 604_000_000


# --------------------------------------------------------------------------- #
# 1. Flux réel : API REST Kaspa
# --------------------------------------------------------------------------- #

class RateLimited(requests.RequestException):
    """L'API, ou notre propre budget, demande d'attendre `retry_after_s` avant le prochain appel."""

    def __init__(self, retry_after_s: float):
        super().__init__(f"API Kaspa limitée en débit : nouvel essai dans {retry_after_s:.0f} s")
        self.retry_after_s = retry_after_s


class _Budget:
    """Au plus `limit` requêtes par fenêtre glissante de `window_s` secondes (sûr entre threads)."""

    def __init__(self, limit: int, window_s: float = RATE_WINDOW_S):
        self.limit, self.window_s = limit, window_s
        self._calls: deque[float] = deque()
        self._lock = threading.Lock()

    def wait_s(self, now: float | None = None) -> float:
        """0 si une requête peut partir maintenant (elle est alors comptée), sinon l'attente en secondes."""
        now = time.monotonic() if now is None else now
        with self._lock:
            while self._calls and now - self._calls[0] >= self.window_s:
                self._calls.popleft()
            if len(self._calls) < self.limit:
                self._calls.append(now)
                return 0.0
            return self.window_s - (now - self._calls[0]) if self._calls else self.window_s


_BUDGETS = {"heavy": _Budget(HEAVY_REQUESTS_PER_WINDOW), "light": _Budget(LIGHT_REQUESTS_PER_WINDOW)}


class _IPv4Adapter(HTTPAdapter):
    """Connexions en IPv4 uniquement.

    Sur un réseau qui annonce l'IPv6 sans la router, chaque appel attend l'expiration de toutes les
    adresses IPv6 du serveur avant d'essayer l'IPv4 : 25 s mesurées par requête, contre 0,3 s.
    """

    def init_poolmanager(self, *args, **kwargs):
        kwargs["source_address"] = ("0.0.0.0", 0)  # une adresse source IPv4 écarte les adresses IPv6
        super().init_poolmanager(*args, **kwargs)


def _session(adapter: HTTPAdapter) -> requests.Session:
    session = requests.Session()  # connexions gardées ouvertes : pas de poignée de main TLS à chaque lecture
    session.mount("https://", adapter)
    return session


# IPv4 d'abord ; le second essai laisse le système choisir (réseau en IPv6 seul).
_SESSIONS = (_session(_IPv4Adapter(pool_maxsize=2 * PARALLEL_DOWNLOADS)),
             _session(HTTPAdapter(pool_maxsize=2 * PARALLEL_DOWNLOADS)))


def _send(url: str, params: dict) -> requests.Response:
    for attempt, session in enumerate(_SESSIONS, 1):
        try:
            return session.get(url, params=params, timeout=(CONNECT_TIMEOUT_S, HTTP_TIMEOUT_S))
        except requests.ConnectionError:
            if attempt == len(_SESSIONS):
                raise


def _request(path: str, *, base: str | None = None, patient: bool = True, **params) -> requests.Response:
    """GET sur l'API Kaspa, sans dépasser ses limites de débit.

    `patient=True` (captures ponctuelles) : attend son tour, et réessaie après un HTTP 429.
    `patient=False` (temps réel) : lève `RateLimited` tout de suite ; l'appelant garde son curseur
    et reprendra au tour suivant, plutôt que de bloquer l'écran.
    """
    budget = _BUDGETS["heavy" if path.startswith("/virtual-chain") else "light"]
    for attempt in range(MAX_HTTP_ATTEMPTS):
        while wait := budget.wait_s():
            if not patient:
                raise RateLimited(wait)
            time.sleep(wait)
        response = _send((base or API_BASE) + path, params)
        if response.status_code != 429:
            break
        retry_after = float(response.headers.get("Retry-After", 2 * (attempt + 1)))
        if not patient:
            raise RateLimited(retry_after)
        time.sleep(retry_after)
    response.raise_for_status()
    return response


def _get(path: str, *, base: str | None = None, patient: bool = True, **params) -> dict | list:
    return _request(path, base=base, patient=patient, **params).json()


def _chain_tip(base: str | None = None, patient: bool = True) -> int:
    """Blue score de la pointe de la chaîne virtuelle, à l'instant présent.

    Le CDN de l'API sert cette réponse depuis son cache pendant 8 s au plus, et dit depuis combien de
    temps dans l'en-tête `Age`. On avance la valeur d'autant, à 10 blocs/s (un peu moins que le rythme
    réel du blue score) : l'estimation reste prudente, sans traîner 8 s de retard inutile.
    """
    response = _request("/info/virtual-chain-blue-score", base=base, patient=patient)
    age_s = min(max(float(response.headers.get("Age", 0)), 0.0), 10.0)
    return int(response.json()["blueScore"]) + int(age_s * BLOCKS_PER_SECOND)


def _to_contract(api_tx: dict, chain_block: dict) -> Transaction | None:
    """Convertit une transaction de l'API au format du contrat. None si elle est inexploitable.

    `chain_block` est le bloc de la chaîne virtuelle qui a ACCEPTÉ la transaction : c'est
    son horodatage qui fait foi, car c'est l'ordre décidé par le consensus GHOSTDAG.
    """
    inputs = api_tx.get("inputs") or []
    outputs = api_tx.get("outputs") or []
    if not inputs or not outputs or not api_tx.get("is_accepted"):
        return None  # coinbase (pas d'expéditeur) ou transaction rejetée par le consensus
    if any(not i.get("previous_outpoint_address") or i.get("previous_outpoint_amount") is None for i in inputs):
        return None  # entrée non résolue : impossible de tracer l'arête
    if any(not o.get("script_public_key_address") for o in outputs):
        return None
    return {
        "tx_id": api_tx["transaction_id"],
        "block_hash": chain_block["hash"],
        "block_time_ms": int(chain_block["timestamp"]),
        "daa_score": int(chain_block["daa_score"]),
        "inputs": [_input(i) for i in inputs],
        "outputs": [{"address": o["script_public_key_address"], "amount_sompi": int(o["amount"])} for o in outputs],
        "source": "live",
        "label": "background",
    }


def _input(api_input: dict) -> dict:
    """Entrée au format du contrat, avec la sortie exacte dépensée quand l'API la fournit."""
    spent = {"address": api_input["previous_outpoint_address"], "amount_sompi": int(api_input["previous_outpoint_amount"])}
    if api_input.get("previous_outpoint_hash") and api_input.get("previous_outpoint_index") is not None:
        spent["outpoint"] = outpoint(api_input["previous_outpoint_hash"], int(api_input["previous_outpoint_index"]))
    return spent


def _fetch_chain_page(blue_score_start: int, base: str | None = None, patient: bool = True) -> list[dict]:
    """Blocs de chaîne bruts d'une page : blue scores [départ, départ + 100), soit ~9 s de réseau.

    L'API exige un départ multiple de la taille de page.
    """
    return _get("/virtual-chain", base=base, patient=patient, blueScoreGte=blue_score_start,
                limit=CHAIN_SLICE_BLOCKS, resolveInputs="true", includeCoinbase="false")


def _fetch_chain_slice(blue_score_start: int, base: str | None = None) -> list[Transaction]:
    """Transactions acceptées dans une tranche de la chaîne virtuelle (~10 s de réseau).

    Dans un BlockDAG, plusieurs blocs sont minés en parallèle. GHOSTDAG en tire une
    « chaîne virtuelle » qui fixe l'ordre officiel des transactions. L'endpoint
    `/virtual-chain` la parcourt par blue score (la hauteur GHOSTDAG, ~10 par seconde) et
    `resolveInputs` joint à chaque entrée UTXO l'adresse et le montant qu'elle dépense :
    c'est ce qui nous donne les arêtes expéditeur -> destinataire du graphe.
    """
    return _page_transactions(_fetch_chain_page(blue_score_start, base))


def _page_transactions(chain_blocks: list[dict]) -> list[Transaction]:
    converted = (_to_contract(tx, block) for block in chain_blocks for tx in block.get("transactions") or [])
    return [tx for tx in converted if tx]


def fetch_live_transactions(max_blocks: int = 4000, span_ms: int = SCENARIO_SPAN_MS + LEAD_IN_MS,
                            base: str | None = None) -> list[Transaction]:
    """Lit du trafic réel Kaspa réparti sur les `span_ms` dernières millisecondes.

    Le réseau produit ~36 000 blocs par heure : tout télécharger serait trop lent pour
    une démo. On prélève donc des tranches de 100 blocs de chaîne, régulièrement espacées
    dans le passé, pour un total de `max_blocks` blocs, téléchargées en parallèle.

    Lève `requests.RequestException` si l'API est injoignable (voir `build_demo_dataset`
    pour le repli automatique). `base` choisit le réseau (mainnet par défaut).
    """
    tip = _chain_tip(base)
    tip -= tip % CHAIN_SLICE_BLOCKS  # l'API exige un blue score de départ multiple de la taille de tranche
    slices = max(2, max_blocks // CHAIN_SLICE_BLOCKS)
    span_blocks = span_ms // BLOCK_INTERVAL_MS
    newest = 60 * BLOCKS_PER_SECOND  # on s'arrête ~1 min avant la pointe, le temps que l'indexeur suive
    starts = [tip - span_blocks + k * (span_blocks - newest) // (slices - 1) for k in range(slices)]
    starts = sorted({start - start % CHAIN_SLICE_BLOCKS for start in starts})

    with ThreadPoolExecutor(max_workers=PARALLEL_DOWNLOADS) as pool:
        pages = list(pool.map(partial(_fetch_chain_slice, base=base), starts))
    unique = {tx["tx_id"]: tx for page in pages for tx in page}
    return sorted(unique.values(), key=lambda tx: (tx["block_time_ms"], tx["tx_id"]))


# --------------------------------------------------------------------------- #
# 2. Briques de génération synthétique (déterministes)
# --------------------------------------------------------------------------- #

def _sompi(kas: float) -> int:
    return round(kas * SOMPI_PER_KAS)


def _address(name: str) -> str:
    """Adresse synthétique reproductible. Même forme qu'une adresse Kaspa, checksum non valide."""
    return "kaspa:q" + hashlib.sha256(f"silentdag-{name}".encode()).hexdigest()[:60]


class _Clock:
    """Convertit un instant en (heure de bloc alignée sur 100 ms, DAA score cohérent)."""

    def __init__(self, reference_ms: int, reference_daa: int):
        self.reference_ms, self.reference_daa = reference_ms, reference_daa

    def make_tx(self, time_ms: int, inputs: list[tuple[str, int]], outputs: list[tuple[str, int]], label: str,
                outpoints: list[str] | None = None) -> Transaction:
        """`outpoints` (facultatif) : la sortie exacte dépensée par chaque entrée, dans l'ordre."""
        time_ms -= time_ms % BLOCK_INTERVAL_MS
        body = json.dumps([time_ms, inputs, outputs, label] + ([outpoints] if outpoints else []))
        return {
            "tx_id": hashlib.sha256(body.encode()).hexdigest(),
            "block_hash": hashlib.sha256(f"synthetic-block-{time_ms}".encode()).hexdigest(),
            "block_time_ms": time_ms,
            "daa_score": self.reference_daa + (time_ms - self.reference_ms) // BLOCK_INTERVAL_MS,
            "inputs": [{"address": a, "amount_sompi": v, **({"outpoint": outpoints[k]} if outpoints else {})}
                       for k, (a, v) in enumerate(inputs)],
            "outputs": [{"address": a, "amount_sompi": v} for a, v in outputs],
            "source": "synthetic",
            "label": label,
        }

    def pay(self, time_ms: int, sender: str, recipients: list[tuple[str, int]], label: str, change: int = 0) -> Transaction:
        """Paiement UTXO classique : un expéditeur, des destinataires, un rendu de monnaie éventuel."""
        spent = sum(v for _, v in recipients) + change + FEE_SOMPI
        return self.make_tx(time_ms, [(sender, spent)], recipients + ([(sender, change)] if change else []), label)


def _clock_for(txs: list[Transaction]) -> tuple[_Clock, int, int]:
    """Cale l'horloge synthétique sur les transactions existantes. Renvoie (horloge, début, fin)."""
    anchored = [tx for tx in txs if tx["daa_score"] > 0]
    if not txs:
        end = OFFLINE_END_MS
        return _Clock(end, OFFLINE_DAA_SCORE), end - SCENARIO_SPAN_MS - LEAD_IN_MS, end
    reference = anchored[-1] if anchored else txs[-1]
    clock = _Clock(reference["block_time_ms"], reference["daa_score"] or OFFLINE_DAA_SCORE)
    end = max(tx["block_time_ms"] for tx in txs)
    start = min(min(tx["block_time_ms"] for tx in txs), end - SCENARIO_SPAN_MS - LEAD_IN_MS)
    return clock, start, end


def generate_decoys(clock: _Clock, start_ms: int, end_ms: int, seed: int = 42) -> list[Transaction]:
    """Activités légitimes qui RESSEMBLENT à un fan-out mais ne doivent pas être signalées.

    - pool de minage : distributions régulières, montants identiques  -> entropie nulle
    - paie           : un fan-out rapide, montants égaux              -> entropie nulle
    - exchange       : montants variés, mais destinataires qui redépensent à des
                       moments quelconques                            -> pas de réveil synchronisé
    """
    rng = random.Random(f"decoys-{seed}")
    txs: list[Transaction] = []

    pool, miners = _address("pool"), [_address(f"miner-{i}") for i in range(14)]
    for t in range(start_ms, end_ms, 10 * 60_000):
        txs.append(clock.pay(t, pool, [(m, _sompi(194.454365)) for m in miners], "pool_payout", _sompi(5_000)))

    employees = [(_address(f"employee-{i}"), _sompi(1_500)) for i in range(22)]
    txs.append(clock.pay(start_ms + (end_ms - start_ms) // 3, _address("employer"), employees, "payroll"))

    clients = [_address(f"client-{i}") for i in range(21)]
    withdrawal_time = start_ms + (end_ms - start_ms) // 5
    withdrawals = [(c, _sompi(round(rng.uniform(50, 900), 2))) for c in clients]
    txs.append(clock.pay(withdrawal_time, _address("exchange"), withdrawals, "exchange_withdrawal"))
    for client, amount in withdrawals[:12]:  # dépenses étalées sur des heures : comportement humain
        spend_time = rng.randrange(withdrawal_time + 5 * 60_000, end_ms)
        txs.append(clock.pay(spend_time, client, [(_address(f"shop-{rng.randrange(6)}"), amount // 2)],
                             "background", amount - amount // 2 - FEE_SOMPI))
    return txs


def generate_p2p_noise(clock: _Clock, start_ms: int, end_ms: int, seed: int = 42, count: int = 300) -> list[Transaction]:
    """Paiements pair-à-pair aléatoires : bruit de fond de secours quand l'API est injoignable."""
    rng = random.Random(f"p2p-{seed}")
    users = [_address(f"user-{i}") for i in range(60)]
    txs = []
    for _ in range(count):
        sender, recipient = rng.sample(users, 2)
        amount = _sompi(round(rng.lognormvariate(3, 1.2), 2))
        txs.append(clock.pay(rng.randrange(start_ms, end_ms), sender, [(recipient, amount)], "background",
                             _sompi(round(rng.uniform(1, 50), 2))))
    return txs


# --------------------------------------------------------------------------- #
# 3. Injecteur de cellule dormante
# --------------------------------------------------------------------------- #

def _synchronised_delays(rng: random.Random, count: int) -> list[int]:
    """Délais de réveil (ms) tenant dans WAKE_WINDOW_MS avec un écart-type < WAKE_SIGMA_MAX_MS.

    Des bots déclenchés par le même signal réagissent presque en même temps : on tire
    une gaussienne étroite. On retire jusqu'à satisfaire la contrainte (boucle déterministe).
    """
    while True:
        delays = [int(min(WAKE_WINDOW_MS - 100, max(0, rng.gauss(1_400, 450)))) for _ in range(count)]
        delays = [d - d % BLOCK_INTERVAL_MS for d in delays]
        if statistics.pstdev(delays) < WAKE_SIGMA_MAX_MS:
            return delays


def inject_sleeper_cell(txs: list[Transaction], seed: int = 42, ghost_count: int | None = None,
                        total_kas: float | None = None, hibernation_ms: int = HIBERNATION_MS) -> list[Transaction]:
    """Ajoute à `txs` un scénario complet de cellule dormante et renvoie la liste triée.

    Le scénario est calé pour se terminer en même temps que les transactions fournies :
        T0            fan-out : 1 source -> 20 à 25 fantômes, montants asymétriques, sur 3 blocs
        T0 .. T0+4h   hibernation : aucune transaction des fantômes
        T0+4h         réveil : tous les fantômes vident leur solde en < 3 s vers 3 collecteurs
        ensuite       3 sauts, avec mélange de fonds légitimes (matière pour le taint engine)

    Même `seed` => mêmes adresses, mêmes montants, mêmes délais. Le laboratoire d'attaque peut
    régler le nombre de fantômes, le montant total dispersé et la durée d'hibernation ; sans ces
    réglages, le scénario par défaut est inchangé.
    """
    clock, _, end_ms = _clock_for(txs)
    rng = random.Random(f"sleeper-{seed}")
    wake_ms = end_ms - AFTER_WAKE_MS
    wake_ms -= wake_ms % BLOCK_INTERVAL_MS
    t0 = wake_ms - hibernation_ms
    cell: list[Transaction] = []

    # --- Phase 1 : dispersion ---------------------------------------------- #
    source = _address(f"sleeper-source-{seed}")
    ghosts = [_address(f"ghost-{seed}-{i}") for i in range(rng.randint(20, 25) if ghost_count is None else ghost_count)]
    amounts_kas = rng.sample([round(300 + k * 0.01, 2) for k in range(18_000)], len(ghosts))  # 300.00–479.99, tous distincts
    if total_kas is not None:  # mêmes proportions asymétriques, ramenées au total demandé
        scale = total_kas / sum(amounts_kas)
        amounts_kas = [round(a * scale, 4) for a in amounts_kas]
    funding = {g: _sompi(a) for g, a in zip(ghosts, amounts_kas)}
    batches = [ghosts[i::3] for i in range(3)]
    remaining = sum(funding.values()) + len(batches) * FEE_SOMPI + _sompi(round(rng.uniform(50, 200), 2))
    funded_by: dict[str, str] = {}  # fantôme -> sortie exacte de la dispersion qui le finance
    for batch, offset in zip(batches, (0, 100, 300)):  # 3 transactions sur 4 blocs consécutifs
        remaining -= sum(funding[g] for g in batch) + FEE_SOMPI
        tx = clock.pay(t0 + offset, source, [(g, funding[g]) for g in batch], "fanout", remaining)
        funded_by.update({g: outpoint(tx["tx_id"], k) for k, g in enumerate(batch)})
        cell.append(tx)

    # --- Phase 2 : hibernation = on n'émet rien ---------------------------- #

    # --- Phase 3 : réveil synchronisé (fan-in) ----------------------------- #
    collectors = [_address(f"collector-{seed}-{i}") for i in range(3)]
    collected = dict.fromkeys(collectors, 0)
    for i, (ghost, delay) in enumerate(zip(ghosts, _synchronised_delays(rng, len(ghosts)))):
        collector = collectors[i % 3]
        collected[collector] += funding[ghost] - FEE_SOMPI
        cell.append(clock.make_tx(wake_ms + delay, [(ghost, funding[ghost])],
                                  [(collector, funding[ghost] - FEE_SOMPI)], "wake", [funded_by[ghost]]))

    # --- Sauts suivants : dilution dans des fonds légitimes ---------------- #
    c0, c1, c2 = collectors
    deposit, hot_wallet, mule_a, mule_b, mixed, cashout, beyond = (
        _address(f"{name}-{seed}") for name in
        ("exchange-deposit", "exchange-hot", "mule-a", "mule-b", "mixed", "cashout", "beyond"))
    legit_a, legit_b = _address("legit-depositor-a"), _address("legit-depositor-b")
    t = wake_ms + 60_000
    # saut 2 : chaque collecteur évacue
    cell.append(clock.make_tx(t, [(c0, collected[c0])], [(deposit, collected[c0] - FEE_SOMPI)], "hop"))
    half = (collected[c1] - FEE_SOMPI) // 2
    cell.append(clock.make_tx(t + 500, [(c1, collected[c1])],
                              [(mule_a, half), (mule_b, collected[c1] - FEE_SOMPI - half)], "hop"))
    cell.append(clock.make_tx(t + 900, [(c2, collected[c2])], [(cashout, collected[c2] - FEE_SOMPI)], "hop"))
    # saut 3 : entrées contaminées + entrées propres dans LA MÊME transaction UTXO => contamination partielle
    clean_big, clean_small = _sompi(6_200), _sompi(450)
    cell.append(clock.make_tx(t + 120_000, [(deposit, collected[c0] - FEE_SOMPI), (legit_a, clean_big)],
                              [(hot_wallet, collected[c0] + clean_big - 2 * FEE_SOMPI)], "hop"))
    cell.append(clock.make_tx(t + 150_000, [(mule_a, half), (legit_b, clean_small)],
                              [(mixed, half + clean_small - FEE_SOMPI)], "hop"))
    # saut 4 : au-delà de la profondeur de traçage (3 sauts), sert à tester l'arrêt
    cell.append(clock.make_tx(t + 300_000, [(hot_wallet, _sompi(1_000))], [(beyond, _sompi(1_000) - FEE_SOMPI)], "hop"))

    return sorted(txs + cell, key=lambda tx: (tx["block_time_ms"], tx["tx_id"]))


# --------------------------------------------------------------------------- #
# 4. Point d'entrée du pipeline
# --------------------------------------------------------------------------- #

def _api_base(network: str) -> str:
    """Adresse de l'API du réseau demandé. Passée explicitement à chaque appel : deux lectures
    simultanées sur deux réseaux (capture mainnet et flux testnet) ne se marchent pas dessus."""
    if network not in API_BASES:
        raise ValueError(f"réseau inconnu : {network} (attendu : {', '.join(NETWORKS)})")
    return API_BASES[network]


def fetch_testnet_transactions(max_blocks: int = TESTNET_MAX_BLOCKS) -> list[Transaction]:
    """Trafic réel du testnet-10, échantillonné comme celui du mainnet."""
    return fetch_live_transactions(max_blocks=max_blocks, base=TESTNET_API_BASE)


def save_testnet_snapshot(txs: list[Transaction]) -> None:
    TESTNET_SNAPSHOT_PATH.parent.mkdir(exist_ok=True)
    with gzip.open(TESTNET_SNAPSHOT_PATH, "wt") as f:  # ~15 000 tx : compressé pour rester léger dans git
        json.dump(txs, f)


def _load_testnet(use_live: bool) -> list[Transaction]:
    """Testnet : API d'abord si `use_live`, sinon (ou en cas d'échec) l'instantané enregistré."""
    if use_live:
        try:
            live = fetch_testnet_transactions()
            if live:
                return live
        except (requests.RequestException, KeyError, ValueError):
            pass
    if TESTNET_SNAPSHOT_PATH.exists():
        with gzip.open(TESTNET_SNAPSHOT_PATH, "rt") as f:
            return json.load(f)
    raise ValueError("aucun trafic testnet : ni API, ni instantané (python kaspa_ingestor.py --network testnet-10 --snapshot)")


def _load_live(use_live: bool) -> list[Transaction]:
    """Trafic réel : API si `use_live`, sinon (ou en cas d'échec) l'instantané local, sinon rien.

    Ne lève jamais d'exception. L'instantané est fixe : hors-ligne, le résultat reste reproductible.
    """
    if not use_live:
        return json.loads(SNAPSHOT_PATH.read_text()) if SNAPSHOT_PATH.exists() else []
    try:
        live = fetch_live_transactions()
        if live:
            return live
    except (requests.RequestException, KeyError, ValueError):
        pass  # wifi coupé, API en panne ou format inattendu : la démo doit continuer
    if SNAPSHOT_PATH.exists():
        return json.loads(SNAPSHOT_PATH.read_text())
    return []


def build_demo_dataset(use_live: bool = True, seed: int = 42, network: str = "mainnet") -> list[Transaction]:
    """Jeu de données de la démo.

    - `mainnet` : trafic réel + leurres (pool, paie, exchange : faux positifs à écarter) + cellule
      dormante simulée. Repli : API -> data/live_snapshot.json -> bruit synthétique. Avec
      `use_live=False`, le résultat est identique à chaque exécution.
    - `testnet-10` : trafic réel UNIQUEMENT, rien n'est inventé ni injecté. Repli : API ->
      data/testnet_snapshot.json.gz. Sert à montrer le moteur sur ~15 000 vraies transactions.
    """
    recorded = os.environ.get(DATASET_ENV)
    if recorded:  # jeu capturé (ex. vraie cellule du testnet) : rejoué tel quel, rien n'est injecté
        txs = json.loads(Path(recorded).read_text())
        validate_transactions(txs)
        return txs
    if network == "testnet-10":
        txs = sorted(_load_testnet(use_live), key=lambda tx: (tx["block_time_ms"], tx["tx_id"]))
        validate_transactions(txs)
        return txs
    if network != "mainnet":
        raise ValueError(f"réseau inconnu : {network} (attendu : {', '.join(NETWORKS)})")
    background = _load_live(use_live)
    clock, start_ms, end_ms = _clock_for(background)
    txs = background + generate_decoys(clock, start_ms, end_ms, seed)
    if not background:
        txs += generate_p2p_noise(clock, start_ms, end_ms, seed)
    txs = inject_sleeper_cell(sorted(txs, key=lambda tx: tx["block_time_ms"]), seed)
    validate_transactions(txs)
    return txs


def read_chain(network: str = "testnet-10", cursor: int | None = None,
               backfill_blocks: int = LIVE_BACKFILL_BLOCKS) -> dict:
    """Suite de la chaîne virtuelle depuis `cursor`, pour le temps réel.

    Contrairement à l'échantillonnage de la démo, rien n'est sauté : toutes les pages sont lues, dans
    l'ordre. Mais chacune ne l'est qu'UNE fois, quand elle est terminée et indexée par l'API (voir
    `LIVE_SAFETY_BLOCKS`) : ~1 requête lourde toutes les 9 s, loin sous la limite de l'API publique.
    Le prix est un retard : les blocs arrivent ici ~11 à 25 s après leur minage.

    Renvoie `{"blocks", "transactions", "cursor", "tip"}`. `blocks` liste tous les blocs de chaîne,
    y compris ceux sans transaction ; `cursor` est à repasser à l'appel suivant. Ne patiente jamais :
    lève `RateLimited` (ou une autre `requests.RequestException`) et laisse le curseur intact.
    """
    base = _api_base(network)
    tip = _chain_tip(base, patient=False)
    readable_end = tip - LIVE_SAFETY_BLOCKS
    readable_end -= readable_end % CHAIN_SLICE_BLOCKS
    start = readable_end - backfill_blocks if cursor is None else max(cursor, readable_end - LIVE_MAX_CATCH_UP_BLOCKS)
    start -= start % CHAIN_SLICE_BLOCKS
    starts = range(start, readable_end, CHAIN_SLICE_BLOCKS)
    with ThreadPoolExecutor(max_workers=PARALLEL_DOWNLOADS) as pool:
        pages = list(pool.map(partial(_fetch_chain_page, base=base, patient=False), starts))
    chain_blocks = sorted((block for page in pages for block in page), key=lambda b: int(b["timestamp"]))
    return {
        "blocks": [{"hash": block["hash"], "time_ms": int(block["timestamp"]), "daa_score": int(block["daa_score"]),
                    "blue_score": int(block["blue_score"]), "tx_count": len(block.get("transactions") or [])}
                   for block in chain_blocks],
        "transactions": sorted(_page_transactions(chain_blocks), key=lambda tx: (tx["block_time_ms"], tx["tx_id"])),
        "cursor": readable_end if starts else (start if cursor is None else cursor),
        "tip": tip,
    }


def fetch_recent_transactions(network: str = "testnet-10", since_blue_score: int | None = None,
                              window_blocks: int = LIVE_BACKFILL_BLOCKS) -> tuple[list[Transaction], int]:
    """Nouvelles transactions depuis `since_blue_score`, et le curseur à repasser à l'appel suivant.

    Raccourci de `read_chain` pour qui n'a besoin que des transactions (vue temps réel de `app.py`).
    """
    chain = read_chain(network, since_blue_score, window_blocks)
    return chain["transactions"], chain["cursor"]


def capture_testnet(scenario: dict[str, list[str]], background_blocks: int = 1500,
                    seed: int = 42) -> list[Transaction]:
    """Capture une VRAIE cellule dormante du testnet-10, au milieu du trafic réel.

    `scenario` associe une étiquette (fanout, wake, hop) aux identifiants des transactions
    envoyées par `scripts/testnet_cell.py`. Pour chacune, on télécharge la tranche complète de
    100 blocs de chaîne qui l'a acceptée, avec tout le trafic réel qu'elle contient. S'y ajoutent
    un échantillon de bruit de fond et les leurres synthétiques (aucune cellule injectée).

    En production, la capture serait continue ; ici, on cible les instants du scénario pour que
    la démo reste légère. L'étiquette sert uniquement de vérité terrain : le moteur ne la lit jamais.
    """
    base = TESTNET_API_BASE
    background = fetch_live_transactions(max_blocks=background_blocks, base=base)
    labels = {tx_id: label for label, ids in scenario.items() for tx_id in ids}
    starts: set[int] = set()
    for tx_id in labels:
        accepted = int(_get(f"/transactions/{tx_id}", base=base, inputs="false", outputs="false")["accepting_block_blue_score"])
        start = accepted - accepted % CHAIN_SLICE_BLOCKS
        starts.update((start, start + CHAIN_SLICE_BLOCKS))  # la tranche suivante, au cas où
    with ThreadPoolExecutor(max_workers=PARALLEL_DOWNLOADS) as pool:
        pages = list(pool.map(partial(_fetch_chain_slice, base=base), sorted(starts)))

    unique = {tx["tx_id"]: tx for tx in background}
    unique.update({tx["tx_id"]: tx for page in pages for tx in page})
    missing = [tx_id for tx_id in labels if tx_id not in unique]
    if missing:
        raise RuntimeError(f"{len(missing)} transaction(s) du scénario introuvables dans les tranches : {missing[:3]}")
    for tx_id, label in labels.items():
        unique[tx_id]["label"] = label
    txs = sorted(unique.values(), key=lambda tx: (tx["block_time_ms"], tx["tx_id"]))
    clock, start_ms, end_ms = _clock_for(txs)
    txs = sorted(txs + generate_decoys(clock, start_ms, end_ms, seed), key=lambda tx: (tx["block_time_ms"], tx["tx_id"]))
    validate_transactions(txs)
    return txs


def describe_dataset(txs: list[Transaction]) -> dict:
    """Résumé chiffré d'un jeu de données (affiché par la CLI et utilisable par l'interface)."""
    times = [tx["block_time_ms"] for tx in txs]
    return {
        "tx_count": len(txs),
        "by_source": dict(Counter(tx["source"] for tx in txs)),
        "by_label": dict(Counter(tx["label"] for tx in txs)),
        "address_count": len({io["address"] for tx in txs for io in tx["inputs"] + tx["outputs"]}),
        "start_ms": min(times),
        "end_ms": max(times),
        "span_hours": round((max(times) - min(times)) / 3_600_000, 2),
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="Construit le jeu de données de démo SilentDAG.")
    parser.add_argument("--offline", action="store_true", help="ne pas appeler l'API Kaspa")
    parser.add_argument("--snapshot", action="store_true", help="enregistrer le trafic réel pour une démo hors-ligne")
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--network", choices=NETWORKS, default="mainnet",
                        help="mainnet : réel + cellule simulée + leurres ; testnet-10 : réel uniquement")
    args = parser.parse_args()

    if args.snapshot and args.network == "testnet-10":
        live = fetch_testnet_transactions()
        save_testnet_snapshot(live)
        print(f"{len(live)} transactions réelles du testnet-10 enregistrées dans {TESTNET_SNAPSHOT_PATH}")
        return
    if args.snapshot:
        live = fetch_live_transactions()
        SNAPSHOT_PATH.parent.mkdir(exist_ok=True)
        SNAPSHOT_PATH.write_text(json.dumps(live))
        print(f"{len(live)} transactions réelles enregistrées dans {SNAPSHOT_PATH}")
        return
    print(json.dumps(describe_dataset(build_demo_dataset(use_live=not args.offline, seed=args.seed, network=args.network)), indent=2))


if __name__ == "__main__":
    main()
