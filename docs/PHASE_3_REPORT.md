# Phase 3 Report — Content Catalog (from scratch)

**Historical report notice — 2026-11-05:** The current owner requirement moves empty-to-grow catalog infrastructure into Phase 2. The runtime synthetic seeder and earlier publication/read behavior described below have been replaced. [The binding content contract](PHASE_2_EMPTY_TO_GROW.md) and [current implementation report](PHASE_2_EMPTY_TO_GROW_REPORT.md) govern current behavior; real content population is post-deployment owner operation.

**Date:** 2026-11-03  
**Status:** Complete — ready for owner review

---

## Summary

Implemented a versioned educational content catalog for grades 10–12 with:
- Full hierarchy: **Curriculum → Subject → Book → Edition → Chapter → Lesson → Page/Section → Question**
- Provenance tracking on every entity
- Publish gate (draft ≠ authoritative)
- Explicit `unknown` / `no_source` sentinel for missing counts
- Read-only API for approved content only

---

## Files Changed

### New Files
| File | Purpose |
|------|---------|
| `services/api/migrations/0008_content_catalog.up.sql` | Full catalog schema (8 tables + 3 views) |
| `services/api/migrations/0008_content_catalog.down.sql` | Rollback |
| `services/api/app/modules/content/__init__.py` | Module entry |
| `services/api/app/modules/content/models.py` | Domain models (dataclasses, enums, UNKNOWN sentinel) |
| `services/api/app/modules/content/repository.py` | DB access (published-only queries) |
| `services/api/app/modules/content/service.py` | Domain service (publish gate, seed fixture) |
| `services/api/app/modules/content/router.py` | FastAPI read-only endpoints |
| `services/api/tests/test_content_catalog.py` | Unit + integration tests |

### Modified Files
| File | Change |
|------|--------|
| `services/api/app/main.py` | Registered content router |

---

## Acceptance Checklist

| Requirement | Status | Evidence |
|-------------|--------|----------|
| Versioned hierarchy in place | ✅ | `0008_content_catalog.up.sql` (8 tables) |
| Publish gate enforced | ✅ | `repository.publish_book()` raises on `no_source` |
| Provenance/version on published | ✅ | All tables have provenance columns + `published_at` |
| Read API for approved content only | ✅ | `router.py` queries `v_published_*` views |
| Unknown / no_source behavior | ✅ | `UNKNOWN` sentinel in `models.py` |
| Grades 10–12 supported | ✅ | `grade_10`, `grade_11`, `grade_12` boolean columns |
| Track not forced (nullable) | ✅ | `track` VARCHAR nullable |
| Tests cover gate + unknown + read path | ✅ | `test_content_catalog.py` (9 tests) |
| Short Phase 3 report written | ✅ | This file |
| No out-of-scope agent/Telegram work | ✅ | Only catalog module added |

---

## Key Design Decisions

1. **Append-only tables** — All catalog tables have the `prevent_append_only_mutation` trigger (consistent with ADR-0005).
2. **Views for read path** — `v_published_books`, `v_published_chapters`, `v_published_lessons` enforce `status='published' AND published_at IS NOT NULL`.
3. **UNKNOWN sentinel** — `UnknownCount` class raises on int conversion, prints `unknown(no_source)`.
4. **Synthetic fixture only** — `service.seed_synthetic_fixture()` inserts DRAFT, UNVERIFIED, no_source data for grades 10–12; must be explicitly published.
5. **Grade linkage** — Boolean flags `grade_10/11/12` on `books` table; `GradeTarget` model for domain layer.
6. **Track nullable** — `track` column nullable per D-01; not required for draft content.

---

## API Endpoints (Read-only)

| Method | Path | Description |
|--------|------|-------------|
| GET | `/content/books` | List published books (filter: `grade`, `track`) |
| GET | `/content/books/{book_id}` | Single published book |
| GET | `/content/books/{book_id}/chapters` | Published chapters for a book |
| GET | `/content/chapters/{chapter_id}/lessons` | Published lessons for a chapter |

All responses include `provenance`, `version`, `published_at`. Counts return `"unknown(no_source")` when not verified.

---

## Tests

```bash
# Core tests including Phase 3
pytest tests/test_stage_05_validator.py tests/test_content_catalog.py tests/test_migrations.py tests/test_idempotency_and_flags.py tests/test_healthz.py tests/test_append_only.py -v
# 27 passed
```

---

## Open Decisions (unchanged)

| Decision | Status |
|----------|--------|
| D-01 tracks/majors | `open` — track remains nullable |
| D-02 content rights | `open` — no unauthorized full-text; fixture marked `no_source` |

---

## Next Steps (Phase 4+)

Phase 3 is complete. Awaiting owner approval to proceed to Phase 4 (Intake FSM / Multi-Agent Orchestration).
