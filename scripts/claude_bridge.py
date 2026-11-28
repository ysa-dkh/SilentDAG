#!/usr/bin/env python3
"""Pont local entre l'app SilentDAG et Claude Code, pour la présentation.

    python3 scripts/claude_bridge.py          # écoute sur http://127.0.0.1:8787

Le bouton « Demander à Claude » de l'app envoie les métriques d'une alerte à ce pont, qui
les transmet à `claude -p` (Claude Code en mode non interactif, avec le compte de la personne
qui le lance) et renvoie la réponse. Le pont n'écoute que sur cette machine : il sert la démo
de son propriétaire, pas un service public.

Comme pour le copilote : Claude reformule des métriques déjà calculées, il n'en invente aucune.
"""
from __future__ import annotations

import json
import os
import subprocess
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HOST, PORT = "127.0.0.1", 8787
ALLOWED_ORIGINS = {"https://silentdag.vercel.app", "http://localhost:8000", "http://127.0.0.1:8000",
                   "http://localhost:5173"}
TIMEOUT_S = 120
MODEL = os.environ.get("CLAUDE_BRIDGE_MODEL", "haiku")  # rapide pour la démo ; ex. "opus" pour plus de finesse

PROMPT = """Tu es analyste conformité anti-blanchiment. Voici les métriques d'une alerte calculées par le
moteur SilentDAG sur le BlockDAG Kaspa (JSON ci-dessous). En français, en 5 phrases au plus :
1) le verdict, 2) pourquoi c'est suspect (dispersion, sommeil, réveil synchronisé), 3) où est parti
l'argent, 4) ce que l'analyste devrait faire. N'invente aucun chiffre ni aucune adresse : utilise
uniquement ceux du JSON. Pas de titre, pas de liste à puces.

{metrics}"""


def ask_claude(cluster: dict) -> str:
    metrics = json.dumps(cluster, ensure_ascii=False, indent=1)
    result = subprocess.run(["claude", "-p", "--model", MODEL, PROMPT.format(metrics=metrics)],
                            capture_output=True, text=True, timeout=TIMEOUT_S)
    if result.returncode != 0:
        raise RuntimeError(result.stderr.strip() or "claude -p a échoué")
    return result.stdout.strip()


class Bridge(BaseHTTPRequestHandler):
    def _cors(self) -> None:
        origin = self.headers.get("Origin", "")
        if origin in ALLOWED_ORIGINS:
            self.send_header("Access-Control-Allow-Origin", origin)
            self.send_header("Vary", "Origin")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "content-type")
        self.send_header("Access-Control-Allow-Private-Network", "true")  # site public -> localhost

    def _json(self, status: int, body: dict) -> None:
        data = json.dumps(body, ensure_ascii=False).encode()
        self.send_response(status)
        self._cors()
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_OPTIONS(self) -> None:  # pré-vérification CORS du navigateur
        self.send_response(204)
        self._cors()
        self.end_headers()

    def do_GET(self) -> None:
        if self.path == "/health":
            return self._json(200, {"ok": True})
        self._json(404, {"error": "inconnu"})

    def do_POST(self) -> None:
        if self.path != "/ask":
            return self._json(404, {"error": "inconnu"})
        try:
            body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))) or b"{}")
            cluster = body.get("cluster")
            if not isinstance(cluster, dict):
                return self._json(400, {"error": "cluster manquant"})
            self._json(200, {"text": ask_claude(cluster)})
        except subprocess.TimeoutExpired:
            self._json(504, {"error": "Claude Code n'a pas répondu à temps"})
        except Exception as exc:  # noqa: BLE001 - l'app affiche le message, la démo continue
            self._json(500, {"error": str(exc)})

    def log_message(self, fmt: str, *args) -> None:
        print(f"[pont Claude] {self.command} {self.path} -> {args[1] if len(args) > 1 else ''}")


if __name__ == "__main__":
    print(f"Pont Claude Code : http://{HOST}:{PORT}  (Ctrl+C pour arrêter)")
    ThreadingHTTPServer((HOST, PORT), Bridge).serve_forever()
