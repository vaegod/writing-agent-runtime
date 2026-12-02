# Vue 写作工作台

需要 Node.js 20（至少 20.19）或 22.12 及以上，以及已安装后端依赖的 Python 环境。

从仓库根目录分别启动 API 与 Worker。

```sh
python -m uvicorn agent_runtime.v2.api:app --host 127.0.0.1 --port 8000
python -m agent_runtime.v2.worker
```

在另一个终端启动 Vite。开发地址为 http://127.0.0.1:5173，API 与 SSE 均经同源代理转发到 8000。

```sh
cd frontend
npm ci
npm run dev
```

构建后重启 API。根路径将托管 Vue 产物，旧工作台可从 /legacy/ 访问。若构建目录中没有 index.html，根路径回退至旧工作台。

```sh
npx vue-tsc --noEmit
npm run build
```

