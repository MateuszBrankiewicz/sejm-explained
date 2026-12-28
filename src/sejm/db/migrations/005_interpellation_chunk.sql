-- Search chunks cut from interpellations and their replies, and a unified view over all chunks.
-- Rules under test: tests/db/test_interpellation_chunks.py.
--
-- Replies are identified by `key` rather than `seq`: a reply's position in the list can move,
-- while its key stays stable so unchanged chunks (and later their embeddings) survive.

CREATE TABLE interpellation_chunk (
    term       smallint NOT NULL,
    num        integer  NOT NULL,
    reply_key  text,  -- NULL for the question; non-NULL for a reply
    idx        integer  NOT NULL CHECK (idx >= 0),
    char_start integer  NOT NULL CHECK (char_start >= 0),
    char_end   integer  NOT NULL CHECK (char_end > char_start),
    text       text     NOT NULL,
    -- NULLS NOT DISTINCT so the question (reply_key IS NULL) is unique per (term, num, idx) too.
    UNIQUE NULLS NOT DISTINCT (term, num, reply_key, idx),
    FOREIGN KEY (term, num) REFERENCES interpellation ON DELETE CASCADE,
    FOREIGN KEY (term, reply_key) REFERENCES interpellation_reply (term, key) ON DELETE CASCADE
);

-- Supports ON DELETE CASCADE from interpellation_reply and lookups by reply key.
CREATE INDEX interpellation_chunk_reply_idx
    ON interpellation_chunk (term, reply_key)
    WHERE reply_key IS NOT NULL;

-- One row per search chunk across statements, interpellations and replies.
-- Question authors are aggregated once per interpellation rather than once per chunk.
CREATE VIEW search_source AS
SELECT
    'wypowiedz:' || cs.term || '/' || cs.sitting || '/' || to_char(cs.day, 'YYYY-MM-DD') || '/' || cs.num
        AS source_id,
    'statement'::text AS kind,
    cs.term,
    cs.day,
    cs.seq,
    cs.idx,
    cs.speaker_label,
    CASE WHEN cs.mp_id IS NOT NULL THEN ARRAY[cs.mp_id] ELSE '{}'::integer[] END AS mp_ids,
    CASE WHEN cs.club_id IS NOT NULL THEN ARRAY[cs.club_id] ELSE '{}'::text[] END AS club_ids,
    cs.agenda_title AS title,
    cs.text,
    cs.unspoken,
    cs.source_url
FROM chunk_source cs
UNION ALL
SELECT
    'interpelacja:' || c.term || '/' || c.num AS source_id,
    'interpellation'::text AS kind,
    c.term,
    i.receipt_date AS day,
    0::smallint AS seq,
    c.idx,
    COALESCE(a.speaker_label, '') AS speaker_label,
    COALESCE(a.mp_ids, '{}'::integer[]) AS mp_ids,
    COALESCE(a.club_ids, '{}'::text[]) AS club_ids,
    i.title,
    c.text,
    false AS unspoken,
    i.source_url
FROM interpellation_chunk c
JOIN interpellation i
    ON i.term = c.term AND i.num = c.num
LEFT JOIN (
    SELECT
        ia.term,
        ia.num,
        string_agg(mp.full_name, ', ' ORDER BY ia.position) AS speaker_label,
        array_agg(ia.mp_id ORDER BY ia.position) AS mp_ids,
        array_agg(DISTINCT m.club_id) FILTER (WHERE m.club_id IS NOT NULL) AS club_ids
    FROM interpellation_author ia
    JOIN interpellation qi
        ON qi.term = ia.term AND qi.num = ia.num
    JOIN mp
        ON mp.term = ia.term AND mp.id = ia.mp_id
    LEFT JOIN mp_club_membership m
        ON m.term = ia.term AND m.mp_id = ia.mp_id AND m.during @> qi.receipt_date
    GROUP BY ia.term, ia.num
) a
    ON a.term = c.term AND a.num = c.num
WHERE c.reply_key IS NULL
UNION ALL
SELECT
    'odpowiedz:' || c.term || '/' || c.num || '/' || c.reply_key AS source_id,
    'reply'::text AS kind,
    c.term,
    r.receipt_date AS day,
    0::smallint AS seq,
    c.idx,
    r.author AS speaker_label,
    '{}'::integer[] AS mp_ids,
    '{}'::text[] AS club_ids,
    i.title,
    c.text,
    false AS unspoken,
    r.source_url
FROM interpellation_chunk c
JOIN interpellation i
    ON i.term = c.term AND i.num = c.num
JOIN interpellation_reply r
    ON r.term = c.term AND r.key = c.reply_key
WHERE c.reply_key IS NOT NULL;
