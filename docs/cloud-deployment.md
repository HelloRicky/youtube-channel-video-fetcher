# 云端第一阶段部署

这套部署将界面托管在 Netlify、任务和 VTT 字幕保存在 Supabase、下载工作交给 GitHub Actions。它是一个小批量的个人/内部工具方案；不要把 GitHub Actions 当成无限吞吐量或实时 Worker。

## 1. 配置共享 Supabase 项目

此服务使用项目内隔离的 PostgreSQL schema：界面名称 **YouTube Caption**，SQL identifier 为 `youtube_caption`。不得将这些对象建在 `public`，也不得读取或修改同项目其他产品的数据。

1. 在目标 Supabase 项目启用 **Email（Magic Link）**。
2. 将网站的 Netlify URL 加入 Authentication 的 Site URL 和 Redirect URLs。
3. 在 **Project Settings → API** 的 Exposed schemas 中保留现有 schema，并额外加入 `youtube_caption`；不要使用 `supabase config push` 覆盖共享项目的完整 Auth/API 配置。
4. 安装 Supabase CLI 后，在仓库根目录执行：

   ```bash
   supabase link --project-ref YOUR_PROJECT_REF
   supabase db push
   ```

   这会应用 `supabase/migrations/20260716000000_caption_queue.sql`，仅创建 `youtube_caption` 下的表、函数、RLS policies 和 RPC；同时创建私有 `youtube-caption` bucket。
5. 从 **Project Settings → API** 复制 Project URL 与 publishable key。不要把 `service_role` key 放入浏览器或 `.env`。

## 2. 配置 GitHub Actions Worker

在 GitHub 仓库的 **Settings → Secrets and variables → Actions** 中添加：

| Secret | 值 |
| --- | --- |
| `SUPABASE_URL` | Supabase Project URL |
| `SUPABASE_SERVICE_ROLE_KEY` | Supabase service-role key |

`.github/workflows/caption-worker.yml` 仅在 Netlify 收到用户操作后，通过 `workflow_dispatch` 传入一个明确的 `job_id` 启动。它不会定时运行，以避免无任务时的重复通知与不必要的 Actions 消耗。

Worker 全仓库只有一个 concurrency group，会在数据库中原子认领任务项；中断超过 45 分钟的项目可被安全重试。默认单个 GitHub job 限制为 30 分钟，所以建议每次下载 1–3 个视频，最多 100 个。

## 3. 配置 Netlify

在 Netlify 导入这个 GitHub 仓库。`netlify.toml` 会执行 `npm run build` 并发布 `dist/`。

在 **Site configuration → Environment variables** 中设置：

| Variable | 位置 | 说明 |
| --- | --- | --- |
| `VITE_SUPABASE_URL` | Build | Supabase Project URL |
| `VITE_SUPABASE_PUBLISHABLE_KEY` | Build | 可公开的 publishable key |
| `SUPABASE_URL` | Functions | Supabase Project URL |
| `SUPABASE_PUBLISHABLE_KEY` | Functions | publishable key |
| `GITHUB_TOKEN` | Functions | GitHub fine-grained PAT；仅授予此仓库 Actions 的读写权限 |
| `GITHUB_REPOSITORY` | Functions | `OWNER/REPOSITORY`，例如 `HelloRicky/youtube-channel-video-fetcher` |

不要设置 `SUPABASE_SERVICE_ROLE_KEY` 到 Netlify，也不要用 `VITE_` 前缀暴露任何 GitHub token 或 service-role key。前端使用 RLS；GitHub Worker 才拥有写入所有队列和上传私有文件的权限。

## 4. 本地检查

```bash
cp .env.example .env
# 只填写 VITE_SUPABASE_URL 与 VITE_SUPABASE_PUBLISHABLE_KEY
npm install
npm run dev
```

打开 Vite 输出的地址后，用邮箱登录。首次粘贴频道 URL 后点击「导入频道」；Worker 完成后视频会出现。点击「下载下一批字幕」会把高级设置中的数量（默认 3）写入 job，再启动 GitHub Worker。

## 运行边界

- VTT 保存在私有 Storage bucket，路径以 user ID 开头，并由 Storage RLS policy 保护。
- 前端仅可读取本人 `channels`、`videos`、`jobs`、`caption_tracks` 和 `job_logs`。
- 界面会通过 Netlify Function 主动触发指定的 Worker job；未触发的 queued job 可在 GitHub Actions 页面手动运行或由未来的常驻 Worker 接管。
- 使用 yt-dlp 下载字幕前，请确保你有处理相关频道与内容的权限，并遵守 YouTube 条款和适用的版权规则。
