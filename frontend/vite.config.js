import { defineConfig } from 'vite'
import vue from '@vitejs/plugin-vue'
import path from 'node:path'
import { fileURLToPath } from 'node:url'

// 从环境变量读取后端端口，默认 8000
const backendPort = process.env.BACKEND_PORT || 8000
const projectDir = path.dirname(fileURLToPath(import.meta.url))
const nodeModulesDir = path.resolve(projectDir, 'node_modules')

export default defineConfig({
  resolve: {
    alias: [
      // 直接指向入口文件，规避部分环境下解析 bare dayjs 包目录卡住的问题
      { find: /^dayjs$/, replacement: path.join(nodeModulesDir, 'dayjs/dayjs.min.js') },
      { find: /^dayjs\//, replacement: path.join(nodeModulesDir, 'dayjs') + '/' },
    ],
  },
  plugins: [vue()],
  build: {
    reportCompressedSize: false,
    rollupOptions: {
      maxParallelFileOps: 1,
    },
  },
  server: {
    host: '0.0.0.0',
    proxy: {
      '/api': {
        target: `http://127.0.0.1:${backendPort}`,
        changeOrigin: true,
      },
    },
  },
})
