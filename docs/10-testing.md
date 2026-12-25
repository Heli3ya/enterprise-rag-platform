# ۱۰ — تست، CI و بارگذاری

## ۱. چیدمان تست‌ها

| فایل | تمرکز |
|---|---|
| `tests/factories.py` | Factoryهای Tenant، Department، User، Admin، Document، DocumentChunk |
| `tests/test_factories.py` | صحت Factoryها |
| `tests/test_document_chunking.py` | تکه‌بندی توکنی، محدوده‌ها، هم‌پوشانی |
| `tests/test_document_tasks.py` | پردازش سند، وضعیت‌ها، batchها |
| `tests/test_api_services.py` | بازیابی ترکیبی، Rerank، ساخت Prompt، Citation |
| `tests/test_api_views.py` | قرارداد endpointها، مجوزها، پاسخ‌ها |
| `tests/test_jwt_security.py` | اعتبارسنجی توکن و Tenant |
| `tests/test_cross_department_security.py` | جلوگیری از دسترسی بین دپارتمان‌ها |
| `tests/test_integration_document_search.py` | جریان کامل آپلود تا جست‌وجو |

## ۲. پیکربندی pytest

> **اگر در PowerShell هستید:** قبل از اجرای pytest متغیرهای پراکسی را خالی کنید؛ `sentry_sdk` هنگام بارگذاری `settings.py` آنها را میخواند و اگر مقدارشان فاقد Scheme باشد (`host:port` بهجای `http://host:port`)، با `ProxySchemeUnknown: Proxy URL had no scheme` میشکند. این مشکل کد پروژه نیست:
>
> ```powershell
> $env:HTTP_PROXY=""; $env:HTTPS_PROXY=""; $env:http_proxy=""; $env:https_proxy=""
> ./venv/Scripts/python.exe -m pytest tests/test_ocr_engine_image.py -q
> ```
>
> در Git Bash همان کار را با پیشوند `HTTP_PROXY= HTTPS_PROXY= http_proxy= https_proxy=` انجام میدهیم. دستور OCR داخل کانتینر هم در PowerShell نباید پرانتز داخل regex داشته باشد (نقل قولها توسط PowerShell حذف میشوند):
>
> ```powershell
> docker compose exec -T django tesseract --list-langs
> docker compose exec -T django pdftoppm -v
> ```

`pytest.ini`:

```ini
[pytest]
DJANGO_SETTINGS_MODULE = config.settings
python_files = tests.py test_*.py *_tests.py
```

### پیش‌نیاز مهم: دیتابیس Template

در `settings.py`:

```python
"TEST": {
    "TEMPLATE": "enterprise_rag_test_template",
}
```

Django دیتابیس تست را از این Template می‌سازد. بنابراین باید از قبل وجود داشته باشد و افزونه `vector` در آن نصب شده باشد:

```bash
createdb -h localhost -U postgres -T template0 enterprise_rag_test_template
psql -h localhost -U postgres -d enterprise_rag_test_template \
  -c "CREATE EXTENSION IF NOT EXISTS vector;"
```

اگر این مرحله انجام نشود، خطای `database ... does not exist` یا خطای نبود نوع `vector` می‌گیرید.

### متغیرهای محیطی تست

حداقل این‌ها لازم است:

```dotenv
DJANGO_SECRET_KEY=test-only-secret
DB_NAME=enterprise_rag
DB_USER=postgres
DB_PASSWORD=postgres
DB_HOST=127.0.0.1
DB_PORT=5432
```

Redis برای تست‌های واحد لازم نیست، اما تست‌هایی که throttle یا cache را لمس می‌کنند به آن نیاز دارند.

## ۳. اجرا

```bash
pytest
pytest -q
pytest tests/test_jwt_security.py
pytest -k "tenant"
pytest --maxfail=1 -x
pytest --cov=. --cov-report=term-missing
```

نکات:

- `pytest` از `pytest-django` استفاده می‌کند؛ نیازی به `manage.py test` نیست، اما آن هم کار می‌کند.
- اگر تست‌ها به‌صورت موازی اجرا شوند، هر worker دیتابیس جدا می‌خواهد؛ `pytest-xdist` در وابستگی‌ها نیست.
- تست‌های سرویس AI در `ai_service/test_llm_client.py` و `ai_service/test_rate_limit.py` هستند و جداگانه اجرا می‌شوند:

```bash
cd ai_service
pytest
```

## ۴. نوشتن تست جدید

### استفاده از Factory

```python
from tests.factories import (
    TenantFactory, DepartmentFactory, UserFactory, AdminFactory,
    DocumentFactory, DocumentChunkFactory,
)

def test_member_cannot_read_other_department(db):
    other = DepartmentFactory()
    chunk = DocumentChunkFactory(document=DocumentFactory(department=other))
    ...
```

`UserFactory` به‌طور خودکار `tenant` را از `department` می‌گیرد و `DocumentFactory` هم `tenant` را از `uploaded_by` می‌گیرد.

### قواعد

- هر تست باید مستقل باشد و به داده تست دیگر وابسته نباشد.
- برای سرویس‌های خارجی (AI، LLM) همیشه mock بزنید؛ تست‌ها نباید به شبکه وابسته باشند.
- مسیرهای حساس را با هر دو نقش (`Member` و `Admin`) تست کنید.
- برای سناریوهای چند-مستأجری، حداقل دو Tenant بسازید و تلاش برای دسترسی متقابل را assert کنید.

## ۵. CI

`.github/workflows/ci.yml` روی `push` و `pull_request` به `main` اجرا می‌شود.

```text
PostgreSQL (pgvector/pgvector:pg16)  +  Redis 7
        │
        ├─ نصب Python 3.13 و libmagic
        ├─ نصب requirements.txt + پکیج‌های Django
        ├─ ساخت enterprise_rag_test_template و CREATE EXTENSION vector
        ├─ flake8 --select=F821,F822 (خطاهای نام‌تعریف‌شده)
        └─ pytest
```

نکته‌ها:

- flake8 فقط دو نوع خطا را بررسی می‌کند: `F821` (نام تعریف‌نشده) و `F822` (نام تعریف‌نشده در `__all__`). سبک کد، طول خط و importهای مرتب بررسی نمی‌شوند.
- CI فقط بک‌اند را تست می‌کند؛ فرانت‌اند workflow جدا ندارد.
- پوشش کد (coverage) آستانه ندارد.

## ۶. تست بار با Locust

`locustfile.py` یک کاربر جست‌وجو را شبیه‌سازی می‌کند.

```bash
export LOCUST_ACCESS_TOKEN="<ACCESS_TOKEN>"
locust -f locustfile.py --host http://127.0.0.1:8000
```

سپس `http://localhost:8089`.

نکات:

- توکن باید معتبر و متعلق به کاربری با دپارتمان باشد.
- بار اصلی روی `POST /api/query/search/` است؛ این مسیر Rerank و ذخیره تاریخچه دارد و سنگین‌ترین مسیر است.
- برای بار چت، سناریوی جداگانه بنویسید؛ چون SSE است و با `HttpUser` ساده به‌درستی اندازه‌گیری نمی‌شود.
- قبل از بارگذاری، `RateLimitConfig` و محدودیت Nginx را در نظر بگیرید؛ در غیر این صورت بیشتر پاسخ‌ها `429` خواهند بود.

## ۷. تست OCR (اسناد اسکنشده)

هر ساب تسک تست جداگانه دارد تا محل شکست مشخص باشد: ایمیج، وابستگی پایتون، یا منطق استخراج.

### ساب تسک ۱ — موتور OCR در ایمیج

```bash
docker compose build django celery_worker
docker compose up -d --force-recreate django celery_worker
docker compose exec -T django sh -c 'tesseract --list-langs 2>&1 | grep -E "^(fas|eng)$" && pdftoppm -v'
./venv/Scripts/python.exe -m pytest tests/test_ocr_engine_image.py -q
```

گام سوم روی کانتینر واقعی اجرا میشود و ثابت میکند `fas` واقعاً نصب است، نه فقط در Dockerfile نوشته شده. تست پایتون فقط ساختار ایمیج و Compose را بررسی میکند و نیازی به Tesseract روی میزبان ندارد.

### ساب تسک ۲ — وابستگیهای پایتون

```bash
./venv/Scripts/python.exe -m pip install -r requirements-django.txt -r requirements.txt
./venv/Scripts/python.exe -m pytest tests/test_ocr_python_dependencies.py -q
```

تستها نسخههای پینشده، پارامترهای ارسالشده به Tesseract (`lang`, `config`, `timeout`) و پیام خطای بستهٔ زبان گمشده را پوشش میدهند.

### ساب تسک ۳ — تشخیص PDF اسکنشده و استخراج

```bash
./venv/Scripts/python.exe -m pytest tests/test_ocr_extraction.py -q
./venv/Scripts/python.exe -m pytest tests/test_ocr_upload_validation.py -q
cd frontend && npx playwright test e2e/spreadsheet-upload.spec.ts
```

فایل آخر همان تستی است که از ناهماهنگی لیست فرمتهای فرانت جلوگیری میکند؛ اکنون علاوهبر XLSX/CSV، PNG و JPEG را هم بررسی میکند و GIF را رد مینماید.

### اثبات عملی در پلتفرم

نمونهها در `samples/scanned_letter_demo.png` و `samples/scanned_letter_demo.pdf` قرار دارند (تولیدشده توسط `samples/generate_ocr_demo.py`).

```bash
TOKEN=$(curl -s -X POST http://localhost:8000/api/auth/login/ \
  -H 'Content-Type: application/json' \
  -d '{"username":"USERNAME","password":"PASSWORD"}' \
  | ./venv/Scripts/python.exe -c "import sys,json; print(json.load(sys.stdin)['access'])")
curl -X POST http://localhost:8000/api/documents/ \
  -H "Authorization: Bearer $TOKEN" \
  -F 'title=Scanned letter' -F 'department=DEPT_ID' \
  -F 'file_path=@samples/scanned_letter_demo.png;type=image/png'
# تا رسیدن status به Indexed منتظر بمانید، سپس:
curl -s -X POST http://localhost:8000/api/search/ \
  -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' \
  -d '{"query":"صورتجلسه"}'
```

همین کار را با `scanned_letter_demo.pdf` تکرار کنید؛ PDF نمونه فاقد لایه متن است و مسیر OCR را فعال میکند. نتیجهٔ جستوجو باید متن نامه را برگرداند.

## ۸. تست فرانت‌اند

```bash
cd frontend
npm run lint
npm run test:unit
npx playwright test
npx playwright test e2e/full-user-flow.spec.ts
npx playwright test --headed
```

`npm run test:unit` تست‌های خالص Node را اجرا می‌کند (`node --test "lib/**/*.test.mjs"`) — بدون DOM، بدون bundler و بدون وابستگی جدید. منطق `lib/answerFormat.ts` (پارسر قالب پاسخ و تشخیص جهت متن) همین‌جا پوشش داده می‌شود، چون خالص و قطعی است و تست آن میلی‌ثانیه‌ای است.

`playwright.config.ts` سرور Next را خودش اجرا می‌کند و در CI دو retry دارد. برای اجرای موفق سناریوی کامل، بک‌اند و داده اولیه لازم است؛ تست‌های `chat-feedback.spec.ts` و `answer-formatting.spec.ts` بک‌اند را کامل mock می‌کنند و به سرور نیاز ندارند.

### تست جداگانه هر ساب تسک (رابط فرمتهای جدید و نسخهبندی)

### تست جداگانه هر ساب تسک (رابط فرمتهای جدید و نسخهبندی)

در **PowerShell** (ترمینال پیشفرض VS Code روی ویندوز) از `;` بهجای `&&` استفاده کنید — PowerShell 5.1 ترکیب `&&` را نمیشناسد:

```powershell
cd C:\Users\heliya\enterprise-rag-platform\frontend; node --test lib\__tests__\uploadFormats.test.mjs
cd C:\Users\heliya\enterprise-rag-platform\frontend; npx playwright test e2e/format-guidance.spec.ts

cd C:\Users\heliya\enterprise-rag-platform\frontend; npx playwright test e2e/document-versioning.spec.ts

cd C:\Users\heliya\enterprise-rag-platform\frontend; node --test lib\__tests__\versionHistory.test.mjs
cd C:\Users\heliya\enterprise-rag-platform\frontend; npx playwright test e2e/version-history.spec.ts
```

> نکته: آرگومان مسیر تست Playwright را حتی در PowerShell با `/` بنویسید (`e2e/...`). Playwright آرگومان را بهعنوان regex میخواند و `\` در regex یک escape است، پس `e2e\format-guidance.spec.ts` به `e2eformat-guidance.spec.ts` تبدیل میشود و خطای `No tests found` میدهد.

همان دستورها در **Git Bash**:

```bash
cd frontend && node --test lib/__tests__/uploadFormats.test.mjs
cd frontend && npx playwright test e2e/format-guidance.spec.ts
cd frontend && npx playwright test e2e/document-versioning.spec.ts
cd frontend && node --test lib/__tests__/versionHistory.test.mjs
cd frontend && npx playwright test e2e/version-history.spec.ts
```

اگر اجرای Playwright در محیط محدود با خطای حذف دستجمعی `test-results` مواجه شد، خروجی را به مسیر دیگری ببرید:

```powershell
cd C:\Users\heliya\enterprise-rag-platform\frontend; npx playwright test e2e/version-history.spec.ts --output=C:\tmp\pw-ui-run --trace=off
```

### تست جداگانه هر ساب تسک (زیرساخت گراف دانش)

تمام تستها از `unittest` استاندارد پایتوناند و نیازی به Neo4j یا نصب درایور ندارند (درایور با fake شبیهسازی میشود):

```powershell
# ساب تسک ۱ — سرویس Neo4j در Compose، Volume و متغیرهای محیطی
cd C:\Users\heliya\enterprise-rag-platform\ai_service; python -m unittest -v test_graph_compose

# ساب تسک ۲ — درایور ناهمگام، Lifespan و وضعیت سلامت
cd C:\Users\heliya\enterprise-rag-platform\ai_service; python -m unittest -v test_graph_client

# ساب تسک ۳ — اسکیما، قیود ترکیبی و ایزوله tenant
cd C:\Users\heliya\enterprise-rag-platform\ai_service; python -m unittest -v test_graph_schema
```

همانها در Git Bash:

```bash
cd ai_service && python -m unittest -v test_graph_compose
cd ai_service && python -m unittest -v test_graph_client
cd ai_service && python -m unittest -v test_graph_schema
```

اعتبار ساختاری Compose و اثبات عملی روی سرویس واقعی:

```powershell
cd C:\Users\heliya\enterprise-rag-platform; docker compose config --quiet
cd C:\Users\heliya\enterprise-rag-platform; docker compose up -d --build neo4j ai_service
cd C:\Users\heliya\enterprise-rag-platform; docker compose exec ai_service curl -s http://127.0.0.1:8001/health/
cd C:\Users\heliya\enterprise-rag-platform; docker compose exec ai_service python seed_graph.py --tenant-id 1 --department-id 1
```

## ۹. چکلیست قبل از Merge

- [ ] تست‌های جدید برای رفتار جدید نوشته شده
- [ ] `pytest` کامل سبز است
- [ ] `python manage.py check` بدون خطاست
- [ ] در صورت تغییر مدل، migration ساخته و commit شده
- [ ] `npm run lint` در فرانت‌اند سبز است (در صورت تغییر فرانت)
- [ ] `npm run test:unit` در فرانت‌اند سبز است (در صورت تغییر فرانت)
- [ ] مستندات مرتبط به‌روز شده‌اند
- [ ] هیچ Secret یا فایل داده واقعی در commit نیست

## ۱۰. شکست‌های رایج تست

| خطا | علت | راه‌حل |
|---|---|---|
| `database "enterprise_rag_test_template" does not exist` | Template ساخته نشده | دستور `createdb` بالا را اجرا کنید |
| `type "vector" does not exist` | افزونه در Template نصب نیست | `CREATE EXTENSION vector;` |
| `connection refused` به Redis | Redis بالا نیست | `docker compose up -d redis` |
| تست‌ها به شبکه وصل می‌شوند | mock نبودن سرویس AI | `unittest.mock.patch` روی `requests.post` |
| `PermissionDenied` غیرمنتظره | کاربر Factory دپارتمان/Tenant ندارد | از Factoryهای موجود استفاده کنید |

## تستهای لایهٔ گراف و جامعه

| لایه | دستور | نتیجهٔ مورد انتظار |
|---|---|---|
| تشخیص جامعه | `cd ai_service; python -m unittest -v test_community_detection` | 7 OK |
| خلاصهسازی | `cd ai_service; python -m unittest -v test_community_summary` | 8 OK |
| اندپوینت بازسازی | `cd ai_service; python -m unittest -v test_community_endpoint` | 5 OK |
| نوشتن گراف | `cd ai_service; python -m unittest -v test_community_graph_write` | 4 OK |
| pgvector و beat | `.\venv\Scripts\python.exe -m pytest -q tests/test_community_summaries.py` | 5 passed |

تست pgvector را جدا از `pytest tests/` اجرا کنید تا تداخل دیتابیس تست پیش نیاید.

## تستهای بازیابی GraphRAG (DKH-10)

| ساب تسک | دستور | نتیجهٔ مورد انتظار |
|---|---|---|
| ۱ — Query Router | `cd ai_service; python -m unittest -v test_query_router` | 7 OK |
| ۲ — Local Graph Search | `cd ai_service; python -m unittest -v test_local_graph_search` | 5 OK |
| ۳ — Global Graph Search (Map-Reduce) | `cd ai_service; python -m unittest -v test_global_graph_search` | 6 OK |
| اندپوینت `/api/graph/retrieve/` | `cd ai_service; python -m unittest -v test_graph_retrieve_endpoint` | 6 OK |
| ۴ — ادغام، Rerank و چت | `.\venv\Scripts\python.exe -m pytest -q tests/test_hybrid_graphrag_retrieval.py` | 13 passed |
| رگرسیون جستوجو و چت | `.\venv\Scripts\python.exe -m pytest -q tests/test_api_services.py tests/test_api_views.py tests/test_cold_start_fallback.py tests/test_relevance_floor.py tests/test_rerank_payload.py` | 90 passed |

تستهای Django را با `;` در PowerShell ۵.۱ اجرا کنید (`&&` در این نسخه معتبر نیست).

## تستهای واژه‌نامه تخصصی و بسط پرسش (DKH-11)

| ساب تسک | دستور | نتیجهٔ مورد انتظار |
|---|---|---|
| ۱ — مدل، CRUD و ایمپورت گروهی | `.\venv\Scripts\python.exe -m pytest -q --basetemp=C:\tmp\pytest-glossary tests/test_domain_glossary.py -k "crud or bulk or model or parse_synonyms"` | 5 passed |
| ۲ — بسط پرسش و تزریق تعریف | `cd C:\Users\heliya\enterprise-rag-platform\ai_service; python -m unittest -v test_query_expansion` | 9 OK |
| ۲ — اتصال بسط به بازیابی و LLM | `.\venv\Scripts\python.exe -m pytest -q --basetemp=C:\tmp\pytest-glossary tests/test_domain_glossary.py -k "expand_query or hybrid_search or rag_answer"` | 3 passed |
| ۳ — پنل ادمین Next.js | `cd C:\Users\heliya\enterprise-rag-platform\frontend; npx playwright test e2e/admin-glossary.spec.ts --output=C:\tmp\pw-glossary --trace=off` | 3 passed |
| ۳ — واحد و تایپ فرانت | `cd C:\Users\heliya\enterprise-rag-platform\frontend; npm run test:unit; npx tsc --noEmit; npx biome check components/admin/GlossaryManager.tsx app/admin/page.tsx lib/i18n.ts` | بدون خطا |

> نکته: پرچم `--basetemp` از پاک‌سازی خودکار پوشه موقت قدیمی pytest جلوگیری می‌کند و در محیطهای محدود لازم است.

## تست‌های Fine-tuning آداپتور Embedding سازمان (DKH-12)

> پیش از اجرا، متغیرهای پراکسی بدون Scheme را در PowerShell خالی کنید (توضیح در ابتدای همین سند). همهٔ دستورها با `;` نوشته شده‌اند چون PowerShell 5.1 عملگر `&&` را نمی‌شناسد.

| ساب تسک | دستور | نتیجهٔ مورد انتظار |
|---|---|---|
| ۱ — تولید دیتاست از اسناد و Feedback | `.\venv\Scripts\python.exe -m pytest -q --basetemp=C:\tmp\pytest-dkh12 tests/test_tenant_embedding_models.py -k "build_dataset or dataset_generation or dataset_rejects"` | 3 passed |
| ۱ — اجرای CLI روی سازمان نمونه | `.\venv\Scripts\python.exe manage.py build_embedding_dataset --tenant-id 1 --version 1 --max-chunks 20` | خروجی JSON با `dataset_key` و `counts` |
| ۲ — تسک آموزش، ثبت نسخه و Object Storage (Django) | `.\venv\Scripts\python.exe -m pytest -q --basetemp=C:\tmp\pytest-dkh12 tests/test_tenant_embedding_models.py -k "train_task or model_version"` | 3 passed |
| ۲ — آموزش LoRA و آپلود نسخه‌دار (AI service) | `cd C:\Users\heliya\enterprise-rag-platform\ai_service; python -m unittest -v test_lora_training` | 7 OK |
| ۳ — قرارداد Django↔AI و ذخیرهٔ `model_name` | `.\venv\Scripts\python.exe -m pytest -q --basetemp=C:\tmp\pytest-dkh12 tests/test_tenant_embedding_models.py -k "generate_embeddings or embedding_batch"` | 2 passed |
| ۳ — بارگذاری پویا، Fallback و بررسی SHA-256 (AI service) | `cd C:\Users\heliya\enterprise-rag-platform\ai_service; python -m unittest -v test_tenant_embedding_adapters` | 13 OK |
| ۴ — Re-index بدون قطعی، فعال‌سازی اتمیک، Rollback و API ادمین | `.\venv\Scripts\python.exe -m pytest -q --basetemp=C:\tmp\pytest-dkh12 tests/test_tenant_embedding_models.py -k "reindex or admin_embedding or admin_activate or rollback"` | 5 passed |
| ۴ — کل تست‌های DKH-12 (Django) | `.\venv\Scripts\python.exe -m pytest -q --basetemp=C:\tmp\pytest-dkh12 tests/test_tenant_embedding_models.py` | 13 passed |
| رگرسیون مسیرهای Embedding | `.\venv\Scripts\python.exe -m pytest -q --basetemp=C:\tmp\pytest-dkh12-reg tests/test_cleanup_trigger.py tests/test_cleanup_search.py tests/test_email_extraction.py tests/test_graph_extraction_pipeline.py tests/test_ocr_extraction.py tests/test_tabular_extraction.py` | 65 passed |

## تست‌های بنچمارک، امنیت گراف و پروفایلینگ (DKH-13)

> همه دستورها برای PowerShell ۵.1 با `;` نوشته شده‌اند. پیش از اجرا متغیرهای پراکسی بدون Scheme را خالی کنید (توضیح در ابتدای همین سند).

| ساب تسک | دستور | نتیجهٔ مورد انتظار |
|---|---|---|
| ۱ — توکن‌ساز فارسی و معیارهای RAGAS | `.\venv\Scripts\python.exe -m pytest -q --basetemp=C:\tmp\pytest-dkh13 ai_service/test_evaluation.py` | 41 passed |
| ۱ — Seed دیتاست چندمرحله‌ای | `docker compose exec -T django python manage.py seed_graphrag_benchmark --reset` | 50 سند / 61 چانک / 25 موجودیت / 26 رابطه / 4 جامعه |
| ۱ — اجرای مقایسه RAG عادی / GraphRAG | `docker compose exec -T ai_service python -m evaluation.compare --tenant-id 10 --department-id 14 --dataset benchmarks/multihop/questions.jsonl --output-dir benchmarks/results --answer-mode extractive --report-name graphrag_vs_rag_extractive` | دو گزارش JSON/MD با برتری GraphRAG در RAGAS و doc_recall |
| ۲ — معیارهای NDCG@10 و MRR و بارگذار data | `.\venv\Scripts\python.exe -m pytest -q --basetemp=C:\tmp\pytest-dkh13 ai_service/test_famteb_benchmark.py` | 5 passed |
| ۲ — آماده‌سازی زیرمجموعه FaMTEB | `.\venv\Scripts\python.exe benchmarks/prepare_famteb_subset.py` | 60 پرسش / 901 سند / 592 qrel |
| ۲ — اجرای بنچمارک FaMTEB (Base vs Fine-tuned) | `docker compose exec -T ai_service python -m evaluation.famteb_benchmark` | `benchmarks/results/famteb_retrieval_benchmark.{json,md}` |
| ۲ — بنچمارک LoRA اختصاصی روی اسناد مشتری (held-out) | `docker compose exec -T ai_service python -m evaluation.customer_lora_benchmark` | `benchmarks/results/customer_finetune_retrieval.{json,md}` |
| ۳ — تست امنیتی جداسازی گراف (AI service: گره/یال/جامعه، Local & Global) | `.\venv\Scripts\python.exe -m pytest -q --basetemp=C:\tmp\pytest-dkh13 ai_service/test_graph_isolation_security.py` | 24 passed |
| ۳ — تست امنیتی یکپارچگی Django↔AI و pgvector | `.\venv\Scripts\python.exe -m pytest -q --basetemp=C:\tmp\pytest-dkh13 tests/test_graph_isolation_security_integration.py` | 5 passed |
| ۳ — رگرسیون جستوجوی Local/Global | `.\venv\Scripts\python.exe -m pytest -q --basetemp=C:\tmp\pytest-dkh13 ai_service/test_local_graph_search.py ai_service/test_global_graph_search.py ai_service/test_graph_retrieve_endpoint.py` | 17 passed |
| ۴ — توابع پروفایلینگ تاخیر/توکن | `.\venv\Scripts\python.exe -m pytest -q --basetemp=C:\tmp\pytest-dkh13 ai_service/test_graph_latency_profile.py` | 4 passed |
| ۴ — اجرای پروفایل P95 و بودجه توکن | `docker compose exec -T ai_service python -m evaluation.profile_graph_latency --sample-size 24` | `benchmarks/results/latency_profile.{json,md}` |
| ۴ — برابری بایت‌به‌بایت پرامپت production/evaluation | `.\venv\Scripts\python.exe -m pytest -q --basetemp=C:\tmp\pytest-dkh13 tests/test_eval_prompt_parity.py tests/test_api_services.py tests/test_rag_prompt_language.py` | 45 passed |
