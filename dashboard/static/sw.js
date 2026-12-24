// Service worker do painel: mostra as notificações e a tela de "PC desligado".
//
// Não guarda a página em cache de propósito. Uma cópia antiga do painel falando
// com um JARVIS atualizado é um defeito difícil de enxergar, e sem o PC ligado
// não há nada útil para mostrar mesmo.

const OFFLINE = `<!DOCTYPE html><html lang="pt-BR"><head><meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<meta name="theme-color" content="#07090f"><title>JARVIS</title><style>
body{background:#07090f;color:#dde3ed;font-family:-apple-system,'Segoe UI',sans-serif;height:100vh;margin:0;
display:flex;flex-direction:column;align-items:center;justify-content:center;text-align:center;padding:24px;box-sizing:border-box}
p{color:#8f9bb0;font-size:15px;line-height:1.5;max-width:320px}
button{margin-top:12px;padding:14px 22px;border:0;border-radius:12px;background:#6366f1;color:#fff;font-size:15px}
</style></head><body><h2>Não achei o JARVIS</h2>
<p>Veja se o PC está ligado, com o JARVIS aberto, e se o Tailscale está ligado no celular.</p>
<button onclick="location.reload()">Tentar de novo</button>
<script>setTimeout(() => location.reload(), 10000)</script></body></html>`;

const offline = () => new Response(OFFLINE, { headers: { 'Content-Type': 'text/html; charset=utf-8' } });

self.addEventListener('install', () => self.skipWaiting());
self.addEventListener('activate', (e) => e.waitUntil(self.clients.claim()));

self.addEventListener('fetch', (e) => {
  if (e.request.mode !== 'navigate') return;
  // 502 é o Tailscale respondendo por um JARVIS que não está aberto.
  e.respondWith(fetch(e.request).then((r) => (r.status === 502 ? offline() : r), offline));
});

self.addEventListener('push', (e) => {
  let msg = {};
  try { msg = e.data.json(); } catch {}
  e.waitUntil(self.registration.showNotification(msg.title || 'JARVIS', {
    body: msg.body || '',
    icon: '/icon-192.png',
    lang: 'pt-BR',
  }));
});

self.addEventListener('notificationclick', (e) => {
  e.notification.close();
  e.waitUntil((async () => {
    const open = await self.clients.matchAll({ type: 'window', includeUncontrolled: true });
    return open.length ? open[0].focus() : self.clients.openWindow('/');
  })());
});
