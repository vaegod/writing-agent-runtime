import { defineConfig } from 'vite'
import vue from '@vitejs/plugin-vue'

const backend = 'http://127.0.0.1:8000'

export default defineConfig({
  plugins: [vue()],
  server: {
    host: '127.0.0.1',
    proxy: {
      '/api': {
        target: backend,
        // Keep the browser Host for FastAPI's same-origin check.
        // Vite pipes the response directly, including SSE frames.
        changeOrigin: false,
      },
      '/legacy': backend,
      '^/(workbench\\.(js|css)|free-check\\.js|favicon\\.svg)$': backend,
    },
  },
})
