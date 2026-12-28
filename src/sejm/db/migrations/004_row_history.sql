-- History of changed and deleted rows for source tables, recorded by AFTER UPDATE OR DELETE triggers.
-- Rules under test: tests/db/test_row_history.py.

CREATE TABLE row_history (
    id         bigint      GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    table_name text        NOT NULL,
    key        jsonb       NOT NULL,  -- columns that identify the row, e.g. {"term": 10, "id": 5}
    operation  text        NOT NULL CHECK (operation IN ('UPDATE', 'DELETE')),
    old_row    jsonb       NOT NULL,  -- full row before the change, every column included
    changed_at timestamptz NOT NULL DEFAULT now()
);

CREATE INDEX row_history_table_key_idx ON row_history (table_name, key);

-- Generic trigger function: the names of the key columns come from trigger arguments (TG_ARGV).
CREATE FUNCTION record_row_history() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE
    prev_row jsonb := to_jsonb(OLD);
    next_row jsonb;
BEGIN
    IF TG_OP = 'UPDATE' THEN
        next_row := to_jsonb(NEW);
        -- Skip an update that changes nothing or only seq, the place of a reply in the list:
        -- each new answer moves the prolongations after it.
        IF (prev_row - 'seq') = (next_row - 'seq') THEN
            RETURN NULL;
        END IF;
        -- Filling missing paragraphs (NULL -> text) as the only change is not recorded:
        -- interpellation and reply bodies are downloaded gradually after the list is loaded.
        IF prev_row ? 'paragraphs'
           AND prev_row -> 'paragraphs' = 'null'::jsonb
           AND next_row -> 'paragraphs' <> 'null'::jsonb
           AND (prev_row - '{paragraphs,seq}'::text[]) = (next_row - '{paragraphs,seq}'::text[])
        THEN
            RETURN NULL;
        END IF;
    END IF;

    -- After a renamed column the key would silently become {"num": null}.
    IF NOT prev_row ?& TG_ARGV THEN
        RAISE EXCEPTION 'row_history: % has no key column(s) %', TG_TABLE_NAME, TG_ARGV;
    END IF;

    INSERT INTO row_history (table_name, key, operation, old_row)
    VALUES (
        TG_TABLE_NAME,
        (SELECT jsonb_object_agg(col, prev_row -> col) FROM unnest(TG_ARGV) AS col),
        TG_OP,
        prev_row
    );

    RETURN NULL;
END;
$$;

CREATE TRIGGER club_row_history
    AFTER UPDATE OR DELETE ON club
    FOR EACH ROW EXECUTE FUNCTION record_row_history('term', 'id');

CREATE TRIGGER mp_row_history
    AFTER UPDATE OR DELETE ON mp
    FOR EACH ROW EXECUTE FUNCTION record_row_history('term', 'id');

CREATE TRIGGER print_row_history
    AFTER UPDATE OR DELETE ON print
    FOR EACH ROW EXECUTE FUNCTION record_row_history('term', 'number');

CREATE TRIGGER interpellation_row_history
    AFTER UPDATE OR DELETE ON interpellation
    FOR EACH ROW EXECUTE FUNCTION record_row_history('term', 'num');

-- Not the primary key: seq may change, key does not. Prolongations have no key ({"key": null}).
CREATE TRIGGER interpellation_reply_row_history
    AFTER UPDATE OR DELETE ON interpellation_reply
    FOR EACH ROW EXECUTE FUNCTION record_row_history('term', 'num', 'key');
