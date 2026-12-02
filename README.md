# 🐴 WonBot

Um painel que fica aberto numa tela e mostra **o que o seu agente está fazendo agora** —
e quando cada tarefa termina, um robô na tela **fala**.

Feito para quem vive com cinco abas abertas e perde o fio de qual tarefa acabou,
qual falhou e qual ainda está rodando.

![WonBot no desktop](docs/desktop.png)

> Sem nada rodando, a tela vira relógio: hora, dólar e clima.
> Quando uma tarefa termina, o mascote anuncia.

---

## O que ele faz

- **Acompanha as tarefas em tempo real** — título, projeto, tempo decorrido, quantas
  ferramentas já rodaram e qual foi a última.
- **Fala quando termina** — voz sintetizada em pt-BR (Web Speech API), sem serviço externo.
- **Separa automação de trabalho** — crons entram numa seção própria, sem interromper com voz.
- **Tela ociosa útil** — relógio, cotação do dólar e clima, com cache.
- **Mascote com vida própria** — pisca, olha para os lados, respira, em intervalos irregulares.
- **PWA instalável** — vira app no Android e no desktop, abre em tela cheia.
- **Não deixa a tela apagar** — Screen Wake Lock, renovado ao voltar para a aba.
- **Avisa por notificação** — quando a tarefa acaba e a aba não está à vista.
- **Protegido por token** — o servidor guarda só o SHA-256; ninguém entra sem credencial.

| Celular | Desktop |
|---|---|
| ![mobile](docs/mobile.png) | ![desktop](docs/desktop.png) |

---

## Como funciona

```
Hermes Agent
   └── hooks.outbound (config.yaml)  ──POST /hook──►
                                                       │
   WonBot (FastAPI + SQLite, 1 processo) ──────────────┤
     · guarda as tarefas                              │
     · publica por WebSocket                          ▼
     · fala no navegador                        Tela aberta
```

O Hermes dispara quatro eventos de ciclo de vida, e cada um vira uma transição:

| Evento | O que acontece |
|---|---|
| `pre_llm_call` | cria a tarefa com o pedido do usuário, marca como rodando |
| `post_tool_call` | atualiza a última ferramenta e o contador de ações |
| `post_llm_call` | marca como concluída, guarda o resumo e **fala** |
| `on_session_end` | encerra o que ficou pendente daquela sessão |

---

## Instalação

Requisitos: **Python 3.11+** e um [Hermes Agent](https://hermes-agent.nousresearch.com/docs) instalado.

```bash
# 1. código
git clone https://github.com/wonecosystem/wonbot.git
cd wonbot

# 2. ambiente
python3 -m venv .venv
. .venv/bin/activate
pip install -r requirements.txt

# 3. token de acesso — guarde o que aparecer, ele só existe uma vez
cd backend && ../.venv/bin/python auth.py --gerar && cd ..

# 4. subir
cd backend && ../.venv/bin/uvicorn app:app --host 127.0.0.1 --port 8090
```

Abra `http://127.0.0.1:8090` e informe o token.

### Ligar no Hermes

No `~/.hermes/config.yaml`:

```yaml
hooks:
  outbound:
    - name: wonbot
      url: http://127.0.0.1:8090/hook
      events:
        - pre_llm_call
        - post_llm_call
        - post_tool_call
        - on_session_end
      timeout: 5
```

Confira com `hermes hooks list`. Vale para processos do Hermes iniciados **depois** da mudança.

O `/hook` só aceita requisição **de loopback** — a internet não alcança essa rota.

### Rodar como serviço

```bash
sudo cp deploy/wonbot.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now wonbot
```

O unit de exemplo assume `/opt/wonbot` — ajuste `WorkingDirectory` e `ExecStart` para
onde você clonou.

---

## Configuração

| Variável | Padrão | Para que serve |
|---|---|---|
| `WONBOT_CIDADE` | `Vitória, ES` | nome que aparece no cartão de clima |
| `WONBOT_LAT` / `WONBOT_LON` | `-20.3155` / `-40.3128` | coordenadas do clima |
| `WONBOT_DB` | `backend/wonbot.db` | caminho do SQLite |
| `WONBOT_STALE` | `1800` | segundos sem sinal para marcar a tarefa como "parada" |
| `WONBOT_AUTH` | `backend/auth.json` | onde fica o hash do token |

---

## Proteção por token

- O servidor guarda **apenas o SHA-256** do token (`auth.json`, modo 600).
- O navegador recebe um **cookie HttpOnly** derivado do hash — o token não trafega.
- `?token=...` autentica e já troca por cookie, ótimo para abrir de outra máquina.
- 8 tentativas por IP em 5 minutos, com atraso no erro.
- `/api/*` exige cookie (ou chamada de loopback, ou header `X-Wonbot-Token`).

```bash
cd backend
../.venv/bin/python auth.py --gerar     # novo token, derruba todas as sessões
../.venv/bin/python auth.py --revogar   # tranca tudo
../.venv/bin/python auth.py --status
```

---

## PWA no celular

Depois de aberto no Chrome (Android):

1. Toque em **📲 Instalar app** no topo, ou use **⋮ → Adicionar à tela inicial**.
2. Abre em tela cheia, com ícone próprio.

O service worker guarda só o shell e os ícones. `/api`, `/hook` e `/ws` **nunca** entram no cache.

---


## Notificações

O painel também avisa por notificação do sistema, além da voz.

- Botão **🔔 Avisar** no cabeçalho pede a permissão (o navegador exige um gesto seu).
- O aviso sai **só quando a aba não está à vista** — na tela, o robô já fala; duas coisas
  ao mesmo tempo só atrapalham.
- Usa `tag: "wonbot-tarefa"`: o aviso novo **substitui** o anterior em vez de empilhar
  dez notificações numa sessão longa.
- Clicar no aviso traz a janela do painel para a frente (`notificationclick` no service worker).

**Limite honesto:** é notificação *local*. Funciona com o app aberto, minimizado ou em
outra aba. Com o app **fechado**, só com *Web Push* de verdade — o que exige chaves VAPID
no servidor e um backend de assinaturas. Dá para fazer, mas é outro projeto.

## Personalizando

| O que | Onde |
|---|---|
| Tamanho do mascote | botões **P · M · G · GG** no cabeçalho (fica no `localStorage`) |
| Cores | variáveis CSS no topo de `backend/static/index.html` |
| Frequência da gesticulação | `agendarGesticulacao()` em `index.html` (hoje 3–20 s) |
| Falas | `_processar_hook()` em `app.py`, variável `fala` |
| Voz | `falar()` em `index.html` (`rate`, `pitch`) |

### Áudios gravados em vez de TTS

Coloque os arquivos em `backend/falas/` (`concluido.mp3`, `falhou.mp3`, `saudacao.mp3`).
O serviço lista em `GET /api/falas` — gancho pronto no backend.

---

## Endpoints

| Método | Rota | O que faz |
|---|---|---|
| POST | `/hook` | recebe os eventos do Hermes (só loopback) |
| POST | `/evento` | evento manual, para testar: `{"tipo":"concluido","titulo":"..."}` |
| POST | `/api/limpar` | apaga tarefas e falas |
| GET | `/api/estado` | tarefas e falas em JSON |
| GET | `/api/dolar` · `/api/clima` | tela ociosa (cache de 5 e 15 min) |
| GET | `/health` | saúde do serviço |
| WS | `/ws` | fluxo de atualizações |

Teste sem o Hermes:

```bash
curl -X POST localhost:8090/evento \
  -H 'Content-Type: application/json' \
  -d '{"tipo":"concluido","titulo":"teste do painel"}'
```

---

## Detalhes que deram trabalho

- **O navegador não toca áudio sozinho.** É preciso um clique em "Ativar voz" — depois
  disso ele fala à vontade naquela sessão.
- **Títulos de cron vêm poluídos.** O Hermes coloca blocos `[IMPORTANT: ...]`,
  `[SILENT]`, `[CRON_FAILURE]` na frente do prompt. O backend limpa antes de exibir.
- **`min-width: auto` em grid/flex quebra tudo no celular.** A coluna de texto não encolhe,
  a página estoura, a viewport expande e as media queries de celular nem disparam.
  A correção é `minmax(0,1fr)` e `min-width:0` nos pontos certos.
- **`sw.js` preso em cache** é dor de cabeça garantida — vai com `Cache-Control: no-cache`.

O guia técnico completo, com as medições e decisões de projeto, está em
[docs/GUIA-TECNICO.md](docs/GUIA-TECNICO.md).

---

## Licença

**MIT.** Use, copie, modifique, venda, faça o que quiser.
Não precisa pedir, não precisa citar — mas se citar, eu fico feliz. 🙂

Veja [LICENSE](LICENSE).
