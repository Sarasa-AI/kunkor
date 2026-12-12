# TASK-S3-01 — Normalized content rights

Local candidate for review, based on `6f06e3091c33f7c6fd6639d204c9af63cab9b8de` on `feat/task-s3-01-content-license`. This is not deployment or Stage 3 closure. PR #7 is independent of this branch.

## D-02 / D-13 contract

- `0013_content_licenses` adds the rights grant and a nullable UUID `license_ref` foreign key on `curricula`, `subjects`, `books`, `editions`, `chapters`, `lessons`, `page_sections`, and `questions`. No seed/backfill; `provenance_license_id` is unchanged. Rollback refuses when grant rows exist rather than discarding rights data.
- Editorial review remains per-item (`provenance_verification_status`), with the existing owner-approval and active usage-grant checks. A normalized license cannot confer editorial approval. Unlicensed drafts remain valid; metadata with no normalized reference still needs the existing reviewed legacy grant for publication. A supplied missing UUID violates the foreign key; an inactive referenced grant blocks publication and hides the referenced item from trusted reads. Grants do not inherit down the catalog hierarchy.
- The five new `GET/POST /admin/content/licenses` and `GET/PATCH/DELETE /admin/content/licenses/{license_id}` operations reuse owner-admin authentication. Writes and append-only audit are transactional; a referenced grant cannot be deleted (deactivate instead). Input cannot assign the owner role or editorial verification. The existing book and unit owner routes accept `license_ref`; the other four relations have schema coverage without new lifecycle routes.

| Field / surface | Enforcement |
| --- | --- |
| Nonblank `page_sections.content_summary` | Conservatively treated as protected text. Publication requires an active normalized grant with both `can_process` and `can_display`. Not projected to student or planner reads, or to owner audit API responses, even when both flags are set. This change adds no raw-text processing, storage API, or display endpoint. |
| Titles, curriculum/subject `description`, `lessons.learning_objectives`, page ranges/counts, exercise ranges, question counts/types/difficulty/tags/time, prerequisites | Descriptive or scheduling metadata, not book excerpts. No processing/display flag requirement; existing editorial and usage checks remain. Unknown counts stay unknown. No model-derived values or planner changes. |
| `questions` and visual content | Questions have metadata only; no question stem/answer or image/media payload column exists in the eight tables. No media permission path is claimed or activated. |

The existing shared catalog lock orders grant mutations with plan activation and outbox revalidation. License revocation is checked on reads without rewriting publication history. Changing just a content flag does not withhold independently permitted metadata.

## Verification

Disposable loopback PostgreSQL 16.15 (`postgres:16-alpine`, synthetic fixtures), Python 3.11; external integrations disabled. Compare `pytest --collect-only` with the archived base for test arithmetic; inspect `test_content_licenses.py` for the 16 added cases (CRUD/audit, five route-level denials with valid signed student identities, nullable FK coverage, publication/verification, four flag combinations, payload non-egress, revocation, and preserved data on rejected downgrade).

| Gate | Local evidence |
| --- | --- |
| Focused license suite | VERIFIED: 16 passed |
| Full `pytest` on PostgreSQL 16 | VERIFIED: 449 passed, including the backup/restore drill; 433 baseline + 16 additions, no removals |
| `make migrate-check` | VERIFIED: 13 up, 13 down, 13 up; no data loss in populated-license refusal test |
| `make authz-matrix` / `make import-check` | VERIFIED: 52 routes (47 + 5), zero import violations |
| Ruff / Mypy | VERIFIED: Ruff clean, Mypy 47 source files |

The existing `scripts/evaluate_plans.py` plus `tests/fixtures/offline_plans.json` and `test_plan_evaluation.py` are the starting point for S3-02. They are deliberately unchanged; their synthetic checks are not evidence of pedagogical or live-provider quality.
