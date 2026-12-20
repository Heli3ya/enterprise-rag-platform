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
