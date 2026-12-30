-- Operator installation only. Requires the application's public.external_events
-- table and its unique (source_platform, source_event_id) constraint.
-- Run as a trusted owner; never grant callers membership in that owner role.
BEGIN;
CREATE SCHEMA IF NOT EXISTS orcheo_event_store;
REVOKE ALL ON SCHEMA orcheo_event_store FROM PUBLIC;

CREATE TABLE IF NOT EXISTS orcheo_event_store.writer_scope (
    login_name name NOT NULL,
    source_platform text NOT NULL,
    allow_published boolean NOT NULL DEFAULT false,
    PRIMARY KEY (login_name, source_platform)
);
REVOKE ALL ON orcheo_event_store.writer_scope FROM PUBLIC;
CREATE TABLE IF NOT EXISTS orcheo_event_store.allowed_category (
    login_name name NOT NULL,
    source_platform text NOT NULL,
    category text NOT NULL,
    PRIMARY KEY (login_name, source_platform, category),
    FOREIGN KEY (login_name, source_platform)
      REFERENCES orcheo_event_store.writer_scope (login_name, source_platform)
);
REVOKE ALL ON orcheo_event_store.allowed_category FROM PUBLIC;

CREATE OR REPLACE FUNCTION orcheo_event_store.upsert_listing(p jsonb)
RETURNS jsonb
LANGUAGE plpgsql SECURITY DEFINER
SET search_path = pg_catalog
AS $$
DECLARE
    platform text;
    event_id text;
    event_url text;
    lifecycle_in text;
    saved jsonb;
    inserted boolean;
    adopted public.external_events.id%TYPE;
    allowed_published boolean;
    stale_ids text[] := ARRAY[]::text[];
BEGIN
    IF p IS NULL OR jsonb_typeof(p) <> 'object' OR octet_length(p::text) > 65536
       OR EXISTS (SELECT 1 FROM jsonb_object_keys(p) AS k WHERE k NOT IN (
          'source_platform','source_event_id','source_url','title','description',
          'organizer','categories_json','topics_json','formats_json','ticket_tiers_json',
          'price_cents','currency','attendee_count','capacity','starts_at','ends_at',
          'timezone','location_type','location_json','cover_image','lifecycle',
          'replaces_source_event_ids'))
    THEN RAISE EXCEPTION 'invalid listing' USING ERRCODE = '22023'; END IF;
    platform := p->>'source_platform';
    event_id := p->>'source_event_id';
    event_url := p->>'source_url';
    lifecycle_in := coalesce(p->>'lifecycle', 'hidden');
    IF jsonb_typeof(p->'source_platform') IS DISTINCT FROM 'string'
       OR platform !~ '^[a-z][a-z0-9_]{0,39}$'
       OR jsonb_typeof(p->'source_event_id') IS DISTINCT FROM 'string'
       OR length(event_id) NOT BETWEEN 1 AND 256
       OR jsonb_typeof(p->'source_url') IS DISTINCT FROM 'string'
       OR length(event_url) > 2048 OR event_url !~ '^https://[^/[:space:]]+'
       OR jsonb_typeof(p->'title') IS DISTINCT FROM 'string'
       OR length(btrim(p->>'title')) NOT BETWEEN 1 AND 512
       OR jsonb_typeof(p->'categories_json') IS DISTINCT FROM 'array'
       OR lifecycle_in NOT IN ('hidden','published')
    THEN RAISE EXCEPTION 'invalid listing' USING ERRCODE = '22023'; END IF;
    IF jsonb_array_length(p->'categories_json') NOT BETWEEN 1 AND 5
       OR EXISTS (SELECT 1 FROM jsonb_array_elements(p->'categories_json') AS c
                  WHERE jsonb_typeof(c) <> 'string' OR length(btrim(c #>> '{}')) = 0)
    THEN RAISE EXCEPTION 'invalid categories' USING ERRCODE = '22023'; END IF;
    SELECT s.allow_published INTO allowed_published
      FROM orcheo_event_store.writer_scope AS s
      WHERE s.login_name = session_user AND s.source_platform = platform;
    IF NOT FOUND OR (lifecycle_in = 'published' AND NOT allowed_published) THEN
      RAISE EXCEPTION 'scope denied' USING ERRCODE = '42501';
    END IF;
    IF EXISTS (SELECT 1 FROM jsonb_array_elements_text(p->'categories_json') AS c
        WHERE NOT EXISTS (SELECT 1 FROM orcheo_event_store.allowed_category AS a
          WHERE a.login_name = session_user AND a.source_platform = platform
            AND a.category = c))
    THEN RAISE EXCEPTION 'category denied' USING ERRCODE = '42501'; END IF;

    -- Recurring occurrences may share a URL. Never infer stale IDs from URL
    -- alone: the caller must explicitly identify obsolete IDs.
    IF p ? 'replaces_source_event_ids' THEN
      IF platform <> 'luma'
         OR jsonb_typeof(p->'replaces_source_event_ids') <> 'array'
      THEN RAISE EXCEPTION 'invalid replacements' USING ERRCODE = '22023'; END IF;
      IF jsonb_array_length(p->'replaces_source_event_ids') > 100
         OR EXISTS (SELECT 1 FROM jsonb_array_elements(p->'replaces_source_event_ids') AS v
           WHERE jsonb_typeof(v) <> 'string' OR length(v #>> '{}') NOT BETWEEN 1 AND 256
             OR v #>> '{}' = event_id)
      THEN RAISE EXCEPTION 'invalid replacements' USING ERRCODE = '22023'; END IF;
      SELECT coalesce(array_agg(v), ARRAY[]::text[]) INTO stale_ids
        FROM jsonb_array_elements_text(p->'replaces_source_event_ids') AS v;
      IF cardinality(stale_ids) <> (SELECT count(DISTINCT v) FROM unnest(stale_ids) AS v)
      THEN RAISE EXCEPTION 'duplicate replacements' USING ERRCODE = '22023'; END IF;
    END IF;

    -- Serialize operations for a platform, including URL adoption. Other
    -- writers must take this lock too for reconciliation to be race free.
    PERFORM pg_advisory_xact_lock(hashtextextended('orcheo-event-store:' || platform, 0));
    -- Authorize existing rows as well as incoming categories. Lock them before
    -- checking so a concurrent editor cannot change their scope underneath us.
    PERFORM e.id FROM public.external_events AS e
      WHERE e.source_platform = platform
        AND (e.source_event_id = event_id OR e.source_event_id = ANY(stale_ids))
      ORDER BY e.id FOR UPDATE;
    IF EXISTS (SELECT 1 FROM public.external_events AS e
      WHERE e.source_platform = platform
        AND (e.source_event_id = event_id OR e.source_event_id = ANY(stale_ids))
        AND (jsonb_typeof(e.categories_json) IS DISTINCT FROM 'array'
          OR e.categories_json = '[]'::jsonb
          OR EXISTS (
            SELECT 1 FROM jsonb_array_elements(
              CASE WHEN jsonb_typeof(e.categories_json) = 'array'
                   THEN e.categories_json ELSE '[]'::jsonb END) AS c
            WHERE jsonb_typeof(c) <> 'string'
               OR NOT EXISTS (SELECT 1 FROM orcheo_event_store.allowed_category AS a
              WHERE a.login_name = session_user AND a.source_platform = platform
                AND a.category = c #>> '{}'))
          OR (e.source_event_id = event_id AND
              (e.lifecycle = 'pending_review'
               OR (e.lifecycle = 'published' AND NOT allowed_published)))))
    THEN RAISE EXCEPTION 'existing listing denied' USING ERRCODE = '42501'; END IF;
    IF cardinality(stale_ids) > 0 THEN
      -- A previous adoption may have renamed a stale ID. Missing IDs are
      -- already reconciled only if the canonical row exists at this URL.
      -- A first adoption must identify every replacement explicitly.
      IF EXISTS (SELECT 1 FROM public.external_events AS e
          WHERE e.source_platform = platform AND e.source_event_id = event_id
            AND e.source_url IS DISTINCT FROM event_url)
         OR EXISTS (SELECT 1 FROM public.external_events AS e
          WHERE e.source_platform = platform AND e.source_event_id = ANY(stale_ids)
            AND (e.source_url IS DISTINCT FROM event_url
                 OR e.lifecycle IN ('published','pending_review')))
         OR (NOT EXISTS (SELECT 1 FROM public.external_events AS e
               WHERE e.source_platform = platform AND e.source_event_id = event_id
                 AND e.source_url = event_url)
             AND (SELECT count(*) FROM public.external_events AS e
               WHERE e.source_platform = platform AND e.source_url = event_url
                 AND e.source_event_id = ANY(stale_ids)) <> cardinality(stale_ids))
      THEN RAISE EXCEPTION 'replacement requires reconciliation'
           USING ERRCODE = '23505'; END IF;
      IF NOT EXISTS (SELECT 1 FROM public.external_events
          WHERE source_platform = platform AND source_event_id = event_id) THEN
        SELECT e.id INTO adopted FROM public.external_events AS e
          WHERE e.source_platform = platform AND e.source_url = event_url
            AND e.source_event_id = ANY(stale_ids)
          ORDER BY e.created_at, e.id LIMIT 1 FOR UPDATE;
        IF FOUND THEN
          IF EXISTS (SELECT 1 FROM public.external_events AS e
              WHERE e.id = adopted AND e.lifecycle IN ('published','pending_review'))
          THEN RAISE EXCEPTION 'protected listing requires reconciliation'
               USING ERRCODE = '23505'; END IF;
          UPDATE public.external_events SET source_event_id = event_id, updated_at = now()
            WHERE id = adopted;
        END IF;
      END IF;
      UPDATE public.external_events SET lifecycle = 'hidden', updated_at = now()
        WHERE source_platform = platform AND source_url = event_url
          AND source_event_id = ANY(stale_ids)
          AND lifecycle NOT IN ('hidden','published','pending_review');
    END IF;

    INSERT INTO public.external_events AS target (
      id, source_platform, source_event_id, source_url, title, description,
      organizer, category, categories_json, topics_json, formats_json,
      ticket_tiers_json, price_cents, currency, attendee_count, capacity,
      starts_at, ends_at, timezone, location_type, location_json, cover_image,
      lifecycle, submitted_crawl_eligible, observed_at, created_at
    ) VALUES (
      replace(gen_random_uuid()::text, '-', ''), platform, event_id, event_url,
      p->>'title', coalesce(p->>'description',''), p->>'organizer',
      p->'categories_json'->>0, p->'categories_json',
      coalesce(p->'topics_json','[]'::jsonb), coalesce(p->'formats_json','[]'::jsonb),
      coalesce(p->'ticket_tiers_json','[]'::jsonb), (p->>'price_cents')::integer,
      coalesce(p->>'currency','EUR'), (p->>'attendee_count')::integer,
      (p->>'capacity')::integer, (p->>'starts_at')::timestamptz,
      (p->>'ends_at')::timestamptz, coalesce(p->>'timezone','Europe/Amsterdam'),
      coalesce(p->>'location_type','unspecified'),
      coalesce(p->'location_json','{}'::jsonb), p->>'cover_image',
      lifecycle_in, lifecycle_in = 'hidden', now(), now()
    )
    ON CONFLICT (source_platform, source_event_id) DO UPDATE SET
      source_url = excluded.source_url, title = excluded.title,
      description = excluded.description, organizer = excluded.organizer,
      category = excluded.category, categories_json = excluded.categories_json,
      topics_json = excluded.topics_json, formats_json = excluded.formats_json,
      ticket_tiers_json = excluded.ticket_tiers_json, price_cents = excluded.price_cents,
      currency = excluded.currency, attendee_count = excluded.attendee_count,
      capacity = excluded.capacity, starts_at = excluded.starts_at,
      ends_at = excluded.ends_at, timezone = excluded.timezone,
      location_type = excluded.location_type, location_json = excluded.location_json,
      cover_image = excluded.cover_image,
      lifecycle = CASE WHEN target.lifecycle = 'published' THEN target.lifecycle
                       ELSE excluded.lifecycle END,
      observed_at = now(), updated_at = now()
      WHERE target.lifecycle <> 'pending_review'
        AND (target.lifecycle <> 'published' OR allowed_published)
        AND (cardinality(stale_ids) = 0 OR target.source_url = event_url)
        AND jsonb_typeof(target.categories_json) = 'array'
        AND target.categories_json <> '[]'::jsonb
        AND NOT EXISTS (
          SELECT 1 FROM jsonb_array_elements(
            CASE WHEN jsonb_typeof(target.categories_json) = 'array'
                 THEN target.categories_json ELSE '[]'::jsonb END) AS c
          WHERE jsonb_typeof(c) <> 'string'
             OR NOT EXISTS (SELECT 1 FROM orcheo_event_store.allowed_category AS a
            WHERE a.login_name = session_user AND a.source_platform = platform
              AND a.category = c #>> '{}'))
    RETURNING to_jsonb(target), (xmax = 0) INTO saved, inserted;
    IF NOT FOUND THEN
      -- A conflicting row may have appeared after the initial lock check.
      RAISE EXCEPTION 'existing listing denied' USING ERRCODE = '42501';
    END IF;
    -- Return only the public contract, even if the table gains private columns.
    SELECT jsonb_object_agg(key, value) INTO saved FROM jsonb_each(saved)
      WHERE key IN ('id','event_code','source_platform','source_event_id','source_url',
        'title','description','organizer','category','categories_json','topics_json',
        'formats_json','ticket_tiers_json','price_cents','currency','attendee_count',
        'capacity','starts_at','ends_at','timezone','location_type','location_json',
        'cover_image','lifecycle','observed_at','created_at','updated_at');
    RETURN jsonb_build_object('record', saved, 'inserted', inserted);
END;
$$;
REVOKE ALL ON FUNCTION orcheo_event_store.upsert_listing(jsonb) FROM PUBLIC;
COMMIT;
