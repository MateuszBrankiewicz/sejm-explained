-- Initial schema: MPs and clubs, sittings and statements, prints, votings.
-- Decisions: docs/decyzje.md (2026-12-19, database schema). Rules under test: tests/db/test_schema.py.
--
-- Keys are the API's own identifiers, so a repeated ingest upserts (INSERT ... ON CONFLICT).
-- Every table carries `term`: MP ids, print numbers and sitting numbers are unique only within a term.
-- Voting, vote, print and MP columns checked against real answers on 2026-12-19 (term10/votings/69,
-- votings/69/1, prints/3138, MP). TO VERIFY marks values not seen yet (no list vote on sitting 69).
-- API dates have no time zone: they are Warsaw local time, converted on insert into timestamptz.

CREATE EXTENSION IF NOT EXISTS btree_gist;  -- `=` on plain columns inside the EXCLUDE constraint below

-- --- MPs and clubs ---

CREATE TABLE club (
    term  smallint NOT NULL,
    id    text     NOT NULL,  -- API club id, e.g. 'KO', 'PiS'; also clubs that no longer exist (from votes)
    name  text,               -- NULL for a club known only from votes
    PRIMARY KEY (term, id)
);

CREATE TABLE mp (
    term          smallint NOT NULL,
    id            integer  NOT NULL CHECK (id > 0),  -- API memberID, unique within a term
    first_name    text     NOT NULL,
    last_name     text     NOT NULL,
    full_name     text     NOT NULL,  -- firstLastName, as in statement headers
    active        boolean  NOT NULL,  -- false: mandate expired during the term
    district_num  smallint,
    district_name text,
    PRIMARY KEY (term, id)
);

-- Club history. The API gives only the current club of an MP, so periods are rebuilt from the club
-- recorded with each named vote ('votes') and from daily snapshots of the MP list ('snapshot').
-- A change between two votes is dated to the first vote in the new club.
CREATE TABLE mp_club_membership (
    term    smallint  NOT NULL,
    mp_id   integer   NOT NULL,
    club_id text      NOT NULL,
    during  daterange NOT NULL CHECK (NOT isempty(during)),  -- [from, to); open end = until now
    source  text      NOT NULL CHECK (source IN ('votes', 'snapshot')),
    FOREIGN KEY (term, mp_id) REFERENCES mp,
    FOREIGN KEY (term, club_id) REFERENCES club,
    -- One club at a time: periods of one MP never overlap.
    EXCLUDE USING gist (term WITH =, mp_id WITH =, during WITH &&)
);

-- --- sittings and statements ---

CREATE TABLE sitting (
    term   smallint NOT NULL,
    number smallint NOT NULL CHECK (number > 0),
    title  text     NOT NULL,
    PRIMARY KEY (term, number)
);

CREATE TABLE sitting_day (
    term       smallint NOT NULL,
    sitting    smallint NOT NULL,
    day        date     NOT NULL,
    day_number smallint CHECK (day_number > 0),  -- "2. dzień" from the transcript header
    PRIMARY KEY (term, sitting, day),
    FOREIGN KEY (term, sitting) REFERENCES sitting
);

-- One statement = one speaker's turn (API .../transcripts/{num}). num 0 is the day overview and is
-- not stored: everything in it is in the statements. The club is not stored here: see statement_club.
CREATE TABLE statement (
    term             smallint NOT NULL,
    sitting          smallint NOT NULL,
    day              date     NOT NULL,
    num              integer  NOT NULL CHECK (num > 0),
    speaker_label    text     NOT NULL,  -- header as printed: "Poseł Lidia Czechak", "Podsekretarz Stanu ..."
    speaker_name     text,               -- from the statement list: name
    speaker_function text,               -- from the statement list: function
    mp_id            integer  CHECK (mp_id > 0),  -- NULL when the API gives memberID 0 (minister, guest)
    rapporteur       boolean  NOT NULL DEFAULT false,
    secretary        boolean  NOT NULL DEFAULT false,
    unspoken         boolean  NOT NULL DEFAULT false,  -- "(tekst niewygłoszony)": see docs/decyzje.md
    started_at       timestamptz,  -- NULL for unspoken texts
    ended_at         timestamptz,
    agenda_number    smallint,     -- NULL also for an item without a number, e.g. "Oświadczenia."
    agenda_title     text,
    agenda_prints    text[]   NOT NULL DEFAULT '{}',  -- print numbers from the agenda title ("3138", "3138-A")
    source_url       text     NOT NULL,
    PRIMARY KEY (term, sitting, day, num),
    FOREIGN KEY (term, sitting, day) REFERENCES sitting_day,
    FOREIGN KEY (term, mp_id) REFERENCES mp,
    CHECK (ended_at >= started_at)  -- NULL on either side passes
);

CREATE INDEX statement_mp_idx ON statement (term, mp_id);
CREATE INDEX statement_day_idx ON statement (day);
CREATE INDEX statement_agenda_prints_idx ON statement USING gin (agenda_prints);

-- Who actually speaks: a statement can hold an exchange with the chair in the middle (20 of 388
-- statements on 2026-11-18). Search fragments (M2) are cut from segments, so the chair's words are
-- never attributed to the main speaker. Re-ingest deletes the statement and inserts it again.
CREATE TABLE statement_segment (
    term          smallint NOT NULL,
    sitting       smallint NOT NULL,
    day           date     NOT NULL,
    num           integer  NOT NULL,
    seq           smallint NOT NULL CHECK (seq >= 0),
    speaker_label text     NOT NULL,
    paragraphs    text[]   NOT NULL,
    -- [{"speaker": str | null, "text": str, "paragraph": int}]: applause, bell, heckling.
    -- jsonb, not a table: always read together with the segment, never queried on their own.
    interjections jsonb    NOT NULL DEFAULT '[]',
    PRIMARY KEY (term, sitting, day, num, seq),
    FOREIGN KEY (term, sitting, day, num) REFERENCES statement ON DELETE CASCADE
);

-- Club of the speaker on the statement day. A view rather than a column: when the club history is
-- rebuilt (new votes, a snapshot), no statement has to be updated.
CREATE VIEW statement_club AS
SELECT s.term, s.sitting, s.day, s.num, s.mp_id, m.club_id
FROM statement s
LEFT JOIN mp_club_membership m
    ON m.term = s.term AND m.mp_id = s.mp_id AND m.during @> s.day;

-- --- prints ---

CREATE TABLE print (
    term           smallint NOT NULL,
    number         text     NOT NULL,  -- text: "3138-A", "123¹"
    title          text     NOT NULL,
    document_date  date,         -- documentDate
    delivery_date  date,         -- deliveryDate
    change_date    timestamptz,  -- changeDate; compared on refresh (API has no ETag)
    process_prints text[]   NOT NULL DEFAULT '{}',  -- processPrint: the main print(s) of the process
    -- numberAssociated: for an additional print (additionalPrints, e.g. "3138-001", an opinion on a
    -- bill) the print(s) it belongs to; stored as its own row so its title is searchable.
    associated_prints text[] NOT NULL DEFAULT '{}',
    PRIMARY KEY (term, number)
);

-- --- votings ---

CREATE TABLE voting (
    term              smallint NOT NULL,
    sitting           smallint NOT NULL,
    voting_number     integer  NOT NULL CHECK (voting_number > 0),
    sitting_day       smallint,
    voted_at          timestamptz NOT NULL,
    title             text     NOT NULL,
    topic             text,
    description       text,
    kind              text     NOT NULL,  -- ELECTRONIC; TO VERIFY: TRADITIONAL / ON_LIST (not seen yet)
    majority_type     text,     -- e.g. SIMPLE_MAJORITY
    majority_votes    integer,  -- votes needed to pass (majorityVotes)
    yes               integer,
    no                integer,
    abstain           integer,
    not_participating integer,
    total_voted       integer,
    present           integer,  -- as given by the API; 0 in electronic votings, meaning not clear yet
    PRIMARY KEY (term, sitting, voting_number),
    FOREIGN KEY (term, sitting) REFERENCES sitting
);

-- Prints a voting is about. The API has no field for them: parsed from the title, which has them in
-- 149 of 153 votings on sitting 69, as "(druki nr 2884 i 3130)" or "dotyczące druku 3295".
-- No foreign key to print: a voting may name a print that is not ingested yet.
CREATE TABLE voting_print (
    term          smallint NOT NULL,
    sitting       smallint NOT NULL,
    voting_number integer  NOT NULL,
    print_number  text     NOT NULL,
    PRIMARY KEY (term, sitting, voting_number, print_number),
    FOREIGN KEY (term, sitting, voting_number) REFERENCES voting ON DELETE CASCADE
);

CREATE INDEX voting_print_print_idx ON voting_print (term, print_number);

-- One MP's vote. club_id is the club the API gives with each vote, i.e. on the voting day (confirmed:
-- {"MP": 1, "club": "PiS", "vote": "YES"}); it is also the main source of mp_club_membership.
-- Non-attached MPs have the club id 'niez.'.
CREATE TABLE vote (
    term          smallint NOT NULL,
    sitting       smallint NOT NULL,
    voting_number integer  NOT NULL,
    mp_id         integer  NOT NULL,
    club_id       text     NOT NULL,
    vote          text     NOT NULL,  -- YES / NO / ABSTAIN / ABSENT; TO VERIFY: VOTE_VALID (list votes)
    PRIMARY KEY (term, sitting, voting_number, mp_id),
    FOREIGN KEY (term, sitting, voting_number) REFERENCES voting ON DELETE CASCADE,
    FOREIGN KEY (term, mp_id) REFERENCES mp,
    FOREIGN KEY (term, club_id) REFERENCES club
);

CREATE INDEX vote_mp_idx ON vote (term, mp_id);
