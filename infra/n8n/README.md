# Kunkor — n8n Local Dev Staging

**Environment type:** `LOCAL_DEV_STAGING` (not production).  
**Scope:** ابزار اتوماسیون داخلی — بدون دسترسی به دیتابیس اصلی Kunkor یا جداول دانش‌آموزان.

---

## ۱. پیش‌نیازها

- **Docker Desktop** (یا OrbStack / Colima) فعال روی Mac  
- `docker compose` نسخه ۲.۲۰+  
- حداقل ۲ GiB حافظه خالی

## ۲. راه‌اندازی سریع

```bash
cd /Users/sarasa/kunkor/infra/n8n

# ۱. کپی فایل متغیرها (فقط .env.n8n.example در Git است)
cp .env.n8n.example .env.n8n

# ۲. شروع سرویس‌ها (build تصویر mock هم انجام می‌شود)
docker compose -f docker-compose.n8n.yml up -d --build

# ۳. بررسی سلامت
docker compose -f docker-compose.n8n.yml ps

# ۴. اجرای چک‌لیست پذیرش
bash ../../scripts/n8n/verify_n8n_env.sh

# ۵. توقف (پایگاه داده باقی می‌ماند)
docker compose -f docker-compose.n8n.yml down
# ۵ب. توقف + حذف volume (تخریبی!)
docker compose -f docker-compose.n8n.yml down -v
```

## ۳. دسترسی

| سرویس | آدرس | توضیح |
|-------|-------|-------|
| n8n Editor | http://127.0.0.1:5679 | فقط loopback — بدون دسترسی خارجی (پورت host از طریق `N8N_HOST_PORT` قابل تغییر است) |
| AI Gateway Mock | http://127.0.0.1:8080/v1 | شبیه‌ساز OpenAI-compatible (`/v1/models`, `/v1/chat/completions`, `/healthz`) |
| n8n DB | `n8n-db:5432` | فقط داخل شبکه `kunkor-n8n-net` — بدون پورت exposed |

> **نکته پورت:** سرویس n8n به‌صورت پیش‌فرض روی پورت host `5679` bind می‌شود تا با
> سایر کانتینرهای n8n (مثلاً `copy-trading-n8n-1` روی `5678`) تداخل نداشته باشد.
> در صورت نیاز، `N8N_HOST_PORT` را در `.env.n8n` تغییر دهید.

## ۴. سوئیچ به 9router

پس از دریافت تأیید مالک:

1. در `.env.n8n` خط زیر را از کامنت خارج کنید:
   ```
   AI_GATEWAY_URL=http://host.docker.internal:20128/v1
   ```
2. خط `AI_GATEWAY_URL=http://ai-gateway-mock:8080/v1` را کامنت کنید.
3. سرویس `ai-gateway-mock` را غیرفعال نگه دارید یا از compose حذف کنید (اختیاری).
4. `docker compose -f docker-compose.n8n.yml up -d n8n`

> **چرا `host.docker.internal` و نه `127.0.0.1`؟**
> `9router` روی **میزبان macOS** اجرا می‌شود، نه داخل کانتینر n8n. از دید داخل
> کانتینر، `127.0.0.1` یعنی loopback خودِ کانتینر و درخواست‌ها به کانتینر برمی‌گردند.
> `host.docker.internal` روی Docker Desktop خودکار resolve می‌شود؛ روی Linux/VPS هم
> با `extra_hosts: ["host.docker.internal:host-gateway"]` که در
> `docker-compose.n8n.yml` برای سرویس `n8n` تنظیم شده، سازگار است.

## ۵. محدودیت‌های اجرا روی Mac

- پورت n8n **فقط روی `127.0.0.1`** — هرگز در `0.0.0.0` expose نشود.
- `N8N_ENCRYPTION_KEY` باید ثابت بماند — تغییر آن باعث رمزگشایی‌ناپذیری credentialهای n8n می‌شود.
- Secretها در Credentialهای n8n (داخل `n8n-db`) ذخیره شوند، نه در JSON ورک‌فلو یا Git.
- Volume `kunkor-n8n-pg-data` مخصوص توسعه محلی است — در محیط تولید حتماً backup برنامه‌ریزی‌شده تنظیم کنید.

## ۶. ورک‌فلوهای موجود

| فایل | هدف |
|------|-----|
| `00_global_error_handler.json` | ثبت ساختاریافته خطاها بدون PII/Secret |
| `01_kunkor_backend_bridge.json` | Webhook + Auth + Schema Validation + Idempotency-Key |
| `02_ai_gateway_adapter_mock.json` | فراخوانی `AI_GATEWAY_URL` با Timeout و Retry روی 429 |
| `03_human_approval_notification_template.json` | الگوی اعلان و توقف برای تأیید انسانی |

مسیر ورک‌فلوها: `../../automation/n8n/workflows/`

## ۷. اسکریپت‌های عملیاتی

در `../../scripts/n8n/`:

- `export_workflows.sh` — خروجی ورک‌فلوها از n8n به JSON (بدون Credential)
- `import_workflows.sh` — وارد کردن ورک‌فلوها به n8n (از طریق CLI `n8n import:workflow`)
- `backup_n8n_db.sh` — بکاپ واقعی n8n-db با pg_dump (gzip، تاریخ‌دار)
- `restore_n8n_db.sh` — بازیابی از فایل بکاپ
- `verify_n8n_env.sh` / `verify_n8n_env.py` — چک‌لیست پذیرش خودکار (با برچسب VERIFIED/REFUTED/UNTESTED)

## ۸. امنیت

- **هرگز** Secret در Git. `.env.n8n` در `.gitignore` است (Gitleaks در CI کنترل می‌کند).
- **هرگز** n8n را به `0.0.0.0` expose نکنید.
- ورک‌فلوها باید `Idempotency-Key` برای درخواست‌های تکرارشونده تولید کنند.
- هرگز PII (نام، تلفن، Telegram ID) را در ورک‌فلو لاگ نکنید.
- هیچ ورک‌فلویی حق دور زدن RBAC/Consent/Validator Backend را ندارد؛ تنها مسیر ارتباط، APIهای احرازشده FastAPI است.
