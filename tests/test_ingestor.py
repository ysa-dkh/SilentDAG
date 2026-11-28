"""Tests du module 1. Lançables avec `pytest` ou directement : `python tests/test_ingestor.py`.

Aucun appel réseau : tout passe par le mode hors-ligne déterministe.
"""
from __future__ import annotations

import statistics
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import kaspa_ingestor as ki  # noqa: E402
from contracts import validate_transactions  # noqa: E402


def _dataset(seed: int = 42) -> list[dict]:
    return ki.build_demo_dataset(use_live=False, seed=seed)


def _senders(tx: dict) -> set[str]:
    return {i["address"] for i in tx["inputs"]}


def test_offline_dataset_respects_contract():
    txs = _dataset()
    validate_transactions(txs)
    assert all(tx["block_time_ms"] % 100 == 0 for tx in txs if tx["source"] == "synthetic")
    assert len({tx["tx_id"] for tx in txs}) == len(txs)


def test_same_seed_gives_identical_dataset():
    assert _dataset(42) == _dataset(42)
    assert _dataset(42) != _dataset(7)


def test_fanout_is_fast_and_asymmetric():
    fanout = [tx for tx in _dataset() if tx["label"] == "fanout"]
    source = _senders(fanout[0])
    assert all(_senders(tx) == source for tx in fanout), "une seule source"
    ghost_amounts = [o["amount_sompi"] for tx in fanout for o in tx["outputs"] if o["address"] not in source]
    assert 20 <= len(ghost_amounts) <= 25
    assert len(set(ghost_amounts)) == len(ghost_amounts), "montants tous différents"
    assert max(tx["block_time_ms"] for tx in fanout) - min(tx["block_time_ms"] for tx in fanout) <= 1_000


def test_ghosts_hibernate_then_wake_in_sync():
    txs = _dataset()
    fanout = [tx for tx in txs if tx["label"] == "fanout"]
    wake = [tx for tx in txs if tx["label"] == "wake"]
    source = _senders(fanout[0])
    ghosts = {o["address"] for tx in fanout for o in tx["outputs"]} - source

    spending = [tx for tx in txs if _senders(tx) & ghosts]
    assert spending == wake, "les fantômes ne dépensent qu'au réveil"
    assert {a for tx in wake for a in _senders(tx)} == ghosts, "tous les fantômes se réveillent"

    wake_times = [tx["block_time_ms"] for tx in wake]
    assert min(wake_times) - max(tx["block_time_ms"] for tx in fanout) >= 3.9 * 3_600_000
    assert max(wake_times) - min(wake_times) < ki.WAKE_WINDOW_MS
    assert statistics.pstdev(wake_times) < ki.WAKE_SIGMA_MAX_MS
    assert 2 <= len({o["address"] for tx in wake for o in tx["outputs"]}) <= 3


def test_hops_mix_tainted_and_clean_inputs():
    hops = [tx for tx in _dataset() if tx["label"] == "hop"]
    assert any(len(_senders(tx)) == 2 for tx in hops), "au moins une transaction mélange deux origines"


def test_decoys_are_present():
    labels = {tx["label"] for tx in _dataset()}
    assert {"pool_payout", "payroll", "exchange_withdrawal", "background"} <= labels
    payroll = next(tx for tx in _dataset() if tx["label"] == "payroll")
    assert len({o["amount_sompi"] for o in payroll["outputs"]}) == 1, "paie = montants égaux"


def test_injection_anchors_on_existing_transactions():
    clock = ki._Clock(2_000_000_000_000, 700_000_000)
    background = [clock.pay(2_000_000_000_000, "kaspa:qa", [("kaspa:qb", 5_000_000)], "background")]
    txs = ki.inject_sleeper_cell(background, seed=1)
    validate_transactions(txs)
    assert max(tx["block_time_ms"] for tx in txs) <= 2_000_000_000_000
    assert all(tx["daa_score"] <= 700_000_000 for tx in txs)


def test_api_transaction_conversion():
    chain_block = {"hash": "b2", "timestamp": 1795861847171, "daa_score": 123}
    api_tx = {
        "transaction_id": "aa", "is_accepted": True,
        "inputs": [{"previous_outpoint_address": "kaspa:qsender", "previous_outpoint_amount": 1_000}],
        "outputs": [{"script_public_key_address": "kaspa:qdest", "amount": 900}],
    }
    tx = ki._to_contract(api_tx, chain_block)
    assert tx["block_hash"] == "b2" and tx["daa_score"] == 123 and tx["source"] == "live"
    assert tx["block_time_ms"] == 1795861847171
    assert tx["inputs"] == [{"address": "kaspa:qsender", "amount_sompi": 1_000}]
    validate_transactions([tx])

    assert ki._to_contract({**api_tx, "inputs": None}, chain_block) is None, "coinbase ignorée"
    assert ki._to_contract({**api_tx, "is_accepted": False}, chain_block) is None, "transaction rejetée ignorée"
    unresolved = {**api_tx, "inputs": [{"previous_outpoint_address": None, "previous_outpoint_amount": None}]}
    assert ki._to_contract(unresolved, chain_block) is None, "entrée non résolue ignorée"


def test_mainnet_offline_mixes_real_snapshot_with_simulated_cell():
    txs = ki.build_demo_dataset(use_live=False, network="mainnet")
    sources = {tx["source"] for tx in txs}
    assert sources == {"live", "synthetic"}  # vrai trafic + cellule et leurres inventés
    assert {"fanout", "wake", "pool_payout", "payroll", "exchange_withdrawal"} <= {tx["label"] for tx in txs}


def test_testnet_offline_is_real_traffic_only():
    txs = ki.build_demo_dataset(use_live=False, network="testnet-10")
    validate_transactions(txs)
    assert txs and {tx["source"] for tx in txs} == {"live"}  # rien d'inventé ni d'injecté
    assert all(io["address"].startswith("kaspatest:") for tx in txs for io in tx["inputs"] + tx["outputs"])


def test_unknown_network_is_rejected():
    try:
        ki.build_demo_dataset(use_live=False, network="ethereum")
    except ValueError:
        return
    raise AssertionError("un réseau inconnu doit lever ValueError")


def _fake_chain(tip: int, pages: dict[int, list[dict]] | None = None):
    """Remplace les deux appels réseau de `read_chain` ; renvoie la liste des pages demandées."""
    asked: list[int] = []
    real = ki._chain_tip, ki._fetch_chain_page
    ki._chain_tip = lambda base=None, patient=True: tip
    ki._fetch_chain_page = lambda start, base=None, patient=True: asked.append(start) or (pages or {}).get(start, [])
    return asked, real


def _chain_block(blue_score: int, time_ms: int, tx_ids: tuple[str, ...] = ()) -> dict:
    tx = lambda tx_id: {"transaction_id": tx_id, "is_accepted": True,
                        "inputs": [{"previous_outpoint_address": "kaspatest:qa", "previous_outpoint_amount": 500}],
                        "outputs": [{"script_public_key_address": "kaspatest:qb", "amount": 400}]}
    return {"hash": f"block-{blue_score}", "timestamp": str(time_ms), "daa_score": str(blue_score + 7),
            "blue_score": str(blue_score), "transactions": [tx(i) for i in tx_ids]}


def test_read_chain_reads_each_complete_page_once():
    """Temps réel : seules les pages terminées et indexées sont lues, et jamais deux fois."""
    asked, real = _fake_chain(tip=1_555)
    try:
        first = ki.read_chain("testnet-10")  # la pointe est à 1555 : lisible jusqu'à 1400 (marge d'indexation)
        assert asked == [1100, 1200, 1300] and first["cursor"] == 1400 and first["tip"] == 1_555
        asked.clear()
        assert ki.read_chain("testnet-10", first["cursor"])["cursor"] == 1400 and asked == []  # rien de neuf : aucune requête
        ki._chain_tip = lambda base=None, patient=True: 1_625
        assert ki.read_chain("testnet-10", 1400)["cursor"] == 1500 and asked == [1400]  # une page de plus, une requête
        ki._chain_tip = lambda base=None, patient=True: 9_000
        ki.read_chain("testnet-10", 1500)
        assert asked[1] == 9_000 - 120 - 80 - 1200  # longue coupure : on ne rattrape que les 2 dernières minutes
    finally:
        ki._chain_tip, ki._fetch_chain_page = real


def test_read_chain_returns_blocks_and_their_transactions():
    pages = {1300: [_chain_block(1310, 5_000, ("t1", "t2")), _chain_block(1305, 4_000)]}
    asked, real = _fake_chain(tip=1_530, pages=pages)
    try:
        chain = ki.read_chain("testnet-10", 1300)
        txs, cursor = ki.fetch_recent_transactions("testnet-10", 1300)
    finally:
        ki._chain_tip, ki._fetch_chain_page = real
    assert [(b["hash"], b["time_ms"], b["tx_count"]) for b in chain["blocks"]] == [("block-1305", 4_000, 0), ("block-1310", 5_000, 2)]
    assert [tx["tx_id"] for tx in chain["transactions"]] == ["t1", "t2"] and chain["transactions"][0]["block_hash"] == "block-1310"
    validate_transactions(chain["transactions"])
    assert [tx["tx_id"] for tx in txs] == ["t1", "t2"] and cursor == 1400
    try:
        ki.read_chain("ethereum")
    except ValueError:
        return
    raise AssertionError("un réseau inconnu doit lever ValueError")


def test_request_budget_follows_the_public_api_limits():
    budget = ki._Budget(limit=3, window_s=100)
    assert [budget.wait_s(now=t) for t in (0, 1, 2)] == [0.0, 0.0, 0.0]
    assert budget.wait_s(now=10) == 90  # 3 requêtes en 100 s : la suivante attend que la plus ancienne sorte
    assert budget.wait_s(now=100) == 0.0 and budget.wait_s(now=100.5) == 0.5
    assert ki.HEAVY_REQUESTS_PER_WINDOW <= 50 and ki.RATE_WINDOW_S == 100  # limite annoncée : 50 par 100 s


def test_realtime_calls_never_block_when_the_budget_is_spent():
    real_budgets, real_send = ki._BUDGETS, ki._send
    ki._BUDGETS = {"heavy": ki._Budget(limit=0), "light": ki._Budget(limit=5)}
    try:
        try:
            ki._get("/virtual-chain", patient=False, blueScoreGte=0)
        except ki.RateLimited as limited:
            assert limited.retry_after_s >= 0
        else:
            raise AssertionError("budget épuisé : un appel temps réel doit lever RateLimited")

        class TooMany:  # l'API répond 429 : même traitement, avec le délai qu'elle annonce
            status_code, headers = 429, {"Retry-After": "7"}
        ki._send = lambda url, params: TooMany()
        try:
            ki._get("/info/blockdag", patient=False)
        except ki.RateLimited as limited:
            assert limited.retry_after_s == 7
        else:
            raise AssertionError("HTTP 429 : un appel temps réel doit lever RateLimited")
    finally:
        ki._BUDGETS, ki._send = real_budgets, real_send


def test_chain_tip_is_advanced_by_the_cache_age():
    class Cached:
        status_code, headers = 200, {"Age": "7"}
        raise_for_status = lambda self: None
        json = lambda self: {"blueScore": "1000"}
    real = ki._send
    ki._send = lambda url, params: Cached()
    try:
        assert ki._chain_tip(ki.TESTNET_API_BASE) == 1070  # réponse vieille de 7 s : la pointe a avancé d'autant
    finally:
        ki._send = real
    assert ki.API_BASE == "https://api.kaspa.org" and ki._api_base("testnet-10") == ki.TESTNET_API_BASE


if __name__ == "__main__":
    for name, test in list(globals().items()):
        if name.startswith("test_"):
            test()
            print(f"ok  {name}")
