# ۱۸. لایه واژه‌نامه تخصصی سازمان و بسط پرسش (DKH-11)

## هدف

پلتفرم باید بدون تغییر در کد هسته، برای صنایع مختلف (حقوقی، پزشکی، تولیدی، بانکی) قابل تنظیم باشد. واژه‌نامه تخصصی هر سازمان، اختصارات، کدها و مترادف‌های همان سازمان را تعریف می‌کند و پیش از جستجو، پرسش کاربر با عبارات معادل بسط داده می‌شود. تعاریف مصوب نیز به System Prompt تزریق می‌شوند تا مدل معنای اصطلاحات سازمان را درست درک کند.

**معیار پذیرش:** پس از ثبت یک اصطلاح یا کد اختصاری و مترادف آن در پنل ادمین یک سازمان، جستجوی کاربر با کد اختصاری، اسناد حاوی عبارت کامل را با امتیاز بالا بازیابی کند و این واژه‌نامه هیچ اثری روی نتایج سایر سازمان‌ها نداشته باشد.

## معماری کلی

```text
Admin (Next.js /api/glossary/*)  ──▶  Django DomainGlossary (PostgreSQL)
                                          │  POST /api/glossary/invalidate/
                                          ▼
User question ──▶ Django ──▶ FastAPI POST /api/glossary/expand/  (Redis cache, tenant-scoped)
                                          │  expanded_query + definitions
                                          ▼
              semantic_search + keyword_search + rerank + GraphRAG (expanded_query)
                                          │
                                          ▼
              POST /api/llm/ or /api/llm/stream/  (definitions → System Prompt)
```

تمام مسیرها با `tenant_id` (و اختیاری `department_id`) محدوداند. مقدار `tenant_id` همیشه از JWT کاربر گرفته می‌شود و هرگز از بدنه درخواست قابل تزریق نیست.

## ساب تسک ۱ — مدل DomainGlossary و APIها

مدل `api.models.DomainGlossary` (مigration `api/migrations/0007_domain_glossary.py`):

| فیلد | توضیح |
|---|---|
| `tenant` | سازمان مالک واژه‌نامه (اجباری در API) |
| `department` | اختیاری؛ `NULL` یعنی کل سازمان و تمام دپارتمان‌ها |
| `term` | عبارت کامل و مصوب سازمان (مثلاً «مدیریت پروژه») |
| `synonyms` | فهرست JSON اختصارات و مترادف‌ها (مثلاً `["PMC", "PM"]`) |
| `definition` | تعریف مصوب برای تزریق به Prompt |

قیدهای یکتایی `(tenant, department, term)` و `(tenant, term)` وقتی `department IS NULL` است، از ثبت موارد تکراری جلوگیری می‌کنند. اندیس‌های `(tenant, department)` و `(tenant, term)` برای سرعت فیلتر سازمان‌ها تعریف شده‌اند.

### اندپوینت‌ها (فقط Admin)

| متد | مسیر | کار |
|---|---|---|
| `GET` | `/api/glossary/` | فهرست صفحه‌بندی‌شده با `?search=` و `?department_id=` |
| `POST` | `/api/glossary/` | افزودن اصطلاح |
| `GET/PUT/PATCH/DELETE` | `/api/glossary/<id>/` | خواندن، ویرایش و حذف در محدوده سازمان کاربر |
| `POST` | `/api/glossary/import/` | ایمپورت گروهی فایل `.csv` / `.xlsx` / `.xls` در فیلد `file` |

ستون‌های قابل پذیرش در فایل: `term`، `synonyms`، `definition`، `department_id` (همچنین با عناوین فارسی «اصطلاح»، «مترادف‌ها»، «تعریف»، «دپارتمان»). مترادف‌ها را می‌توان با `،`، `;` یا `|` جدا کرد. ایمپورت به‌صورت `update_or_create` است؛ ردیف‌های نامعتبر گزارش می‌شوند و بقیه ردیف‌ها ذخیره می‌گردند. حداکثر ۵ مگابایت و ۱۰۰۰ ردیف.

هر نوشتن در واژه‌نامه، `POST /api/glossary/invalidate/` را به سرویس FastAPI فراخوانی می‌کند تا نسخه کش Redis همان سازمان ارتقا یابد.

## ساب تسک ۲ — بسط پرسش و تزریق تعریف (FastAPI + Redis)

ماژول `ai_service/query_expansion.py`:

- **بارگذاری محدود:** `SELECT ... FROM api_domainglossary WHERE tenant_id = %s AND (department_id IS NULL OR department_id = %s)` — همیشه توسط `tenant_id` و `department_id` محدود می‌شود.
- **کش Redis دو لایه:** اسنپ‌شوت واژه‌نامه و نتیجه بسط پرسش، هر دو تحت کلید شامل `tenant_id` و شماره نسخه (`glossary:version:{tenant_id}`) ذخیره می‌شوند. TTL پیش‌فرض ۳۰۰ ثانیه (`AI_GLOSSARY_CACHE_SECONDS`). نوشتن در ادمین تنها نسخه همان سازمان را باطل می‌کند و کش سازمان‌های دیگر دست‌نخورده می‌ماند.
- **بسط قطعی (بدون فراخوانی LLM):** نرمال‌سازی فارسی (حذف نیم‌فاصله، تبدیل `ي/ك` و ارقام عربی)، تطبیق عبارت با مرز کلمه، و افزودن عبارت کامل به پرسش وقتی اختصار دیده شود؛ و برعکس، افزودن اختصارات شناخته‌شده وقتی عبارت کامل در پرسش باشد.
- **تزریق تعریف:** `inject_glossary_into_prompt()` تعاریف مصوب را پیش از `User question:` به System Prompt اضافه می‌کند. وقتی اصطلاحی مطابقت نکند، Prompt دقیقاً بایت‌به‌بایت بدون تغییر می‌ماند (حفظ برابری Prompt ارزیابی با تولید).

اندپوینت‌های داخلی (با `X-Internal-Token`):

- `POST /api/glossary/expand/` → `{original_query, expanded_query, expansion_terms, matched_terms, definitions, applied}`
- `POST /api/glossary/invalidate/` → `{invalidated, tenant_id, version}`

### اثر بر رتبه‌بندی

در `api/services.py`، پرسش بسط‌یافته به `semantic_search`، `keyword_search`، `rerank_results`، Query Router گراف و `build_rag_prompt` می‌رسد. از آنجا که جستجوی متن کامل Postgres بین کلمه‌ها AND می‌گذارد، عبارات اضافه‌شده به‌عنوان probeهای جداگانه اجرا شده و بهترین رتبه نرمال‌شده انتخاب می‌شود؛ بنابراین سندی که تنها عبارت کامل را دارد (و اختصار را ندارد) با امتیاز بالا بازیابی می‌شود. تعاریف نیز در بدنه `/api/llm/` و `/api/llm/stream/` ارسال و در FastAPI به Prompt تزریق می‌شوند.

ردپای بسط به‌صورت اختیاری در پاسخ `/api/query/ask/` (`glossary_expansion`) و رویداد SSE `event: glossary_expansion` در `/api/chat/ask/` بازگردانده می‌شود.

## ساب تسک ۳ — پنل ادمین Next.js

کامپوننت `frontend/components/admin/GlossaryManager.tsx` در داشبورد `/admin` قرار دارد:

- جدول جستجوپذیر اصطلاحات (با `?search=` و صفحه‌بندی)
- فرم افزودن/ویرایش شامل اصطلاح اصلی، مترادف‌ها، تعریف و دپارتمان (اختیاری = کل سازمان)
- دکمه «ایمپورت اکسل / CSV» با نمایش تعداد ایجاد/به‌روزرسانی/ردشده و خطاهای ردیف‌ها
- ترجمه‌های فارسی کامل در `frontend/lib/i18n.ts`

## تنظیمات محیطی

```env
AI_GLOSSARY_CACHE_SECONDS=300
AI_GLOSSARY_MAX_TERMS=5
REDIS_CACHE_URL=redis://127.0.0.1:6379/1
```

در Compose سرویس `ai_service` به `redis` متصل است و بسته `redis` به `ai_service/requirements.txt` اضافه شده است.

## اثبات عملی

1. با کاربر Admin سازمان A یک اصطلاح ثبت کنید: `term=مدیریت پروژه`, `synonyms=PMC`, `definition=...`.
2. سندی حاوی «مدیریت پروژه» (بدون «PMC») بارگذاری و ایندکس کنید.
3. با کاربر سازمان A بپرسید «PMC چیست؟» → پاسخ `glossary_expansion.applied=true`، پرسش بسط‌یافته شامل «مدیریت پروژه» و سند مربوطه با امتیاز بالا در منابع.
4. همان پرسش «PMC» را با کاربر سازمان B بپرسید → `glossary_expansion` وجود ندارد و نتیجه سازمان B تغییری نکرده است.
