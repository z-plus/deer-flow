import { defineConfig, loadEnv } from 'vite'
import vue from '@vitejs/plugin-vue'

// 浏览器只访问同源 /api，由 Vite 转发到 Gateway，避免跨域配置。
export default defineConfig(({ mode }) => {
  const env = loadEnv(mode, process.cwd(), '')
  return {
    plugins: [vue()],
    server: {
      port: 5173,
      // 保留浏览器 Host，让 Gateway 的 Origin/Host 同源校验能看到真实入口。
      // 不能靠重写 Origin 使跨站请求“通过”；只转发到指定的后端连接地址。
      proxy: { '/api': { target: env.GATEWAY_URL || 'http://127.0.0.1:8001', changeOrigin: false } },
    },
  }
})
