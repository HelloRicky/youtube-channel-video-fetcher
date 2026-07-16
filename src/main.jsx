import { useCallback, useEffect, useMemo, useState } from 'react'
import { createClient } from '@supabase/supabase-js'
import { createRoot } from 'react-dom/client'
import './styles.css'

const supabaseUrl = import.meta.env.VITE_SUPABASE_URL
const supabaseKey = import.meta.env.VITE_SUPABASE_PUBLISHABLE_KEY
const supabase = supabaseUrl && supabaseKey ? createClient(supabaseUrl, supabaseKey, { db: { schema: 'youtube_caption' } }) : null

const defaults = { languages: 'en', limit: 3, request_delay: 2, retry_failed: false }

function channelLabel(url) {
  try {
    return new URL(url).pathname.replace(/^\/@/, '@') || url
  } catch {
    return url
  }
}

function countsFor(videos) {
  return videos.reduce((counts, video) => ({ ...counts, [video.caption_status]: counts[video.caption_status] + 1 }), {
    pending: 0, processing: 0, complete: 0, no_captions: 0, failed: 0,
  })
}

function App() {
  const [session, setSession] = useState(null)
  const [email, setEmail] = useState('')
  const [authMessage, setAuthMessage] = useState('')
  const [channels, setChannels] = useState([])
  const [channel, setChannel] = useState(null)
  const [channelUrl, setChannelUrl] = useState('')
  const [videos, setVideos] = useState([])
  const [tracks, setTracks] = useState([])
  const [jobs, setJobs] = useState([])
  const [logs, setLogs] = useState([])
  const [settings, setSettings] = useState(defaults)
  const [notice, setNotice] = useState('选择频道，或输入新的频道地址。')
  const [busy, setBusy] = useState(false)

  const loadChannels = useCallback(async () => {
    const { data, error } = await supabase.from('channels').select('*').order('created_at', { ascending: false })
    if (error) throw error
    setChannels(data)
    setChannel((current) => current && data.find((item) => item.id === current.id) ? data.find((item) => item.id === current.id) : data[0] ?? null)
  }, [])

  const loadChannelData = useCallback(async (channelId) => {
    if (!channelId) {
      setVideos([]); setTracks([]); setJobs([]); setLogs([])
      return
    }
    const [videosResult, jobsResult, tracksResult] = await Promise.all([
      supabase.from('videos').select('*').eq('channel_id', channelId).order('published_at', { ascending: false, nullsFirst: false }),
      supabase.from('jobs').select('*').eq('channel_id', channelId).order('created_at', { ascending: false }).limit(10),
      supabase.from('caption_tracks').select('*, videos!inner(channel_id, title, youtube_url, youtube_video_id)').eq('videos.channel_id', channelId).order('created_at', { ascending: false }).limit(30),
    ])
    for (const result of [videosResult, jobsResult, tracksResult]) if (result.error) throw result.error
    setVideos(videosResult.data)
    setJobs(jobsResult.data)
    const signedTracks = await Promise.all(tracksResult.data.map(async (track) => {
      const { data } = await supabase.storage.from('youtube-caption').createSignedUrl(track.storage_path, 60 * 60)
      return { ...track, signedUrl: data?.signedUrl ?? '' }
    }))
    setTracks(signedTracks)
    const latest = jobsResult.data[0]
    if (latest) {
      const { data, error } = await supabase.from('job_logs').select('*').eq('job_id', latest.id).order('created_at', { ascending: false }).limit(50)
      if (error) throw error
      setLogs(data.reverse())
    } else setLogs([])
  }, [])

  useEffect(() => {
    if (!supabase) return undefined
    supabase.auth.getSession().then(({ data }) => setSession(data.session))
    const { data: listener } = supabase.auth.onAuthStateChange((_event, nextSession) => setSession(nextSession))
    return () => listener.subscription.unsubscribe()
  }, [])

  useEffect(() => {
    if (!session) return
    loadChannels().catch((error) => setNotice(error.message))
  }, [session, loadChannels])

  useEffect(() => {
    if (!channel) {
      setVideos([]); setTracks([]); setJobs([]); setLogs([])
      return undefined
    }
    setChannelUrl(channel.youtube_url)
    loadChannelData(channel.id).catch((error) => setNotice(error.message))
    const subscription = supabase.channel(`caption-queue-${channel.id}`)
      .on('postgres_changes', { event: '*', schema: 'youtube_caption' }, () => loadChannelData(channel.id).catch(() => {}))
      .subscribe()
    return () => { supabase.removeChannel(subscription) }
  }, [channel, loadChannelData])

  const summary = useMemo(() => countsFor(videos), [videos])
  const groupedTracks = useMemo(() => Object.values(tracks.reduce((groups, track) => {
    const key = track.video_id
    groups[key] ||= { ...track.videos, tracks: [] }
    groups[key].tracks.push(track)
    return groups
  }, {})), [tracks])

  async function signIn(event) {
    event.preventDefault()
    const { error } = await supabase.auth.signInWithOtp({ email, options: { emailRedirectTo: window.location.origin } })
    setAuthMessage(error ? error.message : '登录链接已发送到你的邮箱。')
  }

  async function ensureChannel() {
    const youtubeUrl = channelUrl.trim()
    if (!youtubeUrl) throw new Error('请输入 YouTube 频道地址。')
    const { data, error } = await supabase.from('channels').upsert({
      user_id: session.user.id, youtube_url, label: channelLabel(youtubeUrl),
    }, { onConflict: 'user_id,youtube_url' }).select().single()
    if (error) throw error
    setChannel(data)
    await loadChannels()
    return data
  }

  async function dispatch(jobId) {
    const { data: { session: latestSession }, error } = await supabase.auth.getSession()
    if (error || !latestSession) throw error ?? new Error('登录已失效，请重新登录。')
    const response = await fetch('/.netlify/functions/dispatch-worker', {
      method: 'POST', headers: { 'Content-Type': 'application/json', Authorization: `Bearer ${latestSession.access_token}` }, body: JSON.stringify({ job_id: jobId }),
    })
    const data = await response.json()
    if (!response.ok) throw new Error(data.error || '无法启动 Worker。')
  }

  async function enqueue(kind) {
    setBusy(true)
    try {
      const activeChannel = await ensureChannel()
      const jobSettings = kind === 'download' ? settings : kind === 'sync' ? { sync_lookback: 50 } : {}
      const { data: jobId, error } = await supabase.rpc('enqueue_caption_job', { p_channel_id: activeChannel.id, p_kind: kind, p_settings: jobSettings })
      if (error) throw error
      await dispatch(jobId)
      setNotice(kind === 'download' ? `已加入 ${settings.limit} 个视频的下载队列。` : '任务已开始，状态会自动更新。')
      await loadChannelData(activeChannel.id)
    } catch (error) {
      setNotice(error.message)
    } finally {
      setBusy(false)
    }
  }

  if (!supabase) return <main className="setup"><h1>Caption Queue</h1><p>请先复制 <code>.env.example</code> 为 <code>.env</code>，并填入 Supabase 项目地址与 publishable key。</p></main>
  if (!session) return <main className="setup"><div className="brand">Caption<span>Queue</span></div><h1>你的云端字幕库。</h1><p>使用邮箱登录后，只能查看和管理你自己的频道与字幕。</p><form onSubmit={signIn}><label>邮箱地址<input type="email" value={email} onChange={(event) => setEmail(event.target.value)} required /></label><button className="primary">发送登录链接</button></form><p className="notice">{authMessage}</p></main>

  return <div className="app">
    <aside>
      <div><div className="brand">Caption<span>Queue</span></div><p className="cloud-status"><i />云端已同步</p></div>
      <label className="side-label">我的频道<select value={channel?.id ?? ''} onChange={(event) => setChannel(channels.find((item) => item.id === event.target.value) ?? null)}><option value="">选择频道</option>{channels.map((item) => <option value={item.id} key={item.id}>{item.label}</option>)}</select></label>
      <button className="quiet" onClick={() => { setChannel(null); setChannelUrl(''); setNotice('粘贴一个频道地址，然后导入频道。') }}>添加频道</button>
      <div className="side-footer"><button className="text-button" onClick={() => supabase.auth.signOut()}>退出登录</button><span>{session.user.email}</span></div>
    </aside>
    <main>
      <header><h1>字幕</h1><span className="run-state">{jobs[0]?.status?.toUpperCase() ?? 'READY'}</span></header>
      <section className="overview">
        <div className="eyebrow">当前频道</div><h2>{channel?.label ?? '添加一个频道'}</h2>
        <input className="channel-url" value={channelUrl} onChange={(event) => setChannelUrl(event.target.value)} placeholder="粘贴 YouTube 频道地址" aria-label="YouTube 频道地址" />
        <div className="stats"><Stat label="全部视频" value={videos.length} /><Stat label="已下载" value={summary.complete} /><Stat label="待下载" value={summary.pending} /><Stat label="失败" value={summary.failed} /></div>
        <div className="actions"><button className="primary" disabled={busy} onClick={() => enqueue('download')}>下载下一批字幕</button><button disabled={busy} onClick={() => enqueue('sync')}>同步新视频</button><button disabled={busy} onClick={() => enqueue('discover')}>导入频道</button></div>
        <p className="notice">{notice}</p>
      </section>
      <section><div className="section-head"><h3>已下载字幕</h3><span>{groupedTracks.length ? `显示最近 ${groupedTracks.length} 个视频` : ''}</span></div><div className="downloads">{groupedTracks.length ? groupedTracks.map((video) => <article className="download-row" key={video.youtube_video_id}><div><a href={video.youtube_url} target="_blank" rel="noreferrer">{video.title}</a><code>{video.youtube_video_id}</code></div><div className="track-links">{video.tracks.map((track) => <a key={track.id} href={track.signedUrl} target="_blank" rel="noreferrer">{track.source} · {track.language}.vtt</a>)}</div></article>) : <p>还没有可打开的字幕文件。</p>}</div></section>
      <section className="advanced"><details><summary>高级设置</summary><div className="settings"><label>字幕语言<input value={settings.languages} onChange={(event) => setSettings({ ...settings, languages: event.target.value })} /></label><label>本轮数量<input type="number" min="1" max="100" value={settings.limit} onChange={(event) => setSettings({ ...settings, limit: Number(event.target.value) })} /></label><label>请求间隔<input type="number" min="0" max="60" step="0.5" value={settings.request_delay} onChange={(event) => setSettings({ ...settings, request_delay: Number(event.target.value) })} /></label><label className="check"><input type="checkbox" checked={settings.retry_failed} onChange={(event) => setSettings({ ...settings, retry_failed: event.target.checked })} />包括失败项目</label></div></details><details><summary>最近运行日志 <span>{jobs[0]?.kind ?? '尚未开始'}</span></summary><pre>{logs.length ? logs.map((log) => `[${log.level}] ${log.message}`).join('\n') : '任务日志会显示在这里。'}</pre></details></section>
    </main>
  </div>
}

function Stat({ value, label }) { return <div className="stat"><strong>{value}</strong><span>{label}</span></div> }

createRoot(document.getElementById('root')).render(<App />)
