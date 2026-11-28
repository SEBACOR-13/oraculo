"""Configuracion leida del entorno."""

from __future__ import annotations

import os
from dataclasses import dataclass
from functools import lru_cache

from dotenv import load_dotenv

load_dotenv()


@dataclass(frozen=True)
class Settings:
    token: str
    scb_path: str
    scb_b64: str
    db_id: str
    keyspace: str
    gemini_key: str
    gemini_model: str

    @property
    def base_lista(self) -> bool:
        return bool(self.token) and bool(self.scb_path or self.scb_b64 or self.db_id)

    @property
    def modelo_listo(self) -> bool:
        return bool(self.gemini_key)


def _var(nombre: str, por_defecto: str = "") -> str:
    """Lee una variable de entorno y le quita los espacios de los extremos.

    Estos valores se pegan a mano en formularios web (Render, GitHub
    Secrets) y es facil que arrastren un salto de linea. Una clave con un
    '\n' al final falla la autenticacion con un error que no se parece en
    nada a su causa.
    """
    return os.getenv(nombre, por_defecto).strip()


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings(
        token=_var("ASTRA_DB_TOKEN"),
        scb_path=_var("ASTRA_SCB_PATH"),
        scb_b64=_var("ASTRA_SCB_B64"),
        db_id=_var("ASTRA_DB_ID"),
        keyspace=_var("ASTRA_KEYSPACE", "shortener"),
        gemini_key=_var("GEMINI_API_KEY"),
        gemini_model=_var("GEMINI_MODEL", "gemini-3.5-flash-lite"),
    )
