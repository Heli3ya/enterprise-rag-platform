# ۱۷ — موتور بازیابی چندمرحلهای GraphRAG و ترکیب با Hybrid Search

## ۱. مسئلهای که این تسک حل میکند

جستوجوی هیبریدی (وکتور + کلمات کلیدی) یک تکهٔ مرتبط را پیدا میکند، اما دو نوع پرسش را به خوبی جواب نمیدهد:

1. پرسش **چندمرحلهای** مانند «چه ارتباطی بین قرارداد شرکت آریا و پروژه الف وجود دارد؟» که جواب آن فقط از ترکیب دو سند جداگانه به دست میآید.
2. پرسش **تحلیلی/کلان** مانند «خلاصه و روند کلی اسناد دپارتمان چیست؟» که جواب آن در یک تکه نیست، بلکه در خلاصهٔ چند جامعه پراکنده است.

این تسک یک مسیریاب سریع اضافه میکند که بسته به نوع پرسش یکی از سه مسیر Hybrid / Local Graph / Global Graph را انتخاب میکند، شواهد گراف را با نتایج هیبریدی ادغام میکند، تمام کاندیدها را یک بار از cross-encoder رد میکند و در نهایت پاسخ همراه Citation دقیق و یک ردّ استدلال اختیاری (`graph_reasoning`) برمیگرداند.

## ۲. معماری و تصمیمهای کلیدی

| تصمیم | دلیل |
|---|---|
| Router قاعدمحور و قطعی در `ai_service/query_router.py` | فراخوانی LLM فقط برای انتخاب مسیر، تأخیر و یک نقطهٔ شکست اضافه میکند. ۲۰۰ طبقهبندی در کمتر از ۱ ثانیه انجام میشود. الگوهای فارسی و انگلیسی نرمال میشوند (ZWNJ، ی/ک عربی، ارقام). |
| Global بر Local ارجعیت دارد | «تحلیل ارتباط بین تمام اسناد» یک پرسش کلان است حتی اگر کلمهٔ «ارتباط» هم در آن باشد. |
| پیمایش ۱ تا ۲ گامی با الگوی Cypher ثابت | طول مسیر فقط از لیست `{1,2}` میآید و بهصورت literal وارد الگو میشود؛ تمام مقادیر (شامل کلید موجودیت) پارامتر عبور میکنند. |
| Map-Reduce بدون LLM اضافه | خلاصهها و `key_points` از تسک ۱۶ موجوداند. هر جامعه بهصورت موازی (`asyncio.gather`) به یک کارت شاهد تبدیل میشود و Reduce آنها را یکپارچه میکند؛ تنها نقطهٔ synthesis همان LLM نهایی Django است. |
| Django دوباره مالکیتChunkها را چک میکند | نتایج گراف «کاندید»اند، نه کانتکست مورد اعتماد. قبل از ورود به پرامپت، tenant/department، `is_active` و وضعیت Archived در PostgreSQL دوباره فیلتر میشوند. |
| شکست گراف = کاهش به Hybrid، نه خطا | Neo4j و pgvector سرویسهای اختیاریاند؛ اندپوینت همیشه payload معتبر برگشت میدهد و چت قطع نمیشود. |
| `graph_reasoning` اختیاری و یا SSE event جدیادگانه | مشتریان قدیمی event ناشناخته را نادیده میگیرند و فیلد اضافی در `/api/query/ask/` فقط زمانی اضافه میشود که مسیر گراف اجرا شده باشد. |

## ۳. ساب تسک ۱ — Query Router

`route_query()` سه خروجی `hybrid`، `local_graph`، `global_graph` به همراه `signals` و `confidence` میدهد. الگوها شامل مواردی مانند «ارتباط/رابطه/مرتبط/بین/چه کسی/چگونه» و «relation/who/connected/between» برای Local و «خلاصه/تحلیل/روند/میانگین/همه اسناد» و «summary/trend/analyze/across all documents» برای Globalاند. پرسش مبهم عمداً Hybrid میماند (ارزانتر و ایمنتر). `query_terms()` توکنهای پرتکرار را حذف میکند تا پیمایش محلی با کلماتی مانند «و» یا «the» شروع نشود.

## ۴. ساب تسک ۲ — Local Graph Search

در `ai_service/graph.py`:

- `find_query_entities()` موجودیتهایی را که نام یا alias آنها شامل توکنهای پرسش است، فقط در همان `(tenant_id, department_id)` پیدا میکند.
- `local_graph_search()` از هر موجودیت شروع، مسیرهای `[rels*1..2]` را با شرط `all(r IN rels WHERE r.tenant_id = $tenant_id AND r.department_id = $department_id)` طی میکند. خروجی شامل موجودیتها، یالها، `chunk_ids` و `document_ids` آنها — شامل موجودیت شروع حتی اگر همسایهای نداشته باشد — است.
- تمام خروجیها محدود و یکتااند (حداکثر ۱۰ موجودیت شروع و `limit*2` مسیر در هر موجودیت) تا یک پرسش نتواند کل گراف را بار کند.

اندپوینت `POST /api/graph/retrieve/` این مسیرها را اجرا میکند و ردّ شامل موجودیتها و روابط را در `trace` قرار میدهد.

## ۵. ساب تسک ۳ — Global Graph Search (Map-Reduce)

`ai_service/global_graph_search.py`:

1. `search_communities()` با یک کوئری pgvector فیلترشده، نزدیکترین خلاصهها را میخواند (`tenant_id` و `department_id` در WHERE و بهصورت پارامتر).
2. `map_community()` هر خلاصه را به یک کارت محدود تبدیل میکند: نکات کلیدی یکتا، متن خلاصه، شباهت و شناسهٔ اسناد منبع. اگر LLM هنگام ساخت خلاصه timeout کرده باشد، از خلاصهٔ مبتنی بر شواهد همان تسک ۱۶ استفاده میشود.
3. تمام نقشهها با `asyncio.gather` بهصورت موازی اجرا میشوند.
4. `reduce_communities()` بر اساس شباهت مرتب میکند، نکات تکراری را حذف میکند، اسناد منبع را اجتماع میدهد و `contexts` و `key_points` نهایی را میسازد.

در Django، هر `context` به **یک تکهٔ واقعی از هر سند منبع** نگاشت میشود تا Citation بتواند به همان سند اشاره کند؛ متن خلاصه در کانتکست همان تکه قرار میگیرد و بنابراین هم cross-encoder و هم LLM نهایی آن را میبینند.

## ۶. ساب تسک ۴ — ادغام، Rerank و API چت

`api/services.py`:

- `graph_retrieve()` با محدودهٔ tenant/department اندپوینت FastAPI را فراخوانی میکند.
- `_graph_candidates()` شواهد گراف را به کاندیدهای قابل رقابت تبدیل میکند و دوباره در PostgreSQL فیلتر میکند.
- `graph_answer_is_reliable()` پاسخ LLM را قبل از انتشار اعتبارسنجی میکند: حداقل ۲۰ کاراکتر متن، حداقل یک استناد معتبر، عدم تناقض با مسیر گراف، و استناد به هر دو سند در سوالات چندمرحلهای. در صورت عدم اعتبار، `build_graph_evidence_answer()` پاسخ قطعی مبتنی بر همان تکههای تأییدشده میسازد (جریان SSE توکنها را تا اعتبارسنجی نگه میدارد).
- `strip_unverified_citations()` شناسههای ساختگی LLM را از متن پاسخ حذف میکند تا استناد نامعتبر حتی نمایش داده نشود.
- `build_citations()` فقط شناسههایی را حل میکند که واقعاً در پرامپت بودهاند (`allowed_chunk_ids`)؛ شناسهٔ ساختگی LLM نمیتواند به سند دیگری در همان دپارتمان استناد شوند.
- `unified_retrieve()` نتایج Hybrid و گراف را بر اساس `chunk_id` یکپارچه میکند، **یک** بار `rerank_results()` (cross-encoder) را روی استخر ترکیبی اجرا میکند و همان آستانهٔ relevance floor (`RAG_MIN_RERANK_SCORE`) را برای کاندیدهای معمولی اعمال میکند. کاندیدهای Global چون «کارت خلاصهٔ جامعه»اند نه تکهٔ خام، از آستانه معافاند (اما باز هم توسط cross-encoder مرتب میشوند)؛ در غیر اینصورت خلاصهٔ صحیح فارسی با امتیاز منفی cross-encoder به اشتباه «سندی یافت نشد» میشد. اگر گراف شاهدی اضافه نکرد، از یک rerank اضافی صرفنظر میشود تا تأخیر کم بماند.
- `generate_rag_answer()` و `generate_rag_stream()` با `use_graph=True` از این مسیر استفاده میکنند. `/api/query/ask/` و `/api/chat/ask/` این پرچم را فعال میکنند.

`POST /api/chat/ask/` پس از `meta` یک event اختیاری `graph_reasoning` میفرستد:

```json
{
  "route": "local_graph",
  "router": {"route": "local_graph", "signals": ["..."], "confidence": 0.85},
  "entities": [{"key": "...", "name": "شرکت آریا", "document_ids": [11, 12]}],
  "relationships": [{"type": "RELATED_TO", "document_id": 12}],
  "communities": [],
  "chunks_used": [{"chunk_id": 66, "source": "local_graph", "rerank_score": 5.2}]
}
```

مسیر Global بهجای `entities`/`relationships`، آرایهٔ `communities` را پر میکند.

## ۷. تستها (دستور جداگانه — PowerShell با `;`)

| ساب تسک | دستور | نتیجهٔ مورد انتظار |
|---|---|---|
| ۱ — Router | `cd ai_service; python -m unittest -v test_query_router` | 7 OK |
| ۲ — Local Graph | `cd ai_service; python -m unittest -v test_local_graph_search` | 5 OK |
| ۳ — Global Map-Reduce | `cd ai_service; python -m unittest -v test_global_graph_search` | 6 OK |
| اندپوینت بازیابی | `cd ai_service; python -m unittest -v test_graph_retrieve_endpoint` | 6 OK |
| ۴ — ادغام و چت | `.\\venv\\Scripts\\python.exe -m pytest -q tests/test_hybrid_graphrag_retrieval.py` | 13 passed |
| رگرسیون جستوجو/چت | `.\\venv\\Scripts\\python.exe -m pytest -q tests/test_api_services.py tests/test_api_views.py tests/test_cold_start_fallback.py tests/test_relevance_floor.py tests/test_rerank_payload.py` | همه passed |

> در PowerShell ۵.۱ از `;` استفاده کنید، نه `&&`. مسیر فایلهای Playwright همیشه با `/` نوشته میشود.

## ۸. اثبات عملی در پلتفرم

1. دو سند را در همان دپارتمان بارگذاری و Indexed کنید: سند اول شامل «شرکت آریا طرف قرارداد BR-2026 است» و سند دوم شامل «پروژه الف وابسته به قرارداد BR-2026 است».
2. صبر کنید تا استخراج موجودیت و بازسازی جامعه پایان شود (یا اندپوینت `/api/graph/communities/rebuild/` را فراخوانی کنید).
3. در چت بپرسید: «چه ارتباطی بین قرارداد شرکت آریا و پروژه الف وجود دارد؟»
4. پاسخ باید به هر دو سند استناد دهد؛ در Developer Tools/network، روی event `graph_reasoning` مسیر `local_graph` و موجودیتها و روابط را نشان میدهد.
5. سوال تحلیلی بپرسید: «خلاصه کلی تمام اسناد دپارتمان چیست؟» — مسیر `global_graph` و `communities` در trace ظاهر میشود.
6. برای تست ایزولاسیون، کاربری از دپارتمان دیگری همان سوال را بپرسد؛ نباید محتوای دپارتمان اول در کانتکست، Citation یا trace دیده شود.

## ۹. محدودیتها و تنظیمات

- `AI_GRAPH_LOCAL_HOPS` (پیشفرض ۲) و `AI_GRAPH_GLOBAL_LIMIT` (پیشفرض ۵) در Compose قابل تنظیماند.
- مسیر Global فقط از خلاصههایی استفاده میکند که تسک ۱۶ ساخته است؛ تا زمانی که بازسازی جامعه پایان نگیرد، این مسیر شاهدی نخواهد داشت و به Hybrid کاهش مییابد.
- Router قطعی است و قابلیت یادگیری ندارد؛ برای الگوهای جدید، الگوها را در `query_router.py` اضافه کنید.
- Cross-encoder در مسیر ترکیبی دوباره فراخوانی میشود (فقط زمانی که گراف شاهد اضافه کند). روی ماشینهای کمحافظه میتوان آنرا با `AI_ENABLE_RERANKER=0` غیرفعال کرد؛ در آن حالت آستانهٔ شباهت معنایی اعمال میشود.
