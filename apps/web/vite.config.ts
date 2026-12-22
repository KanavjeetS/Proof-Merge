import react from '@vitejs/plugin-react';
import { defineConfig } from 'vite';

const API = 'http://127.0.0.1:8787';

// The same policy services/api/app.py sends, so `vite preview` fails the way production would.
const CSP =
  "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; connect-src 'self'; " +
  "object-src 'none'; base-uri 'none'; form-action 'self'; frame-ancestors 'none'";

export default defineConfig({
  plugins: [react()],
  preview: { headers: { 'content-security-policy': CSP } },
  server: {
    host: '127.0.0.1',
    proxy: {
      '/v1': {
        target: API,
        configure: (proxy) => {
          // The API accepts changes only from its own origin. Translate this dev server's origin, no other.
          proxy.on('proxyReq', (outgoing, incoming) => {
            if (incoming.headers.origin === `http://${incoming.headers.host}`) outgoing.setHeader('origin', API);
          });
        },
      },
    },
  },
  // The API sends default-src 'self': fonts must be files, never data: URLs.
  build: { assetsInlineLimit: 0, modulePreload: { polyfill: false } },
});
