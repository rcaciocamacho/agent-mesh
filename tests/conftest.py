"""Entorno de pruebas: PostgreSQL desechable + tokens con ámbitos.

Nunca apunta a la BD real: el DSN por defecto es el contenedor `dev` del
propio repo (docker compose --profile dev, puerto 55432).
"""
import os
import sys

os.environ.setdefault("KB_DSN", "postgresql://kb:kb@127.0.0.1:55432/agentmesh")
os.environ.setdefault("KB_TOKENS", (
    '{"s23": {"token": "tok-full", "scopes": ["public", "interno", "secreto"]},'
    ' "becario": {"token": "tok-lim", "scopes": ["public", "interno"]}}'))
os.environ["KB_TOKEN"] = ""            # sin token legacy en pruebas
os.environ["KB_REDIS_URL"] = ""        # sin bus
os.environ["KB_EMBEDDER"] = "hash"
os.environ.setdefault("KB_STRICT_EDGES", "0")

SERVICE = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "service"))
if SERVICE not in sys.path:
    sys.path.insert(0, SERVICE)

import pytest                      # noqa: E402
from fastapi.testclient import TestClient   # noqa: E402


@pytest.fixture(scope="session")
def client():
    import main
    with TestClient(main.app) as c:
        yield c


@pytest.fixture()
def full():
    return {"Authorization": "Bearer tok-full"}


@pytest.fixture()
def limited():
    return {"Authorization": "Bearer tok-lim"}
