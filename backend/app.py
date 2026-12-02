"""
WonBot — painel de status das tarefas do Hermes.

Recebe os webhooks de saída do Hermes (hooks.outbound), mantém o estado das
tarefas em SQLite e publica tudo por WebSocket para a tela que fica aberta.

Endpoints:
    POST /hook        recebe pre_llm_call / post_llm_call / post_tool_call / on_session_*
    GET  /api/estado  estado atual (para debug e para o primeiro carregamento)
    POST /evento      evento manual ({"tipo": "concluido", "titulo": "..."}) — para testar
    GET  /falas/...   áudios gravados (quando existirem)
    WS   /ws          fluxo de atualizações
    GET  /            painel

Rodar:
    uvicorn app:app --host 0.0.0.0 --port 8090
"""

from __future__ import annotations

import asyncio
import json
import os
import sqlite3
import time
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fastapi import FastAPI, Form, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles

import auth

BASE = Path(__file__).resolve().parent
DB_PATH = Path(os.environ.get("WONBOT_DB", BASE / "wonbot.db"))
FALAS_DIR = BASE / "falas"
STATIC_DIR = BASE / "static"

# Sessões sem atualização por este tempo saem da lista de "trabalhando".
STALE_SECONDS = int(os.environ.get("WONBOT_STALE", "1800"))

# ---------------------------------------------------------------------------
# Estado em memória + persistência simples
# ---------------------------------------------------------------------------

_conn: sqlite3.Connection | None = None
_clientes: set[WebSocket] = set()


def _db() -> sqlite3.Connection:
    global _conn
    if _conn is None:
        _conn = sqlite3.connect(DB_PATH, check_same_thread=False)
        _conn.row_factory = sqlite3.Row
        _conn.execute(
            """
            CREATE TABLE IF NOT EXISTS tarefas (
                chave        TEXT PRIMARY KEY,
                session_id   TEXT,
                titulo       TEXT,
                projeto      TEXT,
                status       TEXT,
                modelo       TEXT,
                plataforma   TEXT,
                iniciado_em  REAL,
                terminado_em REAL,
                resumo       TEXT,
                ultima_acao  TEXT,
                acoes        INTEGER DEFAULT 0,
                origem       TEXT DEFAULT 'humano',
                atualizado   REAL
            )
            """
        )
        # Migração: bancos antigos não têm a coluna "origem".
        colunas = {r[1] for r in _conn.execute("PRAGMA table_info(tarefas)")}
        if "origem" not in colunas:
            _conn.execute("ALTER TABLE tarefas ADD COLUMN origem TEXT DEFAULT 'humano'")
            _conn.commit()

        _conn.execute(
            """
            CREATE TABLE IF NOT EXISTS falas (
                id         INTEGER PRIMARY KEY AUTOINCREMENT,
                chave      TEXT,
                texto      TEXT,
                tipo       TEXT,
                criado_em  REAL
            )
            """
        )
        _conn.commit()
    return _conn


def _upsert(chave: str, **campos: Any) -> dict[str, Any]:
    db = _db()
    linha = db.execute("SELECT * FROM tarefas WHERE chave = ?", (chave,)).fetchone()
    dados = dict(linha) if linha else {"chave": chave, "acoes": 0}
    dados.update({k: v for k, v in campos.items() if v is not None})
    dados["atualizado"] = time.time()

    db.execute(
        """
        INSERT INTO tarefas (chave, session_id, titulo, projeto, status, modelo, plataforma,
                             iniciado_em, terminado_em, resumo, ultima_acao, acoes, origem, atualizado)
        VALUES (:chave, :session_id, :titulo, :projeto, :status, :modelo, :plataforma,
                :iniciado_em, :terminado_em, :resumo, :ultima_acao, :acoes, :origem, :atualizado)
        ON CONFLICT(chave) DO UPDATE SET
            session_id=excluded.session_id, titulo=excluded.titulo, projeto=excluded.projeto,
            status=excluded.status, modelo=excluded.modelo, plataforma=excluded.plataforma,
            iniciado_em=excluded.iniciado_em, terminado_em=excluded.terminado_em,
            resumo=excluded.resumo, ultima_acao=excluded.ultima_acao,
            acoes=excluded.acoes, origem=excluded.origem, atualizado=excluded.atualizado
        """,
        {
            "chave": chave,
            "session_id": dados.get("session_id") or "",
            "titulo": dados.get("titulo") or ("verificação automática" if (dados.get("origem") == "cron") else "tarefa"),
            "projeto": dados.get("projeto") or "",
            "status": dados.get("status") or "working",
            "modelo": dados.get("modelo") or "",
            "plataforma": dados.get("plataforma") or "",
            "iniciado_em": dados.get("iniciado_em") or time.time(),
            "terminado_em": dados.get("terminado_em"),
            "resumo": dados.get("resumo") or "",
            "ultima_acao": dados.get("ultima_acao") or "",
            "acoes": dados.get("acoes") or 0,
            "origem": dados.get("origem") or "humano",
            "atualizado": dados["atualizado"],
        },
    )
    db.commit()
    return dados


def _tarefas() -> list[dict[str, Any]]:
    db = _db()
    agora = time.time()
    linhas = db.execute(
        "SELECT * FROM tarefas WHERE COALESCE(origem, 'humano') <> 'cron' "
        "ORDER BY COALESCE(terminado_em, iniciado_em) DESC LIMIT 30"
    ).fetchall()
    # automações: só as últimas, e em lista própria
    linhas += db.execute(
        "SELECT * FROM tarefas WHERE origem = 'cron' "
        "ORDER BY COALESCE(terminado_em, iniciado_em) DESC LIMIT 6"
    ).fetchall()

    saida = []
    for r in linhas:
        t = dict(r)
        # Sessão que ficou em "working" e nunca mais deu sinal: não está mais rodando.
        if t["status"] == "working" and (agora - (t["atualizado"] or 0)) > STALE_SECONDS:
            t["status"] = "parada"
        t["duracao"] = round((t.get("terminado_em") or agora) - (t.get("iniciado_em") or agora), 1)
        saida.append(t)
    return saida


def _falas_recentes(limite: int = 12) -> list[dict[str, Any]]:
    db = _db()
    linhas = db.execute(
        "SELECT * FROM falas ORDER BY id DESC LIMIT ?", (limite,)
    ).fetchall()
    return [dict(r) for r in linhas]


# ---------------------------------------------------------------------------
# WebSocket
# ---------------------------------------------------------------------------


async def _broadcast(payload: dict[str, Any]) -> None:
    mortos = []
    texto = json.dumps(payload, ensure_ascii=False)
    for ws in list(_clientes):
        try:
            await ws.send_text(texto)
        except Exception:
            mortos.append(ws)
    for ws in mortos:
        _clientes.discard(ws)


async def _publicar(motivo: str, fala: str | None = None, tipo: str | None = None) -> None:
    await _broadcast(
        {
            "tipo": "estado",
            "motivo": motivo,
            "tarefas": _tarefas(),
            "falas": _falas_recentes(),
            "fala": fala,
            "fala_tipo": tipo,
            "agora": time.time(),
        }
    )


# ---------------------------------------------------------------------------
# Interpretação dos hooks
# ---------------------------------------------------------------------------


def _curto(texto: Any, limite: int = 90) -> str:
    t = " ".join(str(texto or "").split())
    return (t[: limite - 1] + "…") if len(t) > limite else t


def _e_cron(texto: Any, session_id: str = "") -> bool:
    """Turno automático (cron/webhook) em vez de pedido humano.

    O Hermes marca esses turnos com blocos como [IMPORTANT: You are running as a
    scheduled cron job] ou [SILENT]. Tratar igual a uma tarefa do Glauco polui a
    tela: eles rodam dezenas de vezes por dia.
    """
    t = str(texto or "")
    marcas = ("scheduled cron job", "[SILENT]", "suppress delivery",
              "literal ASCII control token", "cron job", "automatically delivered")
    if any(m in t for m in marcas):
        return True
    return session_id.lower().startswith(("cron", "cronjob"))


def _limpar_prompt(texto: Any) -> str:
    """Remove o andaime que o Hermes põe em volta da mensagem.

    Turnos de cron chegam com um bloco [IMPORTANT: You are running as a scheduled
    cron job...] na frente; sem limpar, o cartão mostra o prompt de sistema em vez
    do pedido.
    """
    import re as _re

    t = str(texto or "")
    # blocos entre colchetes no começo (podem ser vários)
    t = _re.sub(r"^\s*\[[^\]]{0,1200}\]\s*", "", t, flags=_re.S)
    t = _re.sub(r"^\s*\[IMPORTANT:.*?\]\s*", "", t, flags=_re.S | _re.I)
    # marcadores internos que vazam para o texto
    for marca in ("[SILENT]", "[IMPORTANT]", "[cron]", "[CRON_FAILURE]", "[CRON_SUCCESS]"):
        t = t.replace(marca, "")
    # frases de instrução do próprio sistema que aparecem no corpo do turno de cron
    instrucoes = (
        "to suppress delivery",
        "literal ascii control token",
        "never translate or rephrase",
        "never combine with content",
        "either report your findings normally",
        "your final response will be automatically delivered",
        "failure: if a delegated child fails",
        "[cron_failure]",
        "recursion:",
        "delegated child",
        "this is a run of an existing",
        "put [",
        "on the first line by itself",
        "never create or update a cron job",
        "because of recurr",
        "cron job because",
        "recurring",
    )
    partes = []
    for frase in t.replace("\n", " ").split(". "):
        if any(ins in frase.lower() for ins in instrucoes):
            continue
        partes.append(frase)
    t = ". ".join(partes)
    t = _re.sub(r'^\s*[\"\'\-–—:;,.]+\s*', "", t)   # sobras de aspas/hífen no começo
    return " ".join(t.split())


def _primeira_linha(texto: Any, limite: int = 220) -> str:
    """Primeira linha útil da resposta.

    Plugins do Hermes injetam lembretes no topo da resposta (por exemplo o aviso de
    tickets pendentes). Isso não é o resultado da tarefa — pular essas linhas.
    """
    ignorar = ("🚨", "⚠️", "📌", "🔔", "tickets pendentes", "demandas em aberto", "lembrete automático")
    for linha in str(texto or "").splitlines():
        linha = linha.strip()
        if not linha:
            continue
        if any(marca in linha.lower() for marca in ignorar):
            continue
        return _curto(linha, limite)
    return ""


def _projeto(payload: dict[str, Any]) -> str:
    cwd = str(payload.get("cwd") or "").rstrip("/")
    nome = os.path.basename(cwd) if cwd else ""
    profile = str(payload.get("profile") or "").strip()
    if nome and profile and profile != "default":
        return f"{nome} · {profile}"
    return nome or profile or "—"


async def _processar_hook(payload: dict[str, Any]) -> dict[str, Any]:
    evento = str(payload.get("hook_event_name") or payload.get("event") or "")
    extra = payload.get("extra") or {}
    session_id = str(payload.get("session_id") or extra.get("session_id") or "")
    task_id = str(extra.get("task_id") or "")

    # Uma sessão pode estar no meio de um turno sem nos mandar o task_id
    # (é o caso do post_tool_call). Nessa hora, o certo é atualizar a tarefa
    # que já está rodando naquela sessão, não abrir uma nova.
    if not task_id and session_id:
        linha = _db().execute(
            "SELECT chave FROM tarefas WHERE session_id = ? AND status = 'working' "
            "ORDER BY atualizado DESC LIMIT 1",
            (session_id,),
        ).fetchone()
        if linha:
            chave = linha["chave"]
        else:
            chave = f"{session_id}:{session_id}"
    else:
        chave = f"{session_id}:{task_id}" if session_id else (task_id or "sessao")

    projeto = _projeto(payload)
    modelo = str(extra.get("model") or "")
    plataforma = str(extra.get("platform") or "")

    if evento in ("pre_llm_call", "pre_api_request"):
        bruto = extra.get("user_message") or ""
        eh_cron = _e_cron(bruto, session_id)
        pedido = _primeira_linha(_limpar_prompt(bruto), 70 if eh_cron else 220)
        # cron que só trouxe instrução de sistema: não vira título
        if eh_cron and pedido.lower().startswith(("importante:", "importante -", "atenção:")):
            pedido = ""
        _upsert(
            chave,
            session_id=session_id,
            titulo=pedido or ("verificação automática" if eh_cron else "tarefa"),
            projeto=projeto,
            status="working",
            modelo=modelo,
            plataforma=plataforma,
            iniciado_em=time.time(),
            terminado_em=None,
            resumo="",
            ultima_acao="iniciou",
            acoes=0,
            origem="cron" if eh_cron else "humano",
        )
        await _publicar("inicio")
        return {"ok": True, "evento": evento, "chave": chave}

    if evento == "post_tool_call":
        alvo = str(payload.get("tool_name") or extra.get("tool_name") or "")
        db = _db()
        linha = db.execute("SELECT acoes FROM tarefas WHERE chave = ?", (chave,)).fetchone()
        acoes = (linha["acoes"] if linha else 0) + 1
        _upsert(chave, projeto=projeto, ultima_acao=alvo, acoes=acoes, status="working")
        await _publicar("acao")
        return {"ok": True, "evento": evento, "chave": chave}

    if evento == "post_llm_call":
        resposta = str(extra.get("assistant_response") or "")
        resumo = _primeira_linha(_limpar_prompt(resposta))
        atual = _upsert(
            chave,
            session_id=session_id,
            projeto=projeto,
            status="done",
            modelo=modelo,
            plataforma=plataforma,
            terminado_em=time.time(),
            resumo=resumo,
            ultima_acao="respondeu",
        )
        titulo = atual.get("titulo") or "tarefa"
        eh_cron = (atual.get("origem") == "cron")

        # Automação não interrompe com voz: roda dezenas de vezes por dia.
        if eh_cron:
            await _publicar("fim_cron")
            return {"ok": True, "evento": evento, "chave": chave, "fala": None}

        fala = f"Tarefa concluída: {_curto(titulo, 60)}."
        db = _db()
        db.execute(
            "INSERT INTO falas (chave, texto, tipo, criado_em) VALUES (?, ?, ?, ?)",
            (chave, fala, "concluido", time.time()),
        )
        db.commit()
        await _publicar("fim", fala=fala, tipo="concluido")
        return {"ok": True, "evento": evento, "chave": chave, "fala": fala}

    if evento in ("on_session_end", "shutdown"):
        db = _db()
        db.execute(
            "UPDATE tarefas SET status = 'encerrada', atualizado = ? "
            "WHERE session_id = ? AND status = 'working'",
            (time.time(), session_id),
        )
        db.commit()
        await _publicar("sessao_encerrada")
        return {"ok": True, "evento": evento}

    # Evento desconhecido: guarda para não perder informação.
    _upsert(chave, projeto=projeto, ultima_acao=evento or "evento")
    await _publicar("outro")
    return {"ok": True, "evento": evento, "ignorado": True}


# ---------------------------------------------------------------------------
# App
# ---------------------------------------------------------------------------


@asynccontextmanager
async def lifespan(_: FastAPI):
    _db()
    FALAS_DIR.mkdir(exist_ok=True)
    yield


app = FastAPI(title="WonBot", lifespan=lifespan)

# ---------------------------------------------------------------------------
# Acesso: só com token. O cookie substitui o token depois do primeiro login.
# ---------------------------------------------------------------------------

# Rotas que existem sem sessão: a própria tela de login, o health e o hook
# (o hook é validado por origem, não por cookie).
ISENTAS = {"/login", "/health", "/sw.js", "/manifest.webmanifest",
           "/static/icon-192.png", "/static/icon-512.png"}
ISENTAS_PREFIXO = ("/static/",)


def _ip(request: Request) -> str:
    encaminhado = request.headers.get("x-forwarded-for") or ""
    return (encaminhado.split(",")[0].strip() or (request.client.host if request.client else ""))


def _de_loopback(request: Request) -> bool:
    host = request.client.host if request.client else ""
    return host in ("127.0.0.1", "::1", "localhost")


PAGINA_LOGIN = """<!doctype html>
<html lang="pt-BR"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>WonBot — acesso</title>
<style>
  :root{--forest:#0f2d28;--mint:#18cb96;--ink:#e8f3f0;--muted:#8aa8a2;--line:rgba(255,255,255,.1)}
  *{box-sizing:border-box}
  body{margin:0;height:100vh;display:flex;align-items:center;justify-content:center;
    background:radial-gradient(1200px 700px at 20% -10%,#17453c,#0f2d28 45%,#081a17);
    color:var(--ink);font:400 15px/1.5 Poppins,system-ui,-apple-system,"Segoe UI",Roboto,sans-serif}
  .card{width:min(380px,90%);background:rgba(255,255,255,.05);border:1px solid var(--line);
    border-radius:18px;padding:28px;text-align:center}
  .olhos{display:flex;gap:18px;justify-content:center;margin-bottom:16px}
  .olho{width:44px;height:44px;border-radius:50%;position:relative;
    background:radial-gradient(circle at 50% 35%,#3affe0,#0f8a63 70%);
    box-shadow:0 0 22px rgba(24,203,150,.45), inset 0 -6px 14px rgba(0,0,0,.35)}
  .olho::after{content:"";position:absolute;inset:11px;border-radius:50%;background:#04241d}
  h1{font-size:17px;margin:0 0 4px}
  p{color:var(--muted);font-size:12.5px;margin:0 0 18px}
  input{width:100%;padding:11px 13px;border-radius:10px;border:1px solid var(--line);
    background:rgba(0,0,0,.25);color:var(--ink);font-size:14px;letter-spacing:.04em}
  input:focus{outline:none;border-color:var(--mint)}
  button{width:100%;margin-top:12px;padding:11px;border-radius:10px;border:0;cursor:pointer;
    background:var(--mint);color:#06302a;font-weight:700;font-size:14px}
  button:hover{filter:brightness(1.08)}
  .erro{color:#ef6a6a;font-size:12px;margin-top:12px;min-height:16px}
</style></head>
<body>
  <form class="card" method="post" action="/login">
    <div class="olhos"><div class="olho"></div><div class="olho"></div></div>
    <h1>WonBot</h1>
    <p>Informe o token de acesso para entrar.</p>
    <input type="password" name="token" placeholder="token" autofocus autocomplete="current-password" required>
    <button type="submit">Entrar</button>
    <div class="erro">__ERRO__</div>
  </form>
</body></html>"""


@app.middleware("http")
async def proteger(request: Request, call_next):
    caminho = request.url.path

    # Sem token configurado, avisa em vez de expor o painel.
    if not auth.configurado():
        if caminho in ISENTAS or caminho.startswith(ISENTAS_PREFIXO):
            return await call_next(request)
        return HTMLResponse(
            "<h1 style='font-family:sans-serif'>WonBot sem token configurado</h1>"
            "<p style='font-family:sans-serif'>Rode <code>python auth.py --gerar</code> no servidor "
            "e reinicie o serviço.</p>",
            status_code=503,
        )

    if caminho in ISENTAS or caminho.startswith(ISENTAS_PREFIXO):
        return await call_next(request)

    # O Hermes fala com /hook por loopback — não passa por cookie.
    if caminho == "/hook" and _de_loopback(request):
        return await call_next(request)

    # Administração local (curl na própria máquina) também não usa cookie.
    if caminho.startswith("/api") and _de_loopback(request):
        return await call_next(request)

    if auth.cookie_valido(request.cookies.get(auth.COOKIE)):
        return await call_next(request)

    # Automação pode se identificar por header, sem depender de cookie.
    if auth.token_valido(request.headers.get("x-wonbot-token", "")):
        return await call_next(request)

    # Token na URL: autentica e já troca por cookie.
    token_url = request.query_params.get("token")
    if token_url and auth.token_valido(token_url):
        resposta = RedirectResponse("/", status_code=303)
        resposta.set_cookie(
            auth.COOKIE, auth.assinatura_cookie(),
            max_age=auth.COOKIE_DIAS * 86400, httponly=True, samesite="lax",
            secure=request.url.scheme == "https", path="/",
        )
        return resposta

    if caminho.startswith("/api") or caminho == "/hook":
        return JSONResponse({"ok": False, "erro": "não autorizado"}, 401)

    return HTMLResponse(PAGINA_LOGIN.replace("__ERRO__", ""), status_code=401)


@app.get("/login")
async def login_form() -> HTMLResponse:
    return HTMLResponse(PAGINA_LOGIN.replace("__ERRO__", ""))


@app.post("/login")
async def login_submit(request: Request, token: str = Form("")) -> HTMLResponse:
    ip = _ip(request)

    if not auth.pode_tentar(ip):
        return HTMLResponse(
            PAGINA_LOGIN.replace("__ERRO__", "Muitas tentativas. Aguarde alguns minutos."),
            status_code=429,
        )

    if not auth.token_valido(token):
        auth.registrar_erro(ip)
        await asyncio.sleep(0.4)  # atraso fixo: encarece a tentativa sem travar o servidor
        return HTMLResponse(PAGINA_LOGIN.replace("__ERRO__", "Token inválido."), status_code=401)

    auth.limpar_tentativas(ip)
    resposta = RedirectResponse("/", status_code=303)
    resposta.set_cookie(
        auth.COOKIE, auth.assinatura_cookie(),
        max_age=auth.COOKIE_DIAS * 86400, httponly=True, samesite="lax",
        secure=request.url.scheme == "https", path="/",
    )
    return resposta


@app.post("/logout")
async def logout() -> RedirectResponse:
    resposta = RedirectResponse("/login", status_code=303)
    resposta.delete_cookie(auth.COOKIE, path="/")
    return resposta


@app.post("/hook")
async def hook(request: Request) -> JSONResponse:
    try:
        payload = await request.json()
    except Exception:
        corpo = (await request.body()).decode("utf-8", "replace")
        return JSONResponse({"ok": False, "erro": "json inválido", "corpo": corpo[:200]}, 400)
    resultado = await _processar_hook(payload if isinstance(payload, dict) else {})
    return JSONResponse(resultado)


@app.post("/evento")
async def evento(request: Request) -> JSONResponse:
    """Evento manual — útil para testar o painel sem o Hermes."""
    try:
        dados = await request.json()
    except Exception:
        dados = {}
    tipo = str(dados.get("tipo") or "concluido")
    titulo = str(dados.get("titulo") or "tarefa de teste")
    projeto = str(dados.get("projeto") or "teste")

    falas = {
        "concluido": f"Tarefa concluída: {_curto(titulo, 60)}.",
        "falhou": f"Atenção: falhou em {_curto(titulo, 60)}.",
        "atencao": f"Preciso de você: {_curto(titulo, 60)}.",
        "saudacao": "Olá. Estou de olho nas tarefas.",
    }
    fala = str(dados.get("fala") or falas.get(tipo, fala_padrao(titulo)))

    db = _db()
    db.execute(
        "INSERT INTO falas (chave, texto, tipo, criado_em) VALUES (?, ?, ?, ?)",
        (f"manual:{time.time()}", fala, tipo, time.time()),
    )
    db.commit()
    await _publicar("manual", fala=fala, tipo=tipo)
    return JSONResponse({"ok": True, "fala": fala, "tipo": tipo})


def fala_padrao(titulo: str) -> str:
    return f"Atualização: {_curto(titulo, 60)}."


@app.get("/api/estado")
async def estado() -> JSONResponse:
    return JSONResponse({"tarefas": _tarefas(), "falas": _falas_recentes()})


# ---------------------------------------------------------------------------
# Tela ociosa: dólar e clima (com cache, sem chave de API)
# ---------------------------------------------------------------------------

_CACHE: dict[str, tuple[float, dict[str, Any]]] = {}
CIDADE = os.environ.get("WONBOT_CIDADE", "Vitória, ES")
LAT = float(os.environ.get("WONBOT_LAT", "-20.3155"))
LON = float(os.environ.get("WONBOT_LON", "-40.3128"))

_WMO = {
    0: "céu limpo", 1: "quase limpo", 2: "poucas nuvens", 3: "nublado",
    45: "névoa", 48: "névoa gelada", 51: "garoa fraca", 53: "garoa", 55: "garoa forte",
    61: "chuva fraca", 63: "chuva", 65: "chuva forte", 66: "chuva congelante", 67: "chuva congelante",
    71: "neve fraca", 73: "neve", 75: "neve forte", 77: "grãos de neve",
    80: "pancadas fracas", 81: "pancadas", 82: "pancadas fortes",
    85: "neve em pancadas", 86: "neve forte em pancadas",
    95: "trovoada", 96: "trovoada com granizo", 99: "trovoada forte com granizo",
}


def _http_json(url: str, timeout: float = 8.0) -> dict[str, Any] | None:
    import json as _json
    from urllib import request as _req

    try:
        with _req.urlopen(
            _req.Request(url, headers={"User-Agent": "WonBot/1.0", "Accept": "application/json"}),
            timeout=timeout,
        ) as resp:
            return _json.loads(resp.read().decode("utf-8", "replace"))
    except Exception:
        return None


def _com_cache(chave: str, ttl: float, produtor) -> dict[str, Any]:
    agora = time.time()
    guardado = _CACHE.get(chave)
    if guardado and (agora - guardado[0]) < ttl:
        return guardado[1]
    valor = produtor()
    if valor and valor.get("ok"):
        _CACHE[chave] = (agora, valor)
        return valor
    # Falhou agora: devolve o último valor bom, se houver.
    return guardado[1] if guardado else (valor or {"ok": False})


def _dolar() -> dict[str, Any]:
    def buscar() -> dict[str, Any]:
        d = _http_json("https://economia.awesomeapi.com.br/json/last/USD-BRL")
        if not d or "USDBRL" not in d:
            return {"ok": False}
        u = d["USDBRL"]
        return {
            "ok": True,
            "valor": float(u.get("bid") or 0),
            "variacao": float(u.get("pctChange") or 0),
            "fonte": "AwesomeAPI",
            "atualizado": u.get("create_date"),
        }

    return _com_cache("dolar", 300, buscar)


def _clima() -> dict[str, Any]:
    def buscar() -> dict[str, Any]:
        url = (
            "https://api.open-meteo.com/v1/forecast"
            f"?latitude={LAT}&longitude={LON}"
            "&current=temperature_2m,weather_code,relative_humidity_2m"
            "&timezone=America%2FSao_Paulo"
        )
        d = _http_json(url)
        if not d or "current" not in d:
            return {"ok": False}
        c = d["current"]
        code = int(c.get("weather_code") or 0)
        return {
            "ok": True,
            "temp": float(c.get("temperature_2m") or 0),
            "descricao": _WMO.get(code, f"código {code}"),
            "umidade": c.get("relative_humidity_2m"),
            "cidade": CIDADE,
            "fonte": "Open-Meteo",
        }

    return _com_cache("clima", 900, buscar)


@app.get("/api/dolar")
async def dolar() -> JSONResponse:
    return JSONResponse(_dolar())


@app.get("/api/clima")
async def clima() -> JSONResponse:
    return JSONResponse(_clima())


@app.post("/api/limpar")
async def limpar(request: Request) -> JSONResponse:
    """Limpa tarefas e falas (útil para testar a tela ociosa)."""
    db = _db()
    db.execute("DELETE FROM tarefas")
    db.execute("DELETE FROM falas")
    db.commit()
    await _publicar("limpeza")
    return JSONResponse({"ok": True})


@app.get("/api/falas")
async def lista_falas() -> JSONResponse:
    arquivos = sorted(p.name for p in FALAS_DIR.glob("*") if p.is_file())
    return JSONResponse({"falas": arquivos})


@app.websocket("/ws")
async def ws(websocket: WebSocket) -> None:
    if auth.configurado() and not auth.cookie_valido(websocket.cookies.get(auth.COOKIE)):
        await websocket.close(code=4401)
        return

    await websocket.accept()
    _clientes.add(websocket)
    try:
        await websocket.send_text(
            json.dumps(
                {"tipo": "estado", "motivo": "conexao", "tarefas": _tarefas(),
                 "falas": _falas_recentes(), "agora": time.time()},
                ensure_ascii=False,
            )
        )
        while True:
            # Mantém a conexão viva; o cliente não precisa mandar nada.
            await asyncio.wait_for(websocket.receive_text(), timeout=60)
    except (WebSocketDisconnect, asyncio.TimeoutError):
        pass
    except Exception:
        pass
    finally:
        _clientes.discard(websocket)


@app.get("/health")
async def health() -> dict[str, Any]:
    return {"ok": True, "ts": datetime.now(timezone.utc).isoformat()}


if STATIC_DIR.exists():
    app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")
if FALAS_DIR.exists():
    app.mount("/falas", StaticFiles(directory=FALAS_DIR), name="falas")


@app.get("/manifest.webmanifest")
async def manifest() -> FileResponse:
    return FileResponse(
        STATIC_DIR / "manifest.webmanifest",
        media_type="application/manifest+json",
        headers={"Cache-Control": "public, max-age=3600"},
    )


@app.get("/sw.js")
async def service_worker() -> FileResponse:
    # no-cache: um service worker velho preso em cache é dor de cabeça garantida
    return FileResponse(
        STATIC_DIR / "sw.js",
        media_type="application/javascript",
        headers={"Cache-Control": "no-cache, must-revalidate", "Service-Worker-Allowed": "/"},
    )


@app.get("/")
async def index() -> FileResponse:
    return FileResponse(STATIC_DIR / "index.html")
