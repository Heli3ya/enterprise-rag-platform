# ۱۶ — تشخیص جامعه و خلاصهسازی گراف (Community Detection & Summarization)

## ۱. مسئلهای که این تسک حل میکند

جستوجوی معمولی (وکتور + کلمات کلیدی) تکهٔ مرتبط را پیدا میکند، ولی به پرسشهای کلان مانند «دپارتمان منابع انسانی در طی اسنادش روی چه محورهایی متمرکز است؟» پاسخ نمیدهد. لایهٔ قبلی (تسک ۱۵) موجودیتها و روابط هر سند را در Neo4j مینویسد. این تسک روی همان گراف **جوامع (خوشهها)** را پیدا میکند، برای هر خوشه خلاصهای فارسی/انگلیسی میسازد و بردار آنرا در pgvector ذخیره میکند تا بتوان خیلی سریع «کدام خوشه به این پرسش شباهت دارد؟» را پاسخ داد.

## ۲. معماری و انتخابها

| تصمیم | دلیل |
|---|---|
| الگوریتم **Louvain** پیادهشده در `ai_service/community_detection.py` | بدون وابستگی خارجی، کاملاً تعیینپذیر با seed ثابت (`tenant*1009 + dept*9176`)؛ خروجی یکسان در هر بازسازی. بستهٔ networkx فقط بهعنوان وابستگی اعلامشده در تصویر AI نگه داشته شد. |
| سطح ۰ = «همهٔ موجودیتهای دپارتمان»، سطح ۱ = خوشهها | حداقل دو سطح سلسلهمراتبی معنادار تضمین میشود. خوشههای تکعضوی (ناشی از resolution بالا) رد میشوند؛ اگر الگوریتم نتوانست تقسیم کند، تقسیم دوتایی متوازن بر اساس درجهٔ گره استفاده میشود. |
| خلاصهسازی **دستهای** (تا ۸ جامعه در یک فراخوانی LLM) | هزینه و تأخیر CPU-only را محدود میکند. خروجی با JSON Schema سختگیرانه اعتبارسنجی میشود. |
| تمام خواندن/نوشتن گراف با پارامتر `tenant_id` + `department_id` | همان قانون ایزولاسیون تسک ۱۵؛ شناسهٔ خوشه باید با الگوی `tenant:dept:L...` شروع شود وگرنه رد میشود. |
| ذخیرهٔ بردار در جدول تازهٔ `GraphCommunitySummary` در PostgreSQL | HNSW با `vector_cosine_ops` و ایندکس ترکیبی `(scope, level)` امکان بازیابی سریع و فیلترشده را میدهد. |
| `django-celery-beat` + جاب `schedule_community_rebuilds` | بازسازی **افزایشی**: فقط دپارتمانی که مجموعه اسنادش تغییر کرده (امضای SHA256) صفبندی میشود. |

## ۳. ساب تسک ۱ — تشخیص جامعه ایزوله

`community_graph_snapshot()` در `ai_service/graph.py` فقط گرههای `Entity` با `entity_type` را از همان tenant/department میخواند و یالها را جمعآوری میکند (وزن میانگین چند سند). سپس `build_hierarchy()`:

1. الگوریتم Louvain را با resolutions ۱، ۲، ۴ اجرا میکند تا اولین تقسیم «معنادار» (حداقل دو خوشه و حداقل یک خوشهٔ چندعضوی) پیدا شود.
2. خروجی را به ترتیب ریشه ← برگ مرتب میکند و `parent_id` هر خوشه را از خوشهای در سطح بالاتر که بیشترین اشتراک عضو را دارد، میگیرد.
3. `write_community_hierarchy()` گرهٔ `Community` را با `(tenant_id, department_id, community_id)` MERGE میکند، ویژگیهای `community_id`، `community_level`، `parent_community_id` و `community_ids` را روی موجودیتها مینویسد و خوشههای منسوخ همان scope را `DETACH DELETE` میکند.

## ۴. ساب تسک ۲ — خلاصهسازی جوامع

`community_summary.py`:

- `build_community_contexts()` فقط اعضای همان خوشه و یالهای داخلی آنرا به همراه `source_documents` جمعآوری میکند — هیچ fact از خوشهٔ یا دپارتمان دیگری وارد پرامپت نمیشود.
- `SUMMARY_JSON_SCHEMA` فیلدهای `community_id`، `title`، `summary_fa`، `summary_en`، `key_points` را الزامی میکند و اضافهکردن فیلد را ممنوع میسازد.
- `summarize_communities()` **یک** فراخوانی LLM + **یک** فراخوانی embedding برای تمام خوشهها انجام میدهد و طول بردار را قبل از برگشت چک میکند.
- اگر LLM timeout یا خروجی نامعتبر بدهد، `deterministic_summary()` خلاصهای صادقانه و صرفاً مبتنی بر نام موجودیتها و شناسهٔ اسناد میسازد؛ بنابراین بازسازی جامع هرگز با ۵۰۰ متوقف نمیشود.

محدودیتهای قابل تنظیم: `AI_GRAPH_SUMMARY_MAX_TOKENS`، `AI_GRAPH_SUMMARY_MAX_COMMUNITIES` و `AI_GRAPH_SUMMARY_TIMEOUT` (جدا از timeout پاسخ RAG).

## ۵. ساب تسک ۳ — pgvector و زمانبندی

- `GraphCommunitySummary`: قید یگانه روی `(tenant, department, community_id)`، فیلد `summary_vector` با ۳۸۴ بُعد، HnswIndex، و فیلدهای `source_documents` / `key_points` بهصورت JSON.
- `GraphCommunityRebuildState`: امضای فعلی، امضای در صف، زمان آخرین بازسازی و آخرین خطا را نگه میدارد تا جاب زمانبندیشده دوباره همان scope را صفبندی نکند.
- `rebuild_department_communities` نتایج را در یک `transaction.atomic()` upsert میکند، ردیفهای قدیمی همان scope را پاک میکند و امضا را بهروز میرساند.
- `schedule_community_rebuilds` ورودی جاب `django-celery-beat` است؛ فاصلهٔ پیشفرض ۶۰ دقیقه (`COMMUNITY_REBUILD_MINUTES`). ثبت PeriodicTask در دیتابیس با `python manage.py setup_community_beat` انجام میشود و سرویس `celery_beat` در Compose آنرا اجرا میکند.
- اندپوینتهای `GET /api/documents/community-summaries/` و `POST /api/documents/community-summaries/search/` خلاصهها را فقط در محدودهٔ tenant/department کاربر جستوجو میکنند.

## ۶. تستها (دستور جداگانه — PowerShell با `;`)

```powershell
cd C:\Users\heliya\enterprise-rag-platform\ai_service; python -m unittest -v test_community_detection        # 7 OK
cd C:\Users\heliya\enterprise-rag-platform\ai_service; python -m unittest -v test_community_summary          # 8 OK
cd C:\Users\heliya\enterprise-rag-platform\ai_service; python -m unittest -v test_community_endpoint         # 5 OK
cd C:\Users\heliya\enterprise-rag-platform\ai_service; python -m unittest -v test_community_graph_write      # 4 OK
cd C:\Users\heliya\enterprise-rag-platform; .\venv\Scripts\python.exe -m pytest -q tests/test_community_summaries.py  # 5 passed
```

> تست چرخهٔ حیات Django را جدا اجرا کنید؛ اجرای همزمان آن با تست کامل `tests/` روی یک دیتابیس تست مشترک تداخل ایجاد میکند.

## ۷. اثبات عملی داخل پلتفرم

1. دو سند ایندکسشدهٔ مرتبط در(scope `tenant=1, department=2`) با شناسهٔ ۹۲ و ۹۳ ساخته و چهار موجودیت مشترک (`قرارداد BR-2026-118`، `شرکت فناوری آریا`، `دپارتمان منابع انسانی`، `سارا احمدی`) به گراف اضافه شد.
2. `rebuild_department_communities.run(1, 2)` اجرا شد. در Neo4j سه گرهٔ `Community` دیده شد: `L0:C00` با ۴ عضو، `L1:C00` و `L1:C01` هرکدام با ۲ عضو و `parent = L0:C00`. روی موجودیتها `community_level=1` و `community_ids=[L0, L1]` ثبت شد.
3. در PostgreSQL دو ردیف `GraphCommunitySummary` با بردار ۳۸۴بعدی و `source_documents=[92,93]` ذخیره شد. جستوجوی برداری از طریق API شباهت ۰٫۸۷۳ و ۰٫۸۶۷ را برگرداند.
4. جاب زمانبندیشده: اجرای اول بدون تغییر، صفر صفبندی برای دپارتمان دمو (دو دپارتمان دیگر چون سابقهٔ بازسازی نداشتند صفبندی شدند)؛ پس از اضافهکردن یک سند جدید، دقیقاً ۱ rebuild برای دپارتمان دمو صفبندی شد.

**نکتهٔ عملیاتی:** مدل محلی 3B در این ماشین خلاصه را در ۱۵۰ ثانیه تولید نکرد، بنابراین مسیر fallback کمکی کار کرد و endpoint با خطای ثبتشده پاسخ `200` داد — نه ۵۰۰ و نه هشدار Sentry جدید. تست واحد مسیر LLM را با پاسخ معتبر پوشش میدهد؛ روی مدل سریعتر خلاصههای واقعی LLM جایگزین fallback میشوند.

## ۸. محدودیتها

- جاب فقط روی اسناد `Indexed` حساب میشود؛ حذف/بایگانی یک نسخه امضا را تغییر میدهد و بازسازی بعدی گراف و خلاصهها را پاک میکند.
- خلاصهها فعلاً وارد پاسخ چت نمیشوند؛ تنها از طریق اندپوینتهای جدید قابل بازیابیاند (گام بعدی GraphRAG).
- `django-celery-beat` در ایمیج داکر نصب است؛ در venv محلی اختیاری است و تنظیمات به schedule ثابت Celery fallback میکنند.
