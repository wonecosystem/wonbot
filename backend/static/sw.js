/* WonBot — service worker
 *
 * Estratégia:
 *   · shell (a página) em cache, para abrir mesmo com rede ruim;
 *   · /api/*, /hook e /ws NUNCA em cache — são dados vivos;
 *   · navegação: rede primeiro, cache como rede de segurança.
 */
const VERSAO = "wonbot-v1";
const SHELL = ["/", "/static/icon-192.png", "/static/icon-512.png", "/manifest.webmanifest"];

self.addEventListener("install", (evento) => {
  evento.waitUntil(
    caches.open(VERSAO).then((c) => c.addAll(SHELL)).then(() => self.skipWaiting())
  );
});

self.addEventListener("activate", (evento) => {
  evento.waitUntil(
    caches.keys()
      .then((chaves) => Promise.all(chaves.filter((k) => k !== VERSAO).map((k) => caches.delete(k))))
      .then(() => self.clients.claim())
  );
});

self.addEventListener("fetch", (evento) => {
  const req = evento.request;
  const url = new URL(req.url);

  // nada de cachear dados vivos nem o WebSocket
  if (url.pathname.startsWith("/api") || url.pathname === "/hook" || url.pathname === "/ws") {
    return;
  }
  if (req.method !== "GET") return;

  // navegação: rede primeiro, cai para o cache se falhar
  if (req.mode === "navigate") {
    evento.respondWith(
      fetch(req)
        .then((resp) => {
          const copia = resp.clone();
          caches.open(VERSAO).then((c) => c.put("/", copia)).catch(() => {});
          return resp;
        })
        .catch(() => caches.match("/"))
    );
    return;
  }

  // estáticos: cache primeiro
  if (url.pathname.startsWith("/static/")) {
    evento.respondWith(
      caches.match(req).then((hit) => hit || fetch(req).then((resp) => {
        caches.open(VERSAO).then((c) => c.put(req, resp.clone())).catch(() => {});
        return resp;
      }))
    );
  }
});

/* Clique no aviso: traz a janela do painel para a frente (ou abre uma). */
self.addEventListener("notificationclick", (evento) => {
  evento.notification.close();
  evento.waitUntil(
    self.clients.matchAll({ type: "window", includeUncontrolled: true }).then((abas) => {
      for (const aba of abas) {
        if (new URL(aba.url).pathname === "/" && "focus" in aba) return aba.focus();
      }
      if (self.clients.openWindow) return self.clients.openWindow("/");
    })
  );
});
