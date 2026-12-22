-- Search chunks cut from statement segments, and a view joining them with statement metadata.
-- Rules under test: tests/db/test_chunks.py.
--
-- Chunks reference `statement` rather than `statement_segment`: reloading a day deletes and
-- reinserts all segments, and unchanged chunks (and later their embeddings) must survive that.

CREATE TABLE chunk (
    term          smallint NOT NULL,
    sitting       smallint NOT NULL,
    day           date     NOT NULL,
    num           integer  NOT NULL,
    seq           smallint NOT NULL CHECK (seq >= 0),
    idx           integer  NOT NULL CHECK (idx >= 0),
    speaker_label text     NOT NULL,
    char_start    integer  NOT NULL CHECK (char_start >= 0),
    char_end      integer  NOT NULL CHECK (char_end > char_start),
    text          text     NOT NULL,
    PRIMARY KEY (term, sitting, day, num, seq, idx),
    FOREIGN KEY (term, sitting, day, num) REFERENCES statement ON DELETE CASCADE
);

-- One row per chunk with its statement's metadata. mp_id, speaker_name, speaker_function and
-- club_id describe the statement's main speaker, so they are NULL when another speaker (e.g.
-- the chair) speaks in the chunk. Labels are compared without case because the source mixes
-- capitalisation ("Sekretarz Stanu" vs "Sekretarz stanu").
CREATE VIEW chunk_source AS
SELECT
    c.term,
    c.sitting,
    c.day,
    c.num,
    c.seq,
    c.idx,
    c.speaker_label,
    c.char_start,
    c.char_end,
    c.text,
    CASE WHEN lower(c.speaker_label) = lower(s.speaker_label) THEN s.mp_id END            AS mp_id,
    CASE WHEN lower(c.speaker_label) = lower(s.speaker_label) THEN s.speaker_name END     AS speaker_name,
    CASE WHEN lower(c.speaker_label) = lower(s.speaker_label) THEN s.speaker_function END AS speaker_function,
    CASE WHEN lower(c.speaker_label) = lower(s.speaker_label) THEN sc.club_id END         AS club_id,
    s.unspoken,
    s.agenda_number,
    s.agenda_title,
    s.agenda_prints,
    s.source_url
FROM chunk c
JOIN statement s
    ON s.term = c.term AND s.sitting = c.sitting AND s.day = c.day AND s.num = c.num
LEFT JOIN statement_club sc
    ON sc.term = c.term AND sc.sitting = c.sitting AND sc.day = c.day AND sc.num = c.num;
