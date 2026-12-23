-- Interpellations ("interpelacje"), their authors and replies, and author club on receipt_date.
-- Rules under test: tests/db/test_interpellations.py.

CREATE TABLE interpellation (
    term          smallint    NOT NULL,
    num           integer     NOT NULL CHECK (num > 0),
    title         text        NOT NULL,
    receipt_date  date        NOT NULL,
    sent_date     date,  -- NULL when not sent yet
    last_modified timestamptz NOT NULL,
    recipients    text[]      NOT NULL,  -- API `to`, not recipientDetails
    paragraphs    text[],  -- NULL when the question has no text or the body is not downloaded yet
    source_url    text        NOT NULL,  -- rel="web-description"
    PRIMARY KEY (term, num)
);

CREATE TABLE interpellation_author (
    term     smallint NOT NULL,
    num      integer  NOT NULL,
    mp_id    integer  NOT NULL,
    position smallint NOT NULL CHECK (position >= 0),
    PRIMARY KEY (term, num, position),
    UNIQUE (term, num, mp_id),
    FOREIGN KEY (term, num) REFERENCES interpellation ON DELETE CASCADE,
    FOREIGN KEY (term, mp_id) REFERENCES mp
);

CREATE INDEX interpellation_author_mp_idx ON interpellation_author (term, mp_id);

CREATE TABLE interpellation_reply (
    term            smallint    NOT NULL,
    num             integer     NOT NULL,
    seq             smallint    NOT NULL CHECK (seq >= 0),
    key             text,  -- NULL for prolongations; unique within a term when present
    author          text        NOT NULL,
    receipt_date    date        NOT NULL,
    last_modified   timestamptz NOT NULL,
    prolongation    boolean     NOT NULL,
    only_attachment boolean     NOT NULL,
    paragraphs      text[],  -- NULL for prolongations, PDF-only replies, or bodies not downloaded yet
    source_url      text,    -- rel="web-body"; NULL for prolongations
    PRIMARY KEY (term, num, seq),
    UNIQUE (term, key),
    FOREIGN KEY (term, num) REFERENCES interpellation ON DELETE CASCADE
);

-- Club of each author on the interpellation's receipt_date (recomputed live from mp_club_membership).
CREATE VIEW interpellation_author_club AS
SELECT a.term, a.num, a.mp_id, m.club_id
FROM interpellation_author a
JOIN interpellation i
    ON i.term = a.term AND i.num = a.num
LEFT JOIN mp_club_membership m
    ON m.term = a.term AND m.mp_id = a.mp_id AND m.during @> i.receipt_date;
