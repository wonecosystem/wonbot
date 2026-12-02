"""
Proteção do WonBot por token.

Regras:
  · o servidor guarda só o SHA-256 do token, nunca o token em texto;
  · o navegador recebe um cookie HttpOnly assinado por HMAC, então o token não
    fica circulando em cada requisição;
  · `?token=...` na URL autentica e já troca por cookie (serve para abrir de outra
    máquina sem digitar nada);
  · `/hook` só aceita requisição de loopback — é o Hermes chamando, não a internet;
  · erro de token tem atraso crescente, para não virar oráculo de força bruta.

O token em claro é gerado uma vez (`python -m auth --gerar`) e entregue ao Glauco.
Depois disso, só o hash existe no disco.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import secrets
import time
from pathlib import Path
from typing import Any

ARQUIVO = Path(os.environ.get("WONBOT_AUTH", Path(__file__).resolve().parent / "auth.json"))
COOKIE = "wonbot_sess"
COOKIE_DIAS = 30

# Controle simples de tentativas por IP
_tentativas: dict[str, list[float]] = {}
MAX_TENTATIVAS = 8
JANELA = 300  # 5 minutos


# ---------------------------------------------------------------------------
# Armazenamento do hash
# ---------------------------------------------------------------------------


def _carregar() -> dict[str, Any]:
    try:
        return json.loads(ARQUIVO.read_text(encoding="utf-8"))
    except Exception:
        return {}


def _salvar(dados: dict[str, Any]) -> None:
    ARQUIVO.write_text(json.dumps(dados, indent=2), encoding="utf-8")
    try:
        ARQUIVO.chmod(0o600)
    except OSError:
        pass


def configurado() -> bool:
    return bool(_carregar().get("token_hash"))


def gerar() -> str:
    """Cria um token novo. Devolve o token em claro (única vez que ele existe)."""
    token = secrets.token_urlsafe(32)
    dados = _carregar()
    dados["token_hash"] = hashlib.sha256(token.encode()).hexdigest()
    dados["criado_em"] = time.strftime("%Y-%m-%d %H:%M:%S")
    _salvar(dados)
    return token


def revogar() -> None:
    """Invalida o token atual (o próximo acesso exige token novo)."""
    dados = _carregar()
    dados.pop("token_hash", None)
    dados["revogado_em"] = time.strftime("%Y-%m-%d %H:%M:%S")
    _salvar(dados)


# ---------------------------------------------------------------------------
# Validação
# ---------------------------------------------------------------------------


def _hash(token: str) -> str:
    return hashlib.sha256(token.strip().encode()).hexdigest()


def token_valido(token: str) -> bool:
    if not token:
        return False
    guardado = _carregar().get("token_hash") or ""
    if not guardado:
        return False
    return hmac.compare_digest(_hash(token), guardado)


def assinatura_cookie() -> str:
    """Valor do cookie: derivado do hash guardado (muda quando o token muda)."""
    guardado = _carregar().get("token_hash") or ""
    if not guardado:
        return ""
    return hmac.new(guardado.encode(), b"wonbot-sessao-v1", hashlib.sha256).hexdigest()


def cookie_valido(valor: str | None) -> bool:
    esperado = assinatura_cookie()
    if not valor or not esperado:
        return False
    return hmac.compare_digest(valor, esperado)


# ---------------------------------------------------------------------------
# Anti força bruta
# ---------------------------------------------------------------------------


def pode_tentar(ip: str) -> bool:
    agora = time.time()
    historico = [t for t in _tentativas.get(ip, []) if agora - t < JANELA]
    _tentativas[ip] = historico
    return len(historico) < MAX_TENTATIVAS


def registrar_erro(ip: str) -> None:
    _tentativas.setdefault(ip, []).append(time.time())


def limpar_tentativas(ip: str) -> None:
    _tentativas.pop(ip, None)


# ---------------------------------------------------------------------------
# CLI: python auth.py --gerar | --revogar | --status
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    import sys

    acao = sys.argv[1] if len(sys.argv) > 1 else "--status"
    if acao == "--gerar":
        print(gerar())
    elif acao == "--revogar":
        revogar()
        print("token revogado")
    else:
        print("configurado" if configurado() else "sem token")
