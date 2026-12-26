-- A refused request's target and a grant's may be up to 2,000 characters, not 200
-- (homelab#4540, chunk 1 of homelab#4535): a run asks the tool gateway for a URL or a search
-- query too, and the board keeps it whole. Still one line, still optional on a refusal and
-- required on a grant. The server's bound is `RefusedTarget` in factory_board/kinds.py.

-- The CHECK of 0041, with the new bound.
ALTER TABLE gateway_refusals
    DROP CONSTRAINT gateway_refusals_target_line,
    ADD CONSTRAINT gateway_refusals_target_line
        CHECK (char_length(target) BETWEEN 1 AND 2000 AND target !~ '[[:cntrl:]]');

-- The CHECK of 0042, with the new bound.
ALTER TABLE gateway_grants
    DROP CONSTRAINT gateway_grants_target_line,
    ADD CONSTRAINT gateway_grants_target_line
        CHECK (char_length(target) BETWEEN 1 AND 2000 AND target !~ '[[:cntrl:]]');
