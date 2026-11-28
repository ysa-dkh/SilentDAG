"""Point d'entrée Vercel : expose l'app FastAPI du projet (server.py) en fonction Python.

Vercel route toutes les requêtes ici (voir vercel.json) ; server.py sert à la fois l'API
(/api/...) et le frontend React compilé (frontend/dist).
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from server import app  # noqa: E402,F401
