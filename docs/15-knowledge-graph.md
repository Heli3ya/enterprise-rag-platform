# ۱۵ — زیرساخت گراف دانش (Knowledge Graph / GraphRAG)

## ۱. چرا این لایه اضافه شد؟

جستوجوی فعلی بر اساس شباهت برداری + کلمات کلیدی در PostgreSQL/pgvector است و برای «پیدا کردن قطعهٔ مرتبط» عالی است، ولی روابط چندمرحلهای میان اسناد را نمیتواند طی کند. مثال: «کدام نامهها به موجودیتی اشاره میکنند که با قرارداد X مرتبط است؟» این نوع استدلال نیازمند پیمایش گراف است.

این تسک فقط **زیرساخت** گراف را فراهم میکند: موتور گراف، اتصال ناهمگام از FastAPI، بررسی سلامت، اسکیمای امن و نمونهای از گره/یال. استدلال نهایی GraphRAG در تسکهای بعدی از همین لایه استفاده خواهد کرد.

## ۲. انتخاب فناوری

**Neo4j 5 Community** در کنار PostgreSQL انتخاب شد، نه Apache AGE، به دلایل عملی:

- AGE نیازمند ساخت ایمیج سفارشی PostgreSQL با extension و کوئری SQL مخصوص است؛ هر ارتقاء pgvector/PostgreSQL باید دوباره تست شود. Neo4j یک سرویس مستقل است و هیچ تغییری در دیتابیس اصلی ایجاد نمیکند.
- درایور رسمی `neo4j` دارای `AsyncGraphDatabase` و استخر اتصال داخلی است، بنابراین ساب تسک ۲ بدون نوشتن استخر اتصال دستی پیاده شد.
- محدودیتهای UNIQUE ترکیبی و ایندکس ترکیبی دقیقاً همان چیزیاند که برای ایزوله tenant لازماند.

هزینه: یک کانتینر اضافه (~۵۰۰ مگابایت حافظه در تنظیمات پیشفرض ما). در hosts کوچک حافظه با `NEO4J_HEAP_*` و `NEO4J_PAGECACHE` قابل کاهش است.

## ۳. ساب تسک ۱ — سرویس در Docker Compose

`docker-compose.yml`:

- سرویس `neo4j` با ایمیج `neo4j:5.26-community` و `.env` محرمانهٔ اتصال (`NEO4J_AUTH`).
- دو volume اختصاصی: `neo4j_data:/data` و `neo4j_logs:/logs` → داده با restart از بین نمیرود.
- پورت Bolt `7687` و رابط مرورگر `7474` فقط روی `127.0.0.1` باند میشوند (دسترسپذیری از بیرون میزبان نیست).
- healthcheck با `cypher-shell` و `RETURN 1`، به همراه `start_period` مناسب شروع relatively کند Neo4j.
- محدودیت حافظه: heap ۲۵۶–۵۱۲ مگابایت و page cache ۲۵۶ مگابایت.
- `ai_service` به `condition: service_healthy` وابسته است و متغیرهای `NEO4J_URI`, `NEO4J_USER`, `NEO4J_PASSWORD`, `NEO4J_MAX_POOL_SIZE`, `NEO4J_HEALTH_TIMEOUT` را میگیرد.

تمام مقادیر پیشفرض در `.env.example` مستند شدهاند؛ فایل `.env` واقعی در git نیست.

## ۴. ساب تسک ۲ — درایور ناهمگام، چرخه حیات و سلامت

`ai_service/graph.py`:

- **واردات تنبل (lazy import)**: ماژول `neo4j` فقط موقع ساختن درایور import میشود. پس اگر بسته نصب نباشد، خود سرویس FastAPI بالا میآید و فقط بخش گراف «unavailable» گزارش میشود.
- **یک درایور در هر فرایند**: `start_graph()` در lifespan سرویس یک `AsyncGraphDatabase.driver` میسازد، `verify_connectivity()` را با timeout میسنجد و همان درایور را برای تمام درخواستها به اشتراک میگذارد. `close_graph()` موقع خاموشی اتصالها را آزاد میکند.
- **حفاظت در برابر قطعی گراف**: شکست اتصال در startup فقط لاگ میشود؛ `/health` و استنتاج RAG مثل قبل کار میکنند.
- **پاسخ سلامت**: `GET /health` و `GET /health/` (هر دو مسیر صریح) اکنون شامل `{ "graph": { "status": "connected" | "unavailable" | "disabled", "connected": bool, "error": ... } }`اند. خطاها قبل از نمایش، رمز عبور را جایگزین `***` میکنند و حداکثر ۳۰۰ کاراکتراند.
- **عدم نشت تنظیمات**: مقادیر از environment خوانده میشوند؛ هیچ credential در کد یا مستندات real موجود نیست.

## ۵. ساب تسک ۳ — اسکیما، قیود و ایندکسهای امنیتی

### گرهها

| Label | کلید محلی | معنای تجاری |
|---|---|---|
| `Entity` | `entity_id` | شخص، سازمان، شماره قرارداد یا هر موجودیت قابل استدلال |
| `Document` | `document_id` | سند، معادل ردیف `documents.Document` |
| `Chunk` | `chunk_id` | قطعهٔ قابل بازیابی معادل `DocumentChunk` |
| `Community` | `community_id` | خوشهای از موجودیتها/اسناد برای خلاصهسازی |

### یالها

| نوع یال | مسیر معمول | معنا |
|---|---|---|
| `MENTIONS` | `Document → Entity` | سند به موجودیت اشاره میکند |
| `BELONGS_TO` | `Chunk → Document` | قطعه متعلق به سند است |
| `RELATED_TO` | `Community → Entity` | موجودیت در آن خوشه قرار دارد |

### ایزولهسازی (RLS در گراف)

Neo4j Community قابلیت RLS داخلی ندارد، بنابراین امنیت سطح ردیف **در لایه دسترسی پیاده میشود** و سه لایه دارد:

1. **قید یکتایی ترکیبی** روی `(tenant_id, department_id, local_id)` برای هرLabel: شناسه محلی تنها داخل یک tenant/department معتبر است.
2. **ایندکس ترکیبی** روی `(tenant_id, department_id)` برای هر Label و هر نوع یال: پیمایش از محدودهٔ tenant/department شروع میشود، نه از تمام گراف.
3. **سازندهٔ کوئری اجباری**: تمام خواندنها از `scoped_match_query()` و تمام نوشتنها از `merge_node_query()` / `merge_relationship_query()` میگذرند. هر دو scop را بهصورت **پارامتر Cypher** تزریق میکنند و `validate_scope()` فقط اعداد صحیح مثبت را میپذیرد. هیچ رشتهٔ کاربر وارد متن کوئری نمیشود.

یالها هم `tenant_id` و `department_id` دارند؛ بنابراین حتی اگر یالی از tenant دیگری دو گرهٔ یک tenant را به هم متصل کند، توسط آن tenant قابل پیمایش نخواهد بود.

`apply_schema()` تمام DDL را idempotent اجرا میکند (`IF NOT EXISTS`). ایندکسهای یال در نسخههای قدیمیتر Community اختیاریاند و در صورت عدم پشتیبانی، خطا بهصورت هشدار ثبت میشود تا سرویس متوقف نشود.

## ۶. درج نمونه و اثبات ایزوله

```bash
docker compose exec ai_service python seed_graph.py --tenant-id 1 --department-id 1
```

اسکریپت:

1. اسکیمای بالا را اعمال میکند،
2. چهار گره و سه یال را با `MERGE` میسازد (دوباره اجرا کردن آن تکثیر ایجاد نمیکند)،
3. تعداد گرهها را در محدودهٔ دادهشده میشمارد،
4. همان کوئری را با `tenant_id + 1_000_000` اجرا میکند تا ثابت کند هیچ گرهای از tenant دیگه قابل دیدن نیست (`isolated: true`, `foreign_tenant_visible_nodes: 0`).

## ۷. تستها

دستورهای جداگانه (PowerShell 5.1 — از پوشهٔ پروژه، با `;`):

```powershell
# ساب تسک ۱
cd C:\Users\heliya\enterprise-rag-platform\ai_service; python -m unittest -v test_graph_compose

# ساب تسک ۲
cd C:\Users\heliya\enterprise-rag-platform\ai_service; python -m unittest -v test_graph_client

# ساب تسک ۳
cd C:\Users\heliya\enterprise-rag-platform\ai_service; python -m unittest -v test_graph_schema
```

۱۹ تست stdlib (`unittest`) بدون نیاز به Neo4j در زمان اجرا میشوند؛ درایور با جایگزین آزمایشی (fake) شبیهسازی میشود. تست عملی با سرویس واقعی در بخش ۸ مستند شده است.

## ۸. اثبات عملی روی استک زنده

بعد از `docker compose up -d --build neo4j ai_service`:

- `neo4j` با وضعیت **healthy** بالا آمد و دو volume `neo4j_data` / `neo4j_logs` ساخته شد.
- `GET /health/` سرویس FastAPI پاسخ داد: `{"status":"ok","graph":{"status":"connected","connected":true}}`.
- `python seed_graph.py --tenant-id 1 --department-id 1` خروجی داد: چهار گره (Entity/Document/Chunk/Community)، سه یال (MENTIONS/BELONGS_TO/RELATED_TO)، `foreign_tenant_visible_nodes: 0` و `isolated: true`.
- `SHOW CONSTRAINTS` چهار قید UNIQUENESS ترکیبی روی `(tenant_id, department_id, local_id)` نشان داد.
- `SHOW INDEXES` هفت ایندکس RANGE مربوط به این تسک را ONLINE نشان داد (چهار ایندکس گره، سه ایندکس یال).
- پرسوجوی یالها سه ردیف با `tenant=1, dept=1` برگرداند؛ یعنی یالها هم scope دارند.

در حین اثبات عملی دو سازگاری هم برطرف شد: حذف گزینهٔ منسوخ `send_default_pii` از `sentry_sdk.init` (سازگاری با sentry-sdk 3.x) و اصلاح یک پرانتز اضافی در الگوی `MERGE` یال. هر دو در تستها پوشش داده شدند.

## ۹. محدودیتهای شناختهشده

- وجود فیلدهای اجباری در سطح سرور تنها در نسخهٔ Enterprise قابل اعمال است؛ در Community، `validate_scope()` و `MERGE` با کلید ترکیبی، اجباری بودن را در لایه برنامه تضمین میکنند.
- GraphRAG هنوز در مسیر پاسخ RAG استفاده نمیشود؛ این تسک صرفاً زیرساخت و اسکیماست.
- مصرف حافظهٔ Neo4j ثابت است (حدود ۵۰۰ مگابایت تنظیمشده) حتی وقتی گراف خالی است؛ در محیطهای خیلی کوچک `NEO4J_ENABLED=0` آن را خاموش میکند و بقیهٔ پلتفرم سالم میماند.

## ۱۰. استخراج موجودیت و رابطه (Entity & Relationship Extraction)

### ساب تسک ۱ — Prompt ساختاریافته و اعتبارسنجی

`ai_service/extraction.py` یک JSON Schema سختگیرانه را در prompt قرار میدهد: موجودیتها فقط از نه نوع مجاز (Contract، Amendment، LegalClause، Person، Equipment، Department، Organization، Date، Amount) و روابط فقط از سه نوع `MENTIONS` / `RELATED_TO` / `BELONGS_TO` هستند. مدل موظف است نامها را دقیقاً همانطور که در متن آمدهاند برگرداند، طرفین رابطه حتماً در لیست موجودیتها باشند و وزن بین صفر و یک باشد. خروجی LLM بهعنوان ورودی غیرقابلاعتماد در نظر گرفته میشود:هم JSON داخل کدفنس و هم JSON ساده پذیرفته میشوند، ولی نوعها، طولها و محدودهها قبل از نوشتن در گراف بررسی میشوند. یک فراخوانی LLM برای کل دسته (تا ۱۶ چانک در پایپلاین) انجام میشود، نه یک فراخوانی بهازای هر چانک.

### ساب تسک ۲ — Endpoint دستهای در FastAPI

`POST /api/graph/extract/` با توکن داخلی محافظت میشود، حداکثر ۳۲ چانک در هر درخواست میپذیرد و در یک فراخوانی LLM استخراج + حل موجودیت را انجام میدهد. `POST /api/graph/upsert/` و `POST /api/graph/cleanup/` نوشتن و پاکسازی گراف را جدا میکنند تا منطق چرخه حیات سمت Django بماند. اگر LLM پاسخ نامعتبر بدهد، خطا ثبت شده و پایپلاین بقیه دستهها را ادامه میدهد؛ یک پاسخ بد باعث شکست کل سند نمیشود.

### ساب تسک ۳ — نرمالسازی فارسی و حل موجودیت

`ai_service/entity_resolution.py` قبل از مقایسه، نیمفاصلهها را حذف میکند، `ی/ک` عربی را به معادل فارسی تبدیل میکند، ارقام عربی/فارسی را به ASCII میبرد و متن را NFKC میکند. کلید موجودیت شامل `tenant_id`، `department_id` و نوع موجودیت است، بنابراین موجودیت همنام در دو دپارتمان ادغام نمیشود. موجودیتهای نزدیک با شباهت کسینوسی آستانهٔ `AI_GRAPH_ENTITY_THRESHOLD` (پیشفرض ۰٫۹۲) ادغام میشوند، نام دوم بهعنوان `aliases` نگهداری و طرفین روابط به نام canonical بازنگاشته میشوند.

### ساب تسک ۴ — اتصال به چرخه حیات Celery

استخراج فقط بعد از آنکه آخرین چانک وکتور گرفت و وضعیت سند `Indexed` شد، صفبندی میشود (`extract_document_graph`). بایگانی یک نسخه یا حذف سند، `cleanup_document_graph_task` را بعد از commit صفبندی میکند. پاکسازی، تنها `document_id` مربوطه را از لیست ارجاع گرهها برمیدارد؛ گرهای که هنوز سند زندهای آن را ارجاع میدهد نگه داشته میشود، گرهای یتیم و یالهای متعلق به همان سند حذف میشوند. یالها چون `document_id` خود را دارند، صریحاً پاک میشوند تا نسخهٔ بایگانی شده یال باقی نگذارد.

### تستهای جداگانه

```powershell
# ساب تسک ۱
cd C:\Users\heliya\enterprise-rag-platform\ai_service; python -m unittest -v test_extraction_prompt

# ساب تسک ۲
cd C:\Users\heliya\enterprise-rag-platform\ai_service; python -m unittest -v test_graph_extract_endpoint

# ساب تسک ۳
cd C:\Users\heliya\enterprise-rag-platform\ai_service; python -m unittest -v test_entity_resolution

# ساب تسک ۴ — نوشتن/پاکسازی گراف
cd C:\Users\heliya\enterprise-rag-platform\ai_service; python -m unittest -v test_graph_extraction_write

# ساب تسک ۴ — چرخه حیات Django/Celery
cd C:\Users\heliya\enterprise-rag-platform; .\venv\Scripts\python.exe -m pytest -q tests/test_graph_extraction_pipeline.py
```

تستهای FastAPI نیازی به Neo4j یا LLM ندارند و درایور با جایگزین آزمایشی شبیهسازی میشود. تست چرخه حیات Django از `venv` محلی اجرا میشود (تصویر django شامل pytest نیست) و صفبندیها را با mock بررسی میکند. نتیجهٔ اجرا: ۶ + ۴ + ۶ + ۴ تست FastAPI و ۵ تست چرخه حیات، همگی سبز شدند.
اگر در ترمینال ویندوز متغیر proxy بدون scheme (مثل `127.0.0.1:60976`) تنظیم شده باشد، `config/settings.py` آنرا قبل از مقداردهی Sentry به `http://...` نرمال میکند؛ در غیر اینصورت urllib3 با `ProxySchemeUnknown` مانع بارگذاری تنظیمات میشد.

## ۱۱. سناریوی تست عملی قابلتکرار در پلتفرم

پیشنیاز: استک بالا باشد (`GET http://127.0.0.1:8001/health` → `ready: true`, `graph.connected: true`) و Neo4j Browser روی `http://127.0.0.1:7474` باز شود. دو فایل نمونه در `C:\tmp\graph-proof\contract.txt` و `C:\tmp\graph-proof\report.txt` قرار دارند.

1. با کاربر آزمایشی وارد شو و دو فارسیبالا را بهعنوان دو سند جداگانه آپلود کن (هر دو متن شامل `قرارداد BR-2026-118`، `شرکت فناوری آریا`، `دپارتمان منابع انسانی` و `سارا احمدی`اند).
2. صبر کن تا وضعیت هر دو سند `Indexed` شود. در لاگ worker تسک `documents.extract_document_graph` را میبینی. با مدل محلی کوچک، استخراج هر سند چند دقیقه طول میکشد؛ سقف خروجی از `AI_GRAPH_EXTRACT_MAX_TOKENS` قابلتنظیم است.
3. در Neo4j Browser بپرس:
   ```cypher
   MATCH (n:Entity)
   WHERE any(d IN coalesce(n.document_ids, []) WHERE d IN [ID1, ID2])
   RETURN n.name, n.entity_type, n.document_ids;
   ```
   چهار موجودیت مشترک با هردو `document_id` برگردانده میشود. یالها را هم ببین:
   ```cypher
   MATCH (a)-[r]->(b) WHERE r.document_id IN [ID1, ID2]
   RETURN a.name, type(r), b.name, r.document_id;
   ```
4. یک سند را از رابط کاربری حذف کن و همان پرسوجوها را تکرار کن: یالهای آن سند حذف شدهاند، ولی گرهها باقیاند چون سند دوم هنوز آنها را ارجاع میدهد.
5. سند دوم را هم حذف کن. خروجی این پرسوجو صفر است:
   ```cypher
   MATCH (n:Entity) WHERE size(coalesce(n.document_ids, [])) = 0 RETURN count(n);
   MATCH ()-[r]->() WHERE r.document_id IN [ID1, ID2] RETURN count(r);
   ```
   در لاگ worker، `cleanup_document_graph` با مقادیر `relationships_deleted` و `orphans_deleted` ثبت میشود.

### اثبات عملی روی استک زنده

دو سند فارسی مرتبط (`قرارداد BR-2026-118`، `شرکت فناوری آریا`، `دپارتمان منابع انسانی`، `سارا احمدی`) از طریق API آپلود شدند (id های ۹۰ و ۹۱). بعد از indexing، چهار موجودیت مشترک با `document_ids = [90, 91]` و پنج یال بهازای هر سند در Neo4j ثبت شد. حذف سند ۹۰ از طریق API باعث شد پنج یال آن پاک شود، ولی چهار گره باقی بمانند (`[91]`) چون سند زندهٔ دیگری هنوز آنها را ارجاع میداد. حذف سند ۹۱ هم چهار گره را جدا کرد، پنج یال باقیمانده را حذف و چهار گره یتیم را `DETACH DELETE` کرد؛ خروجی نهایی `leftover_nodes: 0` و `leftover_edges: 0` بود. تمام نوشتها با `tenant_id=1` و `department_id=2` Scope داشتند.

### مشکلات کشفشده در اثبات عملی و رفع آنها

سه خطایی که Sentry در حین اثبات عملی ثبت کرد، همگی ریشهیابی و برطرف شدند:

1. `CypherSyntaxError` در `/api/graph/upsert/`: الگوی `MERGE (a)-[r:X {{...}}]->(b)` بهعلت آکولاد اضافی ناشی از f-string، یالها را نمینوشت. به `}]` اصلاح شد و تستی با `assertNotIn("}}", query)` از بازگشت آن جلوگیری میکند.
2. `CypherSyntaxError` در `/api/graph/cleanup/`: عبارت `WHERE id NOT IN $chunk_ids` در Cypher معتبر نیست؛ به `WHERE NOT id IN $chunk_ids` تغییر یافت و در تست پوشش داده شد.
3. `ClientError: Expected parameter(s): document_id`: پرسوجای حذف یالها پارامتر Scope را بدون `document_id` ارسال میکرد؛ اصلاح و در تست پوشش داده شد.

همچنین مشخص شد فراخوانی مسدودکننده LLM داخل endpoint ناهمگام، حلقهٔ رویداد FastAPI را برای چند دقیقه متوقف میکند؛ استخراج به `run_in_threadpool` منتقل شد تا `/health` و سایر endpointها در طول LLM زنده بمانند. برای ریستارت AI service، فاصلهٔ retry تسکهای Celery از ۱ ثانیه به ۵–۳۰۰ ثانیه و تعداد retry به ۶ افزایش یافت تا یک ریستارت کوتاه باعث ازدسترفتن تسک نشود. سقف خروجی LLM هم از طریق `AI_GRAPH_EXTRACT_MAX_TOKENS` (پیشفرض ۱۸۰۰) قابلتنظیم شد تا مدلهای کوچک محلی صف worker را طولانی نگه ندارند.

## ادامهٔ مسیر GraphRAG

پس از استخراج موجودیتها، لایهٔ تشخیص جامعه و خلاصهسازی روی همین گراف اضافه شد. الگوریتم، اندپوینتها، جدول pgvector و جاب زمانبندیشده در [`16-community-detection.md`](16-community-detection.md) توضیح داده شدهاند. خلاصهها فعلاً وارد پاسخ چت نمیشوند و فقط از طریق اندپوینتهای اختصاصی قابل بازیابیاند.
