const required = ['SUPABASE_URL', 'SUPABASE_PUBLISHABLE_KEY', 'GITHUB_TOKEN', 'GITHUB_REPOSITORY']

export default async (request) => {
  if (request.method !== 'POST') return Response.json({ error: 'Method not allowed.' }, { status: 405 })
  if (required.some((name) => !process.env[name])) return Response.json({ error: 'Cloud deployment is not configured.' }, { status: 503 })

  const token = request.headers.get('authorization')?.replace(/^Bearer\s+/i, '')
  if (!token) return Response.json({ error: 'Authentication is required.' }, { status: 401 })
  const identity = await fetch(`${process.env.SUPABASE_URL}/auth/v1/user`, {
    headers: { apikey: process.env.SUPABASE_PUBLISHABLE_KEY, Authorization: `Bearer ${token}` },
  })
  if (!identity.ok) return Response.json({ error: 'Your login has expired.' }, { status: 401 })
  const user = await identity.json()
  const { job_id: jobId } = await request.json().catch(() => ({}))
  if (!jobId) return Response.json({ error: 'job_id is required.' }, { status: 400 })

  // Confirm ownership with the user's JWT before spending a GitHub runner.
  const jobResponse = await fetch(`${process.env.SUPABASE_URL}/rest/v1/jobs?select=id&id=eq.${encodeURIComponent(jobId)}&user_id=eq.${encodeURIComponent(user.id)}`, {
    headers: {
      apikey: process.env.SUPABASE_PUBLISHABLE_KEY,
      Authorization: `Bearer ${token}`,
      'Accept-Profile': 'youtube_caption',
    },
  })
  const jobs = await jobResponse.json()
  if (!jobResponse.ok || !jobs.length) return Response.json({ error: 'Job not found.' }, { status: 404 })

  const dispatch = await fetch(`https://api.github.com/repos/${process.env.GITHUB_REPOSITORY}/actions/workflows/caption-worker.yml/dispatches`, {
    method: 'POST',
    headers: { Accept: 'application/vnd.github+json', Authorization: `Bearer ${process.env.GITHUB_TOKEN}`, 'X-GitHub-Api-Version': '2022-11-28', 'Content-Type': 'application/json' },
    body: JSON.stringify({ ref: 'main', inputs: { job_id: jobId } }),
  })
  if (!dispatch.ok) return Response.json({ error: 'GitHub Worker could not be started.' }, { status: 502 })
  return Response.json({ ok: true }, { status: 202 })
}
