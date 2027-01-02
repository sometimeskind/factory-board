-- A parent's Order list (homelab#4908, chunk 14 of homelab#3090): the plan at the end of a
-- parent issue's body, a numbered list with a line per chunk, so that Streams can say how many
-- chunks are done and which comes next. The reconciler reads it on GitHub and reports it with
-- the issue.

-- One line: exactly its number, its text, its sub-issue's number (null while none is filed),
-- and whether it is struck and whether it is closed. The server checks the same shape and
-- bounds (`OrderLine`, factory_board/kinds.py). Both functions are called by the CHECK below as
-- the inserting tier, so they keep the default EXECUTE for PUBLIC.
CREATE FUNCTION board_order_line_ok(line jsonb) RETURNS boolean
    LANGUAGE plpgsql
    IMMUTABLE
    SET search_path = pg_catalog, pg_temp
AS $$
DECLARE
    keys CONSTANT text[] := ARRAY['number', 'text', 'sub_issue', 'struck', 'closed'];
BEGIN
    IF jsonb_typeof(line) IS DISTINCT FROM 'object' THEN
        RETURN false;
    END IF;
    IF NOT line ?& keys OR line - keys <> '{}'::jsonb THEN
        RETURN false;
    END IF;
    RETURN public.board_is_number(line -> 'number')
        AND jsonb_typeof(line -> 'text') = 'string'
        AND char_length(line ->> 'text') BETWEEN 1 AND 500
        AND (line ->> 'text') !~ '[[:cntrl:]]'
        AND (
            jsonb_typeof(line -> 'sub_issue') = 'null'
            OR public.board_is_number(line -> 'sub_issue')
        )
        AND jsonb_typeof(line -> 'struck') = 'boolean'
        AND jsonb_typeof(line -> 'closed') = 'boolean';
END
$$;

-- The list: at most 100 lines, no two with one number.
CREATE FUNCTION board_order_list_ok(lines jsonb) RETURNS boolean
    LANGUAGE plpgsql
    IMMUTABLE
    SET search_path = pg_catalog, pg_temp
AS $$
BEGIN
    IF jsonb_typeof(lines) IS DISTINCT FROM 'array' THEN
        RETURN false;
    END IF;
    IF jsonb_array_length(lines) > 100 THEN
        RETURN false;
    END IF;
    IF EXISTS (
        SELECT FROM jsonb_array_elements(lines) AS l (line)
        WHERE NOT public.board_order_line_ok(l.line)
    ) THEN
        RETURN false;
    END IF;
    RETURN (
        SELECT count(*) = count(DISTINCT l.line -> 'number')
        FROM jsonb_array_elements(lines) AS l (line)
    );
END
$$;

ALTER TABLE snapshot_issues
    -- In the list's own order. Empty for an issue with no list, one reported without the field,
    -- and the rows from before this migration.
    ADD COLUMN order_list jsonb NOT NULL DEFAULT '[]'
        CONSTRAINT snapshot_issues_order_list_ok
            CHECK (public.board_order_list_ok(order_list));

-- The reconciler inserts it with the rest of the row (0033's policy); still no UPDATE. The
-- readers' SELECT is on the whole table.
GRANT INSERT (order_list) ON snapshot_issues TO board_process;
