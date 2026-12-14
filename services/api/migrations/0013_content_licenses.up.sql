CREATE TABLE content_licenses (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    name VARCHAR(200) NOT NULL CHECK (BTRIM(name) <> ''),
    rights_statement TEXT NOT NULL CHECK (BTRIM(rights_statement) <> ''),
    source_reference VARCHAR(500) NOT NULL CHECK (BTRIM(source_reference) <> ''),
    can_process BOOLEAN NOT NULL DEFAULT FALSE,
    can_display BOOLEAN NOT NULL DEFAULT FALSE,
    is_active BOOLEAN NOT NULL DEFAULT FALSE,
    created_by TEXT NOT NULL,
    updated_by TEXT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TRIGGER trg_content_licenses_audit AFTER INSERT OR UPDATE OR DELETE ON content_licenses
FOR EACH ROW EXECUTE FUNCTION audit_content_change();

-- Optional at every level. The existing owner-reviewed metadata grant is not backfilled.
DO $$
DECLARE
    relation TEXT;
BEGIN
    FOREACH relation IN ARRAY ARRAY[
        'curricula', 'subjects', 'books', 'editions', 'chapters', 'lessons', 'page_sections',
        'questions'
    ] LOOP
        EXECUTE format(
            'ALTER TABLE %I ADD COLUMN license_ref UUID REFERENCES content_licenses(id)', relation
        );
    END LOOP;
END;
$$;

CREATE FUNCTION guard_catalog_license_on_publication() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog, public, pg_temp AS $$
DECLARE
    has_payload BOOLEAN := FALSE;
    grant_row content_licenses%ROWTYPE;
BEGIN
    IF NEW.status <> 'published' THEN
        RETURN NEW;
    END IF;
    IF TG_TABLE_NAME = 'page_sections' THEN
        has_payload := NULLIF(BTRIM(NEW.content_summary), '') IS NOT NULL;
    END IF;

    IF NEW.license_ref IS NULL THEN
        IF has_payload THEN
            RAISE EXCEPTION 'Publication of text requires a normalized content license'
                USING ERRCODE = '23514', CONSTRAINT = 'catalog_license_publication';
        END IF;
        RETURN NEW;
    END IF;

    SELECT * INTO grant_row FROM content_licenses WHERE id = NEW.license_ref FOR SHARE;
    IF NOT FOUND OR NOT grant_row.is_active THEN
        RAISE EXCEPTION 'Publication requires the referenced content license to be active'
            USING ERRCODE = '23514', CONSTRAINT = 'catalog_license_publication';
    END IF;
    IF has_payload AND NOT (grant_row.can_process AND grant_row.can_display) THEN
        RAISE EXCEPTION 'Publication of text requires processing and display rights'
            USING ERRCODE = '23514', CONSTRAINT = 'catalog_license_publication';
    END IF;
    RETURN NEW;
END;
$$;

DO $$
DECLARE
    relation TEXT;
BEGIN
    FOREACH relation IN ARRAY ARRAY[
        'curricula', 'subjects', 'books', 'editions', 'chapters', 'lessons', 'page_sections',
        'questions'
    ] LOOP
        EXECUTE format(
            'CREATE TRIGGER trg_catalog_license_publication BEFORE INSERT OR UPDATE ON %I '
            'FOR EACH ROW EXECUTE FUNCTION guard_catalog_license_on_publication()', relation
        );
    END LOOP;
END;
$$;

-- Keep student and planner row shapes unchanged. No raw section text is projected.
CREATE VIEW v_content_unit_license_refs AS
SELECT id, 'chapter'::text AS kind, license_ref FROM chapters
UNION ALL SELECT id, 'lesson', license_ref FROM lessons
UNION ALL SELECT id, unit_kind, license_ref FROM page_sections;

CREATE OR REPLACE VIEW v_trusted_content_units AS
SELECT u.* FROM v_content_units u JOIN books b ON b.id = u.book_id
JOIN v_content_unit_license_refs refs ON refs.id = u.id AND refs.kind = u.kind
LEFT JOIN content_licenses rights ON rights.id = refs.license_ref
WHERE u.status = 'published' AND u.published_at IS NOT NULL
  AND u.approved_at IS NOT NULL AND NULLIF(BTRIM(u.approved_by), '') IS NOT NULL
  AND u.provenance_verification_status = 'verified'
  AND u.provenance_source NOT IN ('no_source','local_synthetic_fixture')
  AND NULLIF(BTRIM(u.provenance_reference), '') IS NOT NULL
  AND NULLIF(BTRIM(u.provenance_license_id), '') IS NOT NULL
  AND NULLIF(BTRIM(u.provenance_rights_statement), '') IS NOT NULL
  AND u.license_active AND NOT u.ancestor_hidden
  AND b.status NOT IN ('archived','rejected','superseded')
  AND (refs.license_ref IS NULL OR rights.is_active);

CREATE OR REPLACE VIEW v_published_books AS
SELECT b.id, b.title, b.publisher, b.edition, b.grade_10, b.grade_11, b.grade_12, b.track,
       b.provenance_source, b.provenance_reference, b.provenance_license_id,
       b.provenance_rights_statement, b.provenance_verified_by, b.provenance_verified_at,
       b.provenance_verification_status, b.provenance_notes, b.page_count, b.version,
       b.published_at,
       (SELECT COUNT(*) FROM v_trusted_content_units u
        WHERE u.book_id = b.id AND u.kind = 'chapter') AS chapter_count
FROM books b LEFT JOIN content_licenses rights ON rights.id = b.license_ref
WHERE b.status = 'published' AND b.published_at IS NOT NULL
  AND b.approved_at IS NOT NULL AND NULLIF(BTRIM(b.approved_by), '') IS NOT NULL
  AND b.provenance_verification_status = 'verified'
  AND b.provenance_source NOT IN ('no_source','local_synthetic_fixture')
  AND NULLIF(BTRIM(b.provenance_reference), '') IS NOT NULL
  AND NULLIF(BTRIM(b.provenance_license_id), '') IS NOT NULL
  AND NULLIF(BTRIM(b.provenance_rights_statement), '') IS NOT NULL AND b.license_active
  AND (b.license_ref IS NULL OR rights.is_active);
