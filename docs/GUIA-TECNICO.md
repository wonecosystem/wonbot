# WonBot — painel de status das tarefas do Hermes

Uma tela para deixar aberta: mostra o que o agente está fazendo agora, o que terminou,
e quando termina **um robô fala**. Quando não há nada rodando, a tela vira relógio com
dólar e clima.

![tela](docs/tela.png)

## Por que existe

Quem trabalha com várias abas abertas perde o fio de qual tarefa terminou, qual falhou
e qual ainda está rodando. O WonBot resolve isso com uma tela passiva: não precisa
clicar em nada, ele avisa.

## Como funciona

```
Hermes Agent
   └── hooks.outbound (config.yaml)  ──POST /hook──►
                                                       │
   WonBot (FastAPI, porta 8090) ───────────────────────┤
     · guarda tarefas em SQLite                        │
     · publica por WebSocket                           │
     · fala no navegador (Web Speech API)              ▼
                                                    Tela aberta
```

O Hermes dispara quatro eventos de ciclo de vida:

| Evento           | O que o painel faz                                        |
|------------------|-----------------------------------------------------------|
| `pre_llm_call`   | cria a tarefa com o pedido do usuário e marca "rodando"   |
| `post_tool_call` | atualiza a última ação e o contador de ações              |
| `post_llm_call`  | marca "concluída", guarda o resumo e **fala**             |
| `on_session_end` | encerra o que ficou pendente daquela sessão               |

## Instalação

```bash
cd /root/wonbot
python3 -m venv .venv
. .venv/bin/activate
pip install fastapi "uvicorn[standard]"

# serviço permanente (não é cron)
systemctl enable --now wonbot
curl http://127.0.0.1:8090/health
```

No `~/.hermes/config.yaml`:

```yaml
hooks:
  outbound:
    - name: wonbot
      url: http://127.0.0.1:8090/hook
      events: [pre_llm_call, post_llm_call, post_tool_call, on_session_end]
      timeout: 5
```

Conferir com `hermes hooks list`. O hook vale para processos do Hermes iniciados
depois da alteração.

## Configuração (variáveis de ambiente)

| Variável        | Default        | Para que serve                        |
|-----------------|----------------|---------------------------------------|
| `WONBOT_CIDADE` | `Vitória, ES`  | nome que aparece no cartão de clima   |
| `WONBOT_LAT`    | `-20.3155`     | latitude do clima                     |
| `WONBOT_LON`    | `-40.3128`     | longitude do clima                    |
| `WONBOT_DB`     | `backend/wonbot.db` | caminho do SQLite                |
| `WONBOT_STALE`  | `1800`         | segundos sem sinal para marcar "parada" |

Ajuste em `/etc/systemd/system/wonbot.service` e rode `systemctl restart wonbot`.

## Voz

O navegador fala pela Web Speech API, em pt-BR, com pitch grave. **É preciso clicar
uma vez em "Ativar voz"** — navegador nenhum libera áudio sem uma interação.

Para usar gravações próprias em vez da voz sintética, coloque os arquivos em
`backend/falas/` (`concluido.mp3`, `falhou.mp3`, `saudacao.mp3`). O serviço lista em
`GET /api/falas` e o painel usa o arquivo antes de cair no TTS.

## Endpoints

| Método | Rota          | Para que serve                                    |
|--------|---------------|---------------------------------------------------|
| POST   | `/hook`       | recebe os eventos do Hermes (é o que o config usa) |
| POST   | `/evento`     | evento manual, para testar: `{"tipo":"concluido","titulo":"..."}` |
| POST   | `/api/limpar` | apaga tarefas e falas (volta para a tela ociosa)  |
| GET    | `/api/estado` | tarefas e falas em JSON                           |
| GET    | `/api/dolar`  | cotação (cache de 5 min)                          |
| GET    | `/api/clima`  | clima (cache de 15 min)                           |
| GET    | `/health`     | saúde e clientes conectados                       |
| WS     | `/ws`         | fluxo de atualizações                             |

Teste rápido, sem o Hermes:

```bash
curl -X POST localhost:8090/evento -H 'Content-Type: application/json' \
  -d '{"tipo":"concluido","titulo":"teste do painel"}'
```


## Publicação (produção)

**https://wonbot.woncloud.com.br**

| Peça | Onde |
|---|---|
| Serviço | `wonbot.service` em 38.20.0.89, escutando em `0.0.0.0:8090` |
| Firewall | UFW libera 8090 só para `10.0.0.200` (Traefik) |
| Proxy | Traefik do CT 900 (`gw-stack`): router `wonbot`, certResolver `le` |
| Arquivo | `/etc/traefik/dynamic/routes.yml` (backup `.bak_wonbot_*`) |
| DNS | `wonbot` A → 38.20.0.88 na zona `woncloud.com.br` (Hestia) |
| Certificado | Let's Encrypt, válido até 02/03/2027 |

O WebSocket atravessa o Traefik sem configuração extra (`wss://wonbot.woncloud.com.br/ws`).

Para trocar o domínio: editar a `rule` do router no `routes.yml`, ajustar o DNS
e reiniciar o Traefik. Para reverter tudo: restaurar o `.bak_wonbot_*` e remover
o serviço.

## Limpeza de prompt de cron

Turnos de cron chegam com um bloco `[IMPORTANT: You are running as a scheduled cron job…]`
na frente do pedido. O painel remove esse andaime antes de montar o título, senão o
cartão mostra o prompt de sistema em vez da tarefa.


## Comportamento quando ocioso

Os olhos não ficam parados: a cada 3 a 20 segundos (intervalo irregular, de propósito)
acontece uma micro-ação —

| Ação | Probabilidade | O que se vê |
|---|---|---|
| piscada simples | 42% | fechamento rápido, 170 ms |
| piscada dupla | 20% | duas piscadas em sequência |
| olhar para o lado | 24% | a pupila desliza para esquerda, direita, cima ou baixo |
| olhar em volta | 14% | varre esquerda → direita → cima, como quem confere se há algo |

Além disso há uma respiração contínua (`respirar-olho`): o brilho do olho pulsa
lentamente a cada 5,6 s, sem chamar atenção.

Tudo para enquanto o mascote está falando — nesse momento o olhar fica reto e
a boca anima. Ao terminar, a gesticulação volta sozinha.

## Tarefas x Automações

Turnos de cron rodam dezenas de vezes por dia. Eles entram numa seção separada
("Automações"), em cartões menores e esmaecidos, **sem gerar fala** — senão o
mascote passaria o dia anunciando verificações de SLA. O título também passa por
limpeza para tirar o andaime que o Hermes põe na frente (`[IMPORTANT: You are
running as a scheduled cron job…]`, `[SILENT]`).


## Layout da tela

```
┌──────────────────────────────────────────────┬──────────────────┐
│  mascote (sempre no topo)                     │  Últimas falas   │
│  ─────────────────────────                    │  Recentes        │
│  · com tarefa rodando → cartões "Em andamento"│  Automações      │
│  · sem nada rodando   → relógio + dólar/clima │                  │
└──────────────────────────────────────────────┴──────────────────┘
```

O relógio só sai da tela quando existe tarefa **em andamento**. Tarefas concluídas
e automações vivem na coluna da direita, em cartões compactos — assim a tela de
descanso fica sempre à vista, que é o estado normal ao longo do dia.


## Tamanho do mascote

No cabeçalho há um seletor **robô P · M · G · GG** que escala o mascote inteiro
(olhos, card, antena, nome). A escolha fica gravada em `localStorage`, então a tela
abre do jeito que você deixou. No celular o tamanho é limitado por `clamp()` para o
GG não estourar a largura.

## Responsividade

| Largura | Layout |
|---|---|
| > 1100 px | duas colunas: palco + lateral de 380 px |
| 900–1100 px | duas colunas com lateral de 320 px |
| ≤ 900 px | uma coluna: mascote e relógio, depois as listas; página rola |
| ≤ 600 px | cartões de dólar e clima empilhados, tipos menores, chips em duas linhas |
| altura < 700 px | olhos e relógio reduzem e o balão sai de cena |

O corpo deixa de travar a rolagem (`overflow:hidden`) abaixo de 900 px, senão o
conteúdo alto ficaria cortado no celular.


## Acesso protegido por token

O painel não é público. O servidor guarda apenas o **SHA-256** do token
(`backend/auth.json`, permissão 600); o token em claro existe uma única vez,
entregue ao dono, e fica em `/root/wonbot/TOKEN.txt` (600).

### Como entrar

    https://wonbot.woncloud.com.br/?token=<TOKEN>

Isso autentica e troca o token por um **cookie HttpOnly** de 30 dias — nas próximas
aberturas o painel entra direto, e o token para de aparecer na URL. Também há
formulário em `/login` para digitar o token à mão.

### O que fica protegido

| Rota | Regra |
|---|---|
| `/` e a tela toda | exige cookie |
| `/api/*` | exige cookie (401 em JSON) |
| `/ws` (WebSocket) | exige cookie, senão fecha com 4401 |
| `/hook` | aceita **apenas de loopback** (é o Hermes chamando) |
| `/health` | público, e devolve só `{"ok":true}` |

### Gerir o token

```bash
cd /root/wonbot/backend
../.venv/bin/python auth.py --gerar     # cria novo token e invalida o anterior
../.venv/bin/python auth.py --revogar   # fecha tudo; ninguém entra até gerar outro
../.venv/bin/python auth.py --status    # configurado / sem token
systemctl restart wonbot                # aplica
```

Como o cookie é derivado do hash, **gerar um token novo derruba todas as sessões**.

### Anti força bruta

8 tentativas por IP em 5 minutos; a partir disso responde 429. Token errado tem
atraso de 0,4 s, o que encarece a varredura sem travar o servidor.

Sem token configurado, o painel responde **503** com instrução — nunca abre.


## Detalhe do card do mascote

O conteúdo é centralizado nos dois eixos e o card respira: `padding` de 28 px no
topo, 30 px nas laterais e 26 px na base (escala junto com o tamanho escolhido).
A antena saiu do fluxo (`position:absolute`) para não empurrar os olhos para baixo
— sem isso, o miolo ficava desequilibrado: 65 px de folga em cima contra 23 px embaixo.
Medido agora: 35 px no topo e 27 px na base.


## Armadilha de responsividade que já mordeu

Sintoma: abaixo de 600 px o layout travava em **644 px** e nenhuma media query de
celular aplicava. Medi `innerWidth` = 660 numa viewport de 390.

Duas causas somadas:

1. **Itens de grid/flex têm `min-width:auto`** — a coluna de texto do cartão e o
   bloco de chips se recusavam a encolher abaixo do conteúdo, mesmo com
   `text-overflow: ellipsis`. Correção: `minmax(0,1fr)` nas colunas de grade e
   `min-width:0` em `.wrap`, `.painel`, `aside`, `.aside-rolagem`, `.palco` e nos
   filhos dos cartões.
2. **O header estourava para 650 px** (chips + seletor de tamanho + botão de voz).
   Ele quebrava só abaixo de 600 px — mas com a viewport expandida para 660, a
   media query de 600 nunca disparava. Círculo vicioso. Correção: a quebra do
   cabeçalho passou a valer a partir de **900 px**, com `.chips{min-width:0}`.

Como conferir depois de mexer: `document.documentElement.scrollWidth` tem que ser
igual a `clientWidth` em todas as larguras. Testado de 320 a 1440 px, todas iguais.


## PWA (instalar no celular)

O painel é um PWA completo:

| Peça | Caminho |
|---|---|
| manifest | `backend/static/manifest.webmanifest` (servido em `/manifest.webmanifest`) |
| ícones | `backend/static/icon-192.png` e `icon-512.png` (gerados com Pillow) |
| service worker | `backend/static/sw.js` (servido em `/sw.js`, escopo `/`) |
| registro | no fim do script do `index.html` |

Cache: o shell (`/`) e os ícones ficam em cache (`wonbot-v1`); **nada de `/api`, `/hook` ou `/ws`**
entra no cache. Navegação é rede-primeiro com o cache como rede de segurança.

`manifest.webmanifest`, `sw.js` e os ícones são isentos de token — são assets públicos
e precisam ser buscáveis durante a instalação. O painel em si continua exigindo cookie.

### Instalar no Android

1. Abrir `https://wonbot.woncloud.com.br/?token=...` no Chrome.
2. Menu **⋮** → **Adicionar à tela inicial** (ou **Instalar aplicativo**).
3. Se aparecer o botão **📲 Instalar app** no topo da página, pode tocar nele — é a
   mesma coisa, sem procurar no menu.

Depois de instalado, abre em tela cheia (sem barra de endereço), com ícone próprio.
O cookie de 30 dias mantém a sessão; se expirar, ele volta para a tela de token.

Verificado com o próprio Chrome (`Page.getAppManifest` e `Page.getInstallabilityErrors`):
manifest sem erros e **nenhum impedimento de instalação**.


## Tela sempre ligada (Wake Lock)

O painel pede `navigator.wakeLock.request("screen")` no primeiro toque na página e
renova o pedido em `visibilitychange` (o lock é liberado quando a aba perde o foco).
A API exige gesto do usuário — por isso o pedido mora no `pointerdown`.

Testado: `'wakeLock' in navigator` verdadeiro e a requisição devolve um lock ativo.
Sem suporte (Firefox antigo, Safari), o código desiste em silêncio: a tela apaga como
sempre, nada quebra.

Quando o app roda instalado (`display-mode: standalone`), o botão "Instalar app" é
escondido — não faz sentido oferecer o que já está feito.

## O que é provado e o que não é

Provado: os eventos do Hermes chegam (testado com um turno real), o estado muda de
"rodando" para "concluída", o resumo aparece, a tela ociosa carrega dólar e clima, e
o serviço sobe limpo pelo systemd.

Não provado: o áudio em si — o navegador usado nos testes é headless, sem saída de
som. A chamada ao `speechSynthesis` acontece; ouvir depende de abrir a tela num
navegador real com som.

## Próximos passos naturais

- Publicar num subdomínio com HTTPS, para abrir de outra máquina.
- Áudios gravados por tipo de evento.
- Filtro por perfil, para separar tarefas de setores diferentes.
