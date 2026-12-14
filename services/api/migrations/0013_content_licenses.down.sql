-- Refuse lossy downgrade when normalized rights have been recorded.
DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM content_licenses) THEN
        RAISE EXCEPTION 'Cannot downgrade while normalized content licenses exist';
    END IF;
END;
$$;

CREATE OR REPLACE VIEW v_trusted_content_units AS
SELECT u.* FROM v_content_units u JOIN books b ON b.id = u.book_id
WHERE u.status = 'published' AND u.published_at IS NOT NULL
  AND u.approved_at IS NOT NULL AND NULLIF(BTRIM(u.approved_by), '') IS NOT NULL
  AND u.provenance_verification_status = 'verified'
  AND u.provenance_source NOT IN ('no_source','local_synthetic_fixture')
  AND NULLIF(BTRIM(u.provenance_reference), '') IS NOT NULL
  AND NULLIF(BTRIM(u.provenance_license_id), '') IS NOT NULL
  AND NULLIF(BTRIM(u.provenance_rights_statement), '') IS NOT NULL
  AND u.license_active AND NOT u.ancestor_hidden
  AND b.status NOT IN ('archived','rejected','superseded');

CREATE OR REPLACE VIEW v_published_books AS
SELECT b.id, b.title, b.publisher, b.edition, b.grade_10, b.grade_11, b.grade_12, b.track,
       b.provenance_source, b.provenance_reference, b.provenance_license_id,
       b.provenance_rights_statement, b.provenance_verified_by, b.provenance_verified_at,
       b.provenance_verification_status, b.provenance_notes, b.page_count, b.version,
       b.published_at,
       (SELECT COUNT(*) FROM v_trusted_content_units u
        WHERE u.book_id = b.id AND u.kind = 'chapter') AS chapter_count
FROM books b WHERE b.status = 'published' AND b.published_at IS NOT NULL
  AND b.approved_at IS NOT NULL AND NULLIF(BTRIM(b.approved_by), '') IS NOT NULL
  AND b.provenance_verification_status = 'verified'
  AND b.provenance_source NOT IN ('no_source','local_synthetic_fixture')
  AND NULLIF(BTRIM(b.provenance_reference), '') IS NOT NULL
  AND NULLIF(BTRIM(b.provenance_license_id), '') IS NOT NULL
  AND NULLIF(BTRIM(b.provenance_rights_statement), '') IS NOT NULL AND b.license_active;

DROP VIEW v_content_unit_license_refs;

DO $$
DECLARE
    relation TEXT;
BEGIN
    FOREACH relation IN ARRAY ARRAY[
        'curricula', 'subjects', 'books', 'editions', 'chapters', 'lessons', 'page_sections',
        'questions'
    ] LOOP
        EXECUTE format('DROP TRIGGER trg_catalog_license_publication ON %I', relation);
        EXECUTE format('ALTER TABLE %I DROP COLUMN license_ref', relation);
    END LOOP;
END;
$$;
DROP FUNCTION guard_catalog_license_on_publication();
DROP TABLE content_licenses;
