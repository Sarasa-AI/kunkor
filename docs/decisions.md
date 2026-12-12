# دفتر تصمیم‌ها — Kunkor

وضعیت‌ها: `open` | `proposed` | `decided` | `superseded`

## D-13 — Empty-to-grow content infrastructure (decided)

- Date: 2026-11-05; explicit owner requirement.
- Phase 2 must deliver functional owner-managed content infrastructure with an empty catalog. No real educational content or minimum catalog size is a development, acceptance, deployment, or unrelated capability activation gate.
- Resources and smaller units are saved as incomplete drafts and reviewed, approved, published, rejected, or archived independently. Parent/catalog completeness is not a publication prerequisite.
- Student and trusted-agent reads require explicit owner approval, publication, and active usage rights. Missing content yields empty results or an awaiting-content state, never fabricated content.
- Synthetic educational fixtures exist exclusively in automated tests. No runtime content seed or synthetic fallback catalog.
- Binding contract and ten acceptance requirements: [PHASE_2_EMPTY_TO_GROW.md](PHASE_2_EMPTY_TO_GROW.md).

---

## D-15 — ترمیم طرح: fallback قطعی و آفلاین (decided)

- **تاریخ:** ۲۰۲۶-۱۲-۱۲ · **وضعیت:** `decided` · تأیید صریح مالک
- **زمینه:** TASK-S1 خواستار «حداکثر ۲ تلاش ترمیم محدود» برای طرح‌های نامعتبر است. پیاده‌سازی فعلی یک fallback قطعی محلی دارد، نه دو تلاش مدل‌محور.
- **تصمیم:** ترمیم نامعتبر به‌صورت **قطعی و آفلاین** انجام می‌شود. اگر `DeterministicValidator` پیشنهاد را رد کند، `DeterministicRuleFallbackPlanner` یک طرح جانشین می‌سازد و همان Validator آن را دوباره اعتبارسنجی می‌کند. هیچ فراخوانی شبکه‌ای دوم انجام نمی‌شود.
- **کران (bounded):** حداکثر **یک** تلاش ترمیم محلی پس از تلاش اولیه. اگر fallback هم نامعتبر باشد یا هیچ منبع معتبری جا نشود، `TrustedContentUnavailable` بالا می‌رود و طرحی ساخته نمی‌شود؛ هیچ حلقه بی‌پایانی وجود ندارد.
- **انحراف مستند از متن TASK-S1:** «۲ تلاش ترمیم» به «۱ تلاش ترمیم قطعی» کاهش یافته است. دلیل: افزایش تلاش مدل‌محور به تماس زندهٔ `9router`، سقف هزینه و مجوز جداگانه نیاز دارد و در وضعیت فعلی فعال نیست.
- **پیش‌شرط بازگشت:** ترمیم مدل‌محور با ۲ تلاش تنها با مجوز صریح مالک برای تماس زندهٔ `9router`، سقف توکن/هزینه و payload سنتتیک بدون PII مجاز است. تا آن زمان این گزینه `open` نمی‌شود.
- **تضمین‌ها:** قطعیت (ورودی یکسان ⇒ خروجی یکسان)، صفر تماس خروجی، ترتیب و مجموع مدت حفظ می‌شود، و Validator همچنان مرجع نهایی است (D-07).
- **شواهد:** `services/api/tests/test_s1_repair_policy.py` · `docs/reports/TASK_S1_DETERMINISTIC_REPAIR_DECISION.md`

---

## D-12 — جهت محصول و معماری (قطعی)

- **تاریخ:** ۲۰۲۶-۱۱-۰۳
- **وضعیت:** `decided`

| محور | تصمیم |
|------|--------|
| محدوده | پایه‌های **۱۰، ۱۱ و ۱۲** (سه سال دبیرستان) |
| خودمختاری | Full با کنترل نوشتن |
| Multi-Agent | از ابتدا |
| بانک محتوا | از صفر؛ LLM منبع شمارش صفحه/تست نیست |

**اصل:** Agent پیشنهاد می‌دهد؛ سرویس دامنه + Validator اعمال می‌کند.

**اسناد:** ADR-0009 · vision.md · ROADMAP_10_PHASES_MVP.md

---

## تصمیم‌های باز مهم

### D-01 — رشته / شاخه تحصیلی
- پوشش ریاضی، تجربی، انسانی برای هر پایه
- **وضعیت:** `open`
- تا تأیید: seed قطعی رشته‌محور ساخته نشود

### D-02 — حقوق و مجوز محتوا
- Rights are enforced per item independently of availability. Incomplete unverified metadata may be saved as drafts; trusted use requires owner approval, publication, and active usage rights. Empty-catalog infrastructure has no content-population or catalog-wide license approval prerequisite (D-13).
- **وضعیت:** `open`

### D-05 — میزبانی و زیرساخت
- **وضعیت:** `open` — معماری قابل‌انتقال

### D-07 — نقش AI در تصمیم
- AI پیشنهاددهنده؛ Engine اعتبارسنج قیود سخت
- **وضعیت:** `decided` (هم‌راستا با ADR-0009)

---

## تاریخچه کوتاه

| کد | موضوع | وضعیت |
|----|--------|--------|
| D-10 | Vision Reset اولیه | `superseded` توسط D-12 |
| D-15 | ترمیم طرح قطعی و آفلاین (TASK-S1 deviation) | `decided` |
| D-12 | Multi-Agent + دهم تا دوازدهم | `decided` |

---

## ADRهای فعال

| ADR | موضوع |
|-----|--------|
| ADR-0009 | معماری Multi-Agent و Controlled Autonomy |
| ADR-4 | تفکیک استدلال AI و اعتبارسنجی قطعی |
| ADR-6 | Provider abstraction + AI به‌عنوان وابستگی اصلی با Fallback |

اصول حفظ‌شده از معماری قبلی: Modular Monolith · مجوز بک‌اند · student isolation · شواهد/نسخه‌بندی append-oriented.
