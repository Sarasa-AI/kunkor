# دفتر تصمیم‌ها — Kunkor

وضعیت‌ها: `open` | `proposed` | `decided` | `superseded`

## D-18 — مجوز Stage 5: مشاورهای موازی + Supervisor benchmark، و اتوماسیون n8n/MCP از مسیر APIهای بک‌اند (decided)

- **تاریخ:** ۲۰۲۶-۱۲-۱۸ · **وضعیت:** `decided` · تأیید صریح مالک (هر PR جداگانه گیت می‌شود)
- **زمینه:** Stage 4 فقط زیرساخت محدود برنامه‌ریزی را تحویل داد: دو استراتژی `provider`/`priority` و انتخاب با `max()` سه‌مؤلفه‌ای در `services/api/app/ai/orchestration.py`. فاز ۸ نقشه‌راه (Supervisor و ارزیابی) و اتوماسیون محلی n8n بدون مجوز صریح مانده بودند. این تصمیم دامنهٔ Stage 5 را می‌بندد و مرز آن را با D-05 روشن می‌کند.
- **تصمیم ۱ — مجوز TASK-S5-01 (مشاورهای موازی + Supervisor با Benchmark):** اورکستراتور موجود می‌تواند چند مشاور موازی (fan-out با `asyncio.gather`، timeout و بودجهٔ هر مشاور) را اجرا کند و یک Supervisor امتیازدهی/انتخاب قابل‌ردیابی انجام دهد. مبنای معماری: ADR-0009 §2.1 (هفت نقش، از جمله چند مشاور برنامه‌ریزی و Supervisor/Evaluator)، §2.7 (هر مشاور و Supervisor باید موارد ارزیابی مستقل داشته باشند؛ Supervisor تنها با اثبات «کیفیت انتخاب» روی موارد بازبینی‌شده معتبر است)، §7 (معیارهای پذیرش)، ADR-6:30 (ثبت model/provider version در هر AgentRun و SupervisorDecision)، و ADR-4 (اعتبارسنجی قطعی؛ Supervisor نمی‌تواند Validator را بایپس کند).
- **تصمیم ۲ — مجوز TASK-S5-02 (لایهٔ اتوماسیون n8n از طریق APIهای بک‌اند احراز هویت‌شده + `kunkor-operations-mcp`):** یک لایهٔ اتوماسیون محلی n8n و یک آداپتور `kunkor-operations-mcp` **داخل همان مونولیت** (نه میکروسرویس) مجاز است، مشروط به اینکه فقط APIهای بک‌اندِ احراز هویت‌شده و با دامنهٔ محدود را صدا بزنند. شواهد محیط n8n محلی: `docs/audit/N8N_ENV_VERIFICATION_REPORT.md`. چهار ورک‌فلوی موجود در `automation/n8n/workflows/` امروز `/api/v1/admin/*` و `/healthz` را با `ADMIN_API_KEY` مشترک صدا می‌زنند؛ TASK-S5-02 باید آن‌ها را به یک **اعتبارنامهٔ عملیاتی محدود (scoped operations credential)** با کمترین اختیار منتقل کند و کلید admin در credentialهای n8n قرار نگیرد.
- **پنج مرز حاکمیت (قفل‌شده):** مالکیت Data / Decision / Permission / Integration / Automation همگی در **FastAPI + PostgreSQL** باقی می‌ماند. لایهٔ اتوماسیون (n8n و آداپتور MCP) فقط **پیشنهاددهنده** است، **نویسندهٔ DB نیست** و **فقط فراخوان API** است؛ **صفر دسترسی مستقیم به دیتابیس دانش‌آموز**، صفر دور زدن سرویس‌های دامنه، و صفر PII دانش‌آموز در payload ورک‌فلو/لاگ. احراز هویت و مجوز همچنان روی بک‌اند است.
- **D-14 پذیرفته نمی‌شود:** تصمیم D-14 (شاخه‌های محلی و ادغام‌نشدهٔ `feat/multi-agent-org*`، ۴۷ کامیت عقب‌تر از `main`) مبنای این مجوز نیست و اتخاذ نمی‌شود. آن شاخه‌ها فقط مادهٔ خام برای بازنویسی/پورت مسیرمحور روی `main` هستند؛ ادغام مستقیم ممنوع است چون فایل‌های S4 (از جمله `apps/web/src/app/student/*` و مهاجرت‌های 0012..0017) را حذف می‌کنند.
- **خارج از دامنه / معلق:** تأمین VPS و میزبانی (D-05) تا آماده‌شدن بودجه معلق است؛ ابتدا Local Staging محلی (`docker-compose.local.yml`). تماس زندهٔ 9router و Telegram تا مجوز جداگانه خاموش می‌ماند (`NINEROUTER_ENABLED=false`, `TELEGRAM_DELIVERY_ENABLED=false`)؛ فعال‌سازی زندهٔ اتوماسیون نیز گیت مالک جداگانه دارد. D-16 و D-17 بدون تغییر می‌مانند.
- **شواهد:** `services/api/app/ai/orchestration.py` (خط پایهٔ Stage 4) · `docs/STAGE_EXECUTION_REPORT.md` (Stage 4) · `docs/audit/N8N_ENV_VERIFICATION_REPORT.md` · `infra/n8n/docker-compose.n8n.yml` · `automation/n8n/workflows/` · `docs/adr/ADR-0009.md` §2.1/§2.7/§7.

---

## D-13 — Empty-to-grow content infrastructure (decided)

- Date: 2026-11-05; explicit owner requirement.
- Phase 2 must deliver functional owner-managed content infrastructure with an empty catalog. No real educational content or minimum catalog size is a development, acceptance, deployment, or unrelated capability activation gate.
- Resources and smaller units are saved as incomplete drafts and reviewed, approved, published, rejected, or archived independently. Parent/catalog completeness is not a publication prerequisite.
- Student and trusted-agent reads require explicit owner approval, publication, and active usage rights. Missing content yields empty results or an awaiting-content state, never fabricated content.
- Synthetic educational fixtures exist exclusively in automated tests. No runtime content seed or synthetic fallback catalog.
- Binding contract and ten acceptance requirements: [PHASE_2_EMPTY_TO_GROW.md](PHASE_2_EMPTY_TO_GROW.md).

---

## D-17 — بستن مرحلهٔ ۲ و مرز صریح با اقلام معوق (decided)

- **تاریخ:** ۲۰۲۶-۱۲-۱۲ · **وضعیت:** `decided` · تأیید صریح مالک
- **زمینه:** دو تعریف ناسازگار از «مرحلهٔ ۲» در اسناد وجود داشت. `ROADMAP_10_PHASES_MVP.md` مرحلهٔ ۲ را «هویت، امنیت، پروفایل + زیرساخت محتوای مالک» تعریف می‌کند، در حالی که سند معماری سطح‌بالا زمان‌بند چک‌این روزانه و ارتباط با والدین را نیز در همین مرحله فهرست می‌کند. این ابهام پیش از ورود به مرحلهٔ ۳ باید صریح می‌شد.
- **تصمیم (گزینهٔ ب — هم‌راستا با معیار خروج Roadmap v2.1):** مرحلهٔ ۲ تنها پس از تأیید مالک و اثبات انطباق `D-16` روی `main`، علاوه بر ادغام `TASK-S2-01` و `TASK-S2-02`، **بسته** محسوب می‌شود. دامنهٔ پذیرفته‌شدهٔ مرحلهٔ ۲:
  - `TASK-S2-01` — تحلیل قطعی تأخیر و انحراف روی شواهد append-only؛
  - `TASK-S2-02` — بازنگری نسخه‌دار با diff ساختاری و تاریخ فقط‌افزودنی؛
  - `D-16` — دروازه‌بندی بازنگری خودکار بر پایهٔ کمینه شواهد.
- **اقلام معوق (خارج از مرحلهٔ ۲، به‌صراحت):**
  - `TASK-S2.5-01` — زمان‌بند چک‌این روزانه و یادآورها. **وضعیت: پیاده‌سازی نشده.** در کد هیچ scheduler/reminder/cron وجود ندارد.
  - `TASK-S2.5-02` — کانال ارتباط با والدین (endpoint و مسیر تحویل). **وضعیت: پیاده‌سازی نشده.** تنها یک فیلد بولین `guardian_consent` روی پروفایل وجود دارد؛ هیچ مسیر تحویل یا endpoint والدین ساخته نشده است. اجرای این مورد به فعال‌سازی مجدد سیاست رضایت سرپرست مشروط است.
- **معیار بازگشت:** این دو مورد تا پیش از راه‌اندازی (pre-launch) و پس از مرحلهٔ ۳ باید تعیین تکلیف شوند؛ بسته‌شدن مرحلهٔ ۲ به‌معنای حذف آن‌ها نیست.
- **صداقت گزارش:** بستن مرحلهٔ ۲ بر پایهٔ معیار خروج نقشه‌راه انجام شده است، نه بر پایهٔ این ادعا که همهٔ اقلام سند معماری پیاده شده‌اند. آن دو قلم هنوز وجود ندارند و در همین سند به‌عنوان معوق ثبت شده‌اند.
- **شواهد:** `docs/reports/TASK_S2_01_LAG_DEVIATION_ANALYSIS.md` · `docs/reports/TASK_S2_02_VERSIONED_REVISION.md` · اجرای CI روی `main` در `6f06e30` (`433 passed`).

---

## D-16 — کمینه شواهد و دروازه‌بندی بازنگری خودکار (decided)

- **تاریخ:** ۲۰۲۶-۱۲-۱۲ · **وضعیت:** `decided` · تأیید صریح مالک
- **زمینه:** پیش از این هر گزارش پیشرفت روزانه بی‌قید و شرط یک نسخهٔ جدید برنامه می‌ساخت. یک روز داده یا یک گزارش ناقص می‌توانست برنامه را بازنویسی کند، بدون آنکه شواهد کافی برای چنین تصمیمی وجود داشته باشد.
- **تصمیم ۱ (کمینه شواهد):** تحلیل استمرار تا زمانی که شواهد کافی نباشد، طبقه‌بندی تأخیر را **صادر نمی‌کند**. شرایط ناکافی بودن شواهد:
  - هیچ لاگی ثبت نشده باشد؛
  - تعداد روزهای قابل‌استفاده کمتر از `MIN_OBSERVATION_DAYS = 2` باشد (روزهای تقویمی متمایز بر اساس UTC، نه تعداد گزارش‌ها)؛
  - هر ردیف فاقد `completed_units`، `missed_units` یا `duration_spent_minutes` باشد (پوشش فیلدهای الزامی باید ۱٫۰ باشد).
- **تصمیم ۲ (دروازه‌بندی بازنگری خودکار):** بازنگری خودکار تنها زمانی انجام می‌شود که هم‌زمان `evidence_state == "sufficient"` و `revision_recommended == True` باشد. `revision_recommended` تنها برای `significant_lag` یا `critical_lag` صادر می‌شود. در نتیجه:
  - شواهد ناکافی ⇒ بدون بازنگری؛
  - `on_track` یا `mild_lag` ⇒ بدون بازنگری؛
  - `significant_lag` / `critical_lag` با شواهد کافی ⇒ بازنگری.
- **دو مسیر مجاز برای نسخهٔ جدید (تفکیک پیشرفت از جبران):** تنها دو دلیل می‌تواند نسخهٔ جدید بسازد و این دو در ممیزی و diff ساختاری صریحاً از هم جدا ثبت می‌شوند:
  - `lag_remediation` — همان مسیر دروازه‌بندی‌شدهٔ تصمیم ۲: فقط با شواهد کافی و `revision_recommended == True`.
  - `curriculum_progression` — وقتی **همهٔ** واحدهای برنامهٔ فعال به‌صورت تجمعی تکمیل شده باشند، دانش‌آموز به محتوای بعدی نیاز دارد. این «جبران» نیست، «پیشروی» است.
  - **دلیل این تفکیک:** خوانش تحت‌اللفظی «فقط در تأخیر بازنگری کن» دانش‌آموزی را که ۱۰۰٪ برنامه را انجام داده و `on_track` است بدون محتوای جدید رها می‌کرد. تصمیم ۲ برای بازنگری *جبرانی* است، نه برای جلوگیری از پیشرفت.
  - **آنچه همچنان ممنوع است:** در میانهٔ برنامه، روزهای `on_track` یا `mild_lag` و همچنین شواهد ناکافی، هیچ بازنگری خودکاری تولید نمی‌کنند. `curriculum_progression` تنها زمانی فعال می‌شود که واقعاً هیچ واحد تکمیل‌نشده‌ای در برنامهٔ فعال باقی نمانده باشد.
- **پنجرهٔ شواهد تأخیر:** فقط گزارش‌های متعلق به همان دانش‌آموز و نسخهٔ فعال، از زمان ایجاد آن نسخه؛ گزارش‌های نسخهٔ قبل باقی می‌مانند ولی در امتیاز تأخیر نسخهٔ جدید دخالت ندارند. تکمیل تجمعی واحدها برای `curriculum_progression` همچنان از تاریخچه خوانده می‌شود.
- **ثبت پیشرفت همیشه انجام می‌شود.** این تصمیم فقط تولید نسخهٔ جدید برنامه را مشروط می‌کند؛ لاگ پیشرفت ماهیتاً append-only است و هرگز دور ریخته نمی‌شود (ADR-5).
- **باندهای قطعی:** `≥0.85 on_track` · `≥0.60 mild_lag` · `≥0.30 significant_lag` · در غیر این صورت `critical_lag`. آستانهٔ انحراف زمانی ۱۰٪ است.
- **مسیر دستی:** درخواست بازنگری دستی (در صورت وجود در قرارداد API) از این دروازه مستثنی است و باید صریح و قابل‌ردیابی بماند.
- **تضمین‌ها:** نبود شواهد هرگز به حدس تبدیل نمی‌شود؛ هیچ فراخوانی خروجی مدل/تلگرام برای تصمیم بازنگری لازم نیست؛ ایزوله‌سازی `student_id` اجباری است و ردیف متعلق به دانش‌آموز دیگر باعث خطا می‌شود.
- **واگرایی برچسب تاریخی `D-08`:** در دفتر تصمیم‌های این مخزن، `D-08` به «Gamification & Rewards → Basic streaks» (`proposed`) اشاره دارد، نه «measurement readiness». این واگرایی ثبت می‌شود و `D-08` **تغییر نام یا بازشماره‌گذاری نمی‌شود**؛ سیاست اندازه‌گیری تحت همین `D-16` تعریف شده است.
- **شواهد:** `services/api/app/engines/adherence.py` · `services/api/tests/test_s2_01_adherence_analysis.py` · `docs/reports/TASK_S2_01_LAG_DEVIATION_ANALYSIS.md`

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
- **تعویق (D-18، ۲۰۲۶-۱۲-۱۸):** تأمین VPS تا آماده‌شدن بودجه معلق است؛ ابتدا Local Staging روی میزبان محلی (`docker-compose.local.yml`, `docs/LOCAL_STAGING.md`) بالا می‌آید. وضعیت `open` می‌ماند.

### D-07 — نقش AI در تصمیم
- AI پیشنهاددهنده؛ Engine اعتبارسنج قیود سخت
- **وضعیت:** `decided` (هم‌راستا با ADR-0009)

---

## تاریخچه کوتاه

| کد | موضوع | وضعیت |
|----|--------|--------|
| D-10 | Vision Reset اولیه | `superseded` توسط D-12 |
| D-18 | Stage 5: مشاورهای موازی + Supervisor benchmark و اتوماسیون n8n/MCP از API بک‌اند | `decided` |
| D-15 | ترمیم طرح قطعی و آفلاین (TASK-S1 deviation) | `decided` |
| D-16 | کمینه شواهد و دروازه‌بندی بازنگری خودکار (TASK-S2) | `decided` |
| D-17 | بستن مرحلهٔ ۲ و مرز اقلام معوق (S2.5-01/02) | `decided` |
| D-12 | Multi-Agent + دهم تا دوازدهم | `decided` |

---

## ADRهای فعال

| ADR | موضوع |
|-----|--------|
| ADR-0009 | معماری Multi-Agent و Controlled Autonomy |
| ADR-4 | تفکیک استدلال AI و اعتبارسنجی قطعی |
| ADR-6 | Provider abstraction + AI به‌عنوان وابستگی اصلی با Fallback |

اصول حفظ‌شده از معماری قبلی: Modular Monolith · مجوز بک‌اند · student isolation · شواهد/نسخه‌بندی append-oriented.
