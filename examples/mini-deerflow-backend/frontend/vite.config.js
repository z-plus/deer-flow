import { defineConfig, loadEnv } from 'vite'
import vue from '@vitejs/plugin-vue'

// 浏览器只访问同源 /api，由 Vite 转发到 Gateway，避免跨域配置。
export default defineConfig(({ mode }) => {
  const env = loadEnv(mode, process.cwd(), '')
  return {
    plugins: [vue()],
    server: {
      port: 5173,
      proxy: { '/api': { target: env.GATEWAY_URL || 'http://127.0.0.1:8001', changeOrigin: true } },
    },
  }
})
