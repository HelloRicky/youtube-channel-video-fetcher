-- Caption Queue cloud data model. Apply with: supabase db push
create extension if not exists pgcrypto;

create table public.channels (
  id uuid primary key default gen_random_uuid(),
  user_id uuid not null references auth.users(id) on delete cascade default auth.uid(),
  youtube_url text not null,
  label text not null,
  created_at timestamptz not null default now(),
  last_synced_at timestamptz,
  unique (user_id, youtube_url)
);

create table public.videos (
  id uuid primary key default gen_random_uuid(),
  channel_id uuid not null references public.channels(id) on delete cascade,
  youtube_video_id text not null,
  youtube_url text not null,
  title text not null,
  published_at timestamptz,
  source_tab text,
  caption_status text not null default 'pending' check (caption_status in ('pending', 'processing', 'complete', 'no_captions', 'failed')),
  caption_attempts integer not null default 0,
  last_captioned_at timestamptz,
  last_error text,
  created_at timestamptz not null default now(),
  updated_at timestamptz not null default now(),
  unique (channel_id, youtube_video_id)
);

create table public.jobs (
  id uuid primary key default gen_random_uuid(),
  user_id uuid not null references auth.users(id) on delete cascade default auth.uid(),
  channel_id uuid not null references public.channels(id) on delete cascade,
  kind text not null check (kind in ('discover', 'sync', 'download')),
  status text not null default 'queued' check (status in ('queued', 'running', 'complete', 'failed')),
  settings jsonb not null default '{}'::jsonb,
  error_summary text,
  created_at timestamptz not null default now(),
  started_at timestamptz,
  finished_at timestamptz
);

create table public.job_items (
  id uuid primary key default gen_random_uuid(),
  job_id uuid not null references public.jobs(id) on delete cascade,
  video_id uuid not null references public.videos(id) on delete cascade,
  status text not null default 'pending' check (status in ('pending', 'processing', 'complete', 'no_captions', 'failed')),
  attempts integer not null default 0,
  error text,
  claimed_at timestamptz,
  finished_at timestamptz,
  unique (job_id, video_id)
);

create table public.caption_tracks (
  id uuid primary key default gen_random_uuid(),
  video_id uuid not null references public.videos(id) on delete cascade,
  source text not null check (source in ('manual', 'auto')),
  language text not null,
  storage_path text not null,
  created_at timestamptz not null default now(),
  unique (video_id, source, language)
);

create table public.job_logs (
  id bigint generated always as identity primary key,
  job_id uuid not null references public.jobs(id) on delete cascade,
  level text not null default 'info' check (level in ('info', 'warning', 'error')),
  message text not null,
  created_at timestamptz not null default now()
);

create index videos_channel_status_idx on public.videos(channel_id, caption_status);
create index jobs_channel_created_idx on public.jobs(channel_id, created_at desc);
create index job_items_job_status_idx on public.job_items(job_id, status);
create index caption_tracks_video_idx on public.caption_tracks(video_id);
create index job_logs_job_created_idx on public.job_logs(job_id, created_at);

create or replace function public.set_updated_at()
returns trigger language plpgsql as $$
begin
  new.updated_at = now();
  return new;
end;
$$;

create trigger videos_set_updated_at before update on public.videos
for each row execute function public.set_updated_at();

alter table public.channels enable row level security;
alter table public.videos enable row level security;
alter table public.jobs enable row level security;
alter table public.job_items enable row level security;
alter table public.caption_tracks enable row level security;
alter table public.job_logs enable row level security;

create policy "users manage their own channels" on public.channels
for all to authenticated using (user_id = (select auth.uid())) with check (user_id = (select auth.uid()));

create policy "users read their own videos" on public.videos
for select to authenticated using (exists (select 1 from public.channels c where c.id = channel_id and c.user_id = (select auth.uid())));

create policy "users read their own jobs" on public.jobs
for select to authenticated using (user_id = (select auth.uid()));

create policy "users read their own job items" on public.job_items
for select to authenticated using (exists (select 1 from public.jobs j where j.id = job_id and j.user_id = (select auth.uid())));

create policy "users read their own tracks" on public.caption_tracks
for select to authenticated using (exists (
  select 1 from public.videos v join public.channels c on c.id = v.channel_id
  where v.id = video_id and c.user_id = (select auth.uid())
));

create policy "users read their own job logs" on public.job_logs
for select to authenticated using (exists (select 1 from public.jobs j where j.id = job_id and j.user_id = (select auth.uid())));

-- The browser calls this after creating/selecting a channel. It only creates
-- work owned by the current user; the privileged Worker claims it later.
create or replace function public.enqueue_caption_job(
  p_channel_id uuid,
  p_kind text,
  p_settings jsonb default '{}'::jsonb
) returns uuid
language plpgsql security definer set search_path = public as $$
declare
  new_job_id uuid;
  requested_limit integer;
begin
  if p_kind not in ('discover', 'sync', 'download') then
    raise exception 'Unsupported job type';
  end if;
  if not exists (select 1 from channels where id = p_channel_id and user_id = auth.uid()) then
    raise exception 'Channel not found';
  end if;

  insert into jobs (user_id, channel_id, kind, settings)
  values (auth.uid(), p_channel_id, p_kind, coalesce(p_settings, '{}'::jsonb))
  returning id into new_job_id;

  if p_kind = 'download' then
    requested_limit := greatest(1, least(coalesce((p_settings ->> 'limit')::integer, 3), 100));
    insert into job_items (job_id, video_id)
    select new_job_id, v.id
    from videos v
    where v.channel_id = p_channel_id
      and (v.caption_status = 'pending' or (coalesce((p_settings ->> 'retry_failed')::boolean, false) and v.caption_status = 'failed'))
    order by v.published_at desc nulls last, v.created_at desc
    limit requested_limit;
  end if;
  return new_job_id;
end;
$$;

-- Atomically lock queued items so concurrent workers cannot download the same
-- video. Only the service-role Worker invokes this function.
create or replace function public.claim_job_items(p_job_id uuid, p_limit integer)
returns table (job_item_id uuid, video_id uuid, youtube_video_id text, youtube_url text, title text)
language plpgsql security definer set search_path = public as $$
begin
  -- A cancelled Actions run can leave a claimed row behind. The next run can
  -- safely retry it after the 45-minute Worker timeout window.
  update job_items
  set status = 'pending', error = 'Recovered after an interrupted worker run.', claimed_at = null
  where job_id = p_job_id and status = 'processing' and claimed_at < now() - interval '45 minutes';

  return query
  with claimed as (
    select ji.id
    from job_items ji
    where ji.job_id = p_job_id and ji.status = 'pending'
    order by ji.id
    for update skip locked
    limit greatest(1, least(p_limit, 100))
  ), updated as (
    update job_items ji
    set status = 'processing', attempts = attempts + 1, claimed_at = now()
    from claimed
    where ji.id = claimed.id
    returning ji.id, ji.video_id
  )
  select updated.id, v.id, v.youtube_video_id, v.youtube_url, v.title
  from updated join videos v on v.id = updated.video_id;
end;
$$;

grant execute on function public.enqueue_caption_job(uuid, text, jsonb) to authenticated;
revoke all on function public.claim_job_items(uuid, integer) from public, anon, authenticated;

insert into storage.buckets (id, name, public) values ('captions', 'captions', false)
on conflict (id) do nothing;

-- Object keys are always <user-id>/<channel-id>/<video-id>/<source>/<file>.vtt.
create policy "users read their own subtitle files" on storage.objects
for select to authenticated using (
  bucket_id = 'captions' and (storage.foldername(name))[1] = (select auth.uid()::text)
);
