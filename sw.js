// Minimal service worker, here so the app installs cleanly on Android.
// It caches nothing on purpose: prices (deals.json, history.json) and the page
// itself always come from the network, so nothing old can get stuck on the phone.
self.addEventListener("install", () => self.skipWaiting());
self.addEventListener("activate", (event) => event.waitUntil(self.clients.claim()));
self.addEventListener("fetch", () => {}); // no respondWith: the browser fetches as usual
