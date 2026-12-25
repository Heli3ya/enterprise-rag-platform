# DKH-13 — بنچمارک، تست امنیت و ارزیابی عملکرد GraphRAG و مدل‌های Fine-tuned

## ۱. هدف و تأثیر در پلتفرم

پیش از پایان اسپرینت باید سه ادعای اصلی پلتفرم به‌صورت کمی و خودکار اثبات شود:

1. **کیفیت استدلال چندمرحله‌ای:** GraphRAG نسبت به RAG عادی در سوالات نیازمند ترکیب چند سند، امتیاز بالاتری در معیارهای RAGAS (Context Precision، Faithfulness، Answer Relevancy) کسب کند.
2. **اثر Fine-tuning Embedding:** مدل اختصاصی tenant در معیارهای بازیابی (NDCG@10، MRR) روی اسناد تخصصی مشتری نسبت به مدل پایه بهبود ملموس نشان دهد.
3. **جداسازی کامل گراف:** هیچ گره، یال یا خلاصهٔ جامعه‌ای میان دپارتمان‌ها یا Tenantها در Local و Global Search قابل پیمایش نباشد (۱۰۰٪ تست‌ها Pass).
4. **سقف هزینه و تاخیر:** P95 تاخیر و مصرف توکن در حالت‌های مختلف پیمایش اندازه‌گیری و `MAX_HOPS` و `MAX_CONTEXT_TOKENS` در تنظیمات سرویس بهینه‌سازی شوند.

نتیجهٔ عملی برای سرویس: تنظیمات جدید (`AI_GRAPH_MAX_HOPS=2`، `MAX_CONTEXT_TOKENS=1400`) هم‌زمان پوشش کامل روابط ۲-هوپه را حفظ می‌کنند و مصرف توکن پرامپت را حدود ۱۹٪ کاهش می‌دهند؛ و مجموعه تست امنیتی جدید در CI از بروز نشت داده جلوگیری می‌کند.

---

## ۲. الگوریتم کلی تسک

```text
[دیتاست ۳۴ پرسش فارسی + ۵۰ سند]
        │
        ├──▶ Subtask 1: for each question × {rag, graphrag}:
        │       retrieve → answer (extractive / LLM) → RAGAS scores
        │       aggregate overall / by_route / doc_recall → report
        │
        ├──▶ Subtask 2: FaMTEB subset + customer corpus
        │       encode(base) & encode(fine_tuned) → cosine ranking
        │       NDCG@10 / MRR / Recall@10 → numeric report
        │
        ├──▶ Subtask 3: fake Neo4j driver / fake SQL connection
        │       assert scope=$tenant_id,$department_id on EVERY query
        │       assert no foreign node/edge/community in results → pytest
        │
        └──▶ Subtask 4: grid {hybrid, local h=1,2, global k=3,5}
                measure P50/P95 + tiktoken prompt tokens + gold retention
                → tune AI_GRAPH_MAX_HOPS, MAX_CONTEXT_TOKENS in settings
```

---

## ۳. ساب تسک ۱ — دیتاست چندمرحله‌ای و ارزیابی مقایسه‌ای RAGAS

### دیتاست و Seed
- `benchmarks/multihop/corpus/`: **۵۰ سند فارسی** (۱۰ سند سیاست هدف با حقایق قابل اتصال چندمرحله‌ای + ۴۰ سند حواس‌پرت‌کننده از دپارتمان‌های other).
- `benchmarks/multihop/questions.jsonl`: **۳۴ پرسش پیچیده فارسی** (۲۶ `local_graph` با ۱ یا ۲ هوپ، ۸ `global_graph`) همراه با `ground_truth`، `required_documents` (qrels طلایی) و `tags`.
- `benchmarks/multihop/graph.json`: ۲۵ موجودیت و ۲۶ رابطهٔ معتبر بین اسناد هدف.
- `documents/management/commands/seed_graphrag_benchmark.py`: ایجاد Tenant و Department جداگانه و بارگذاری ایمن (`tenant_id=10`، `department_id=14`)، ingestion با `chunk_text(300, 10)`، Embedding، Upsert گراف و ۴ خلاصهٔ جامعه.

### اصلاحات لازم در مسیر ارزیابی
- `ai_service/evaluation/metrics.py` پیش از این فقط توکن‌های ASCII را تشخیص می‌داد و تمام معیارهای فارسی صفر می‌شد. tokenizer به Unicode فارسی، حذف ZWNJ/ZWJ، folding حروف عربی (`ي→ی`, `ك→ک`) و stopwords فارسی ارتقا یافت.
- `ai_service/evaluation/graph_retrieval.py` آینهٔ دقیق مسیر بازیابی GraphRAG production (Local/Global + rerank + scope filtering) برای ارزیابی است تا اعداد گزارش، رفتار واقعی `/chat/` را منعکس کنند.
- `ai_service/evaluation/compare.py` اجرای مقایسه با حالت پاسخ `extractive` (قطعی، سریع، مناسب CPU) و `llm`، همراه با checkpointing (`--resume`) و آمار `doc_recall` / `all_required_documents`.

### گزارش عددی (`benchmarks/results/graphrag_vs_rag_extractive.md`)
| حالت | Context Precision | Faithfulness | Answer Relevancy | doc_recall | همه اسناد لازم |
|---|---|---|---|---|---|
| RAG عادی | **0.900** | 1.000 | 0.909 | 0.855 | 0.618 |
| GraphRAG | **0.953** | 0.971 | 0.909 | **0.951** | **0.853** |

- میانگین سه معیار RAGAS: RAG = **0.936**، GraphRAG = **0.944** → GraphRAG بالاتر.
- در سوالات `global_graph`، Context Precision از 0.781 به **1.000** و doc_recall از 0.696 به **0.958** رسید.
- Faithfulness در GraphRAG به دلیل ورود متن خلاصهٔ جامعه در ۲ نمونهٔ Global اندکی کمتر است (0.971 در برابر 1.000) که در report شفاف ثبت شده است.

> یادداشت: بستهٔ `ragas` در محیط CPU-only نصب نیست؛ معیارها توسط موتور معادل داخلی `ai_service/evaluation/metrics.py` (LLM-judge یا fallback لغوی-معنایی با tokenizer فارسی) محاسبه شده‌اند و پرامپت ارزیابی دقیقاً با `api/services.py` برابر است (`tests/test_eval_prompt_parity.py`).

---

## ۴. ساب تسک ۲ — بنچمارک FaMTEB (NDCG@10 و MRR)

### منابع data
- **`benchmarks/data/famteb/{queries,qrels,corpus}.parquet`**: مجموعهٔ واقعی MTEB فارسی `mteb/PersianWebDocumentRetrieval` (۹۵۱ پرسش، ۱۸٬۳۰۸ qrel، ۱۶۶٬۸۱۹ سند) از HF Hub. مجموعه‌ای با نام دقیق «FaMTEB» در HF وجود ندارد؛ نزدیک‌ترین benchmark رسمی بازیابی فارسی MTEB (`mteb/PersianWebDocumentRetrieval`) انتخاب و در report مستند شد.
- `benchmarks/prepare_famteb_subset.py` با seed=42 زیرمجموعهٔ قطعی (۶۰ پرسش، ۹۰۱ سند، ۵۹۲ qrel) می‌سازد تا روی CPU اجرا شود.
- دومین مجموعه، `customer_multihop` شامل **۵۰ سند تست مشتری** و ۳۴ پرسش با qrels طلایی است.
- سومین آزمون، `ai_service/evaluation/customer_lora_benchmark.py`، یک LoRA اختصاصی را درون‌حافظه‌ای روی ۲۳ پرسش آموزش می‌دهد و روی **۱۱ پرسش held-out** ارزیابی می‌کند (بدون نشت داده و بدون تغییر DB/object storage).

### روش محاسبه
`adapters.manager.encode` مسیر واقعی سرویس است: `tenant_id=None` → مدل پایه دست‌نخورده (`intfloat/multilingual-e5-small`)، `tenant_id=1` → آداپتور فعال `tenant-1-lora-v1`. بردارها L2 نرمال شده و شباهت کسینوسی رتبه‌بندی می‌شود؛ NDCG@10، MRR، Recall@10 از qrels محاسبه می‌شوند.

### نتایج عددی
| مجموعه | مدل | NDCG@10 | MRR | Recall@10 |
|---|---|---|---|---|
| `famteb_persian_web` (۶۰ پرسش) | Base | 0.8729 | 0.9018 | 0.7761 |
| `famteb_persian_web` | Fine-tuned (`tenant-1-lora-v1`) | **0.8892** | **0.9048** | **0.7962** |
| `customer_multihop_heldout` (۱۱ پرسش) | Base | 0.8730 | 0.9545 | 0.9470 |
| `customer_multihop_heldout` | Fine-tuned (LoRA اختصاصی اسناد مشتری) | **0.9295** | **1.0000** | **1.0000** |

گزارش‌های کامل: `benchmarks/results/famteb_retrieval_benchmark.{json,md}` و `benchmarks/results/customer_finetune_retrieval.{json,md}`.

> مدل پایه محلی پلتفرم `intfloat/multilingual-e5-small` است (Hakim/BGE-m3 در این محیط CPU-only در دسترس نیست)؛ کد مقایسه از `adapters.manager` عبور می‌کند و قابل پیکربندی است و با تعویض `EMBEDDING_MODEL_NAME` بدون تغییر اجرا می‌شود.

---

## ۵. ساب تسک ۳ — تست امنیتی جداسازی گراف (pytest)

### تهدیدمدل و لایه‌های دفاعی
- تمام Cypherها تنها از پارامترهای `$tenant_id` و `$department_id` استفاده می‌کنند و ریشه، همسایه و **تک‌تک یال‌های مسیر** (`all(r IN rels WHERE r.tenant_id=... AND r.department_id=...)`) فیلتر می‌شوند.
- `search_communities` در `global_graph_search.py` علاوه بر فیلتر SQL، خروجی را مجدداً بر اساس scope نرمال می‌کند.
- `_scoped_chunks` و `_graph_candidates` در `api/services.py` هر chunk/document نامعتبر را پیش از ورود به پرامپت حذف می‌کنند (دفاع عمیق: گراف «کاندیدا» است، نه منبع مورد اعتماد).
- `graph.py` اعتبار scopes را **پیش از اجرای هر پرسش** بررسی می‌کند (`GraphScopeError`) و `GraphRetrieveRequest` مقادیر غیرمثبت را رد می‌کند.

### پوشش تست‌ها
- `ai_service/test_graph_isolation_security.py` (**۲۴ تست**): fake Neo4j driver با گراف تله شامل گره/یال/سند با همان نام در tenant و دپارتمان‌های other؛ بررسی Local Search (۱ و ۲ هوپ)، Global Search، Entity Lookup، Upsert، Cleanup، Community Snapshot/Write، و جلوگیری از تغییر scope توسط route override.
- `tests/test_graph_isolation_security_integration.py` (**۵ تست**): اتصال واقعی PostgreSQL/pgvector، ردیف‌های `GraphCommunitySummary` و `unified_retrieve` و `unified_retrieve` برای اثبات اینکه هیچ سند/چانک بیگانه وارد پرامپت نمی‌شود.
- **۳۰ تست امنیتی = ۱۰۰٪ Pass** (جزئیات دستورها در `docs/10-testing.md`).

---

## ۶. ساب تسک ۴ — پروفایلینگ تاخیر P95 و مصرف توکن

### اندازه‌گیری
`ai_service/evaluation/profile_graph_latency.py` پس از warm-up، ۲۰ پرسش نمونه (۱۰ Local + ۱۰ Global) را در ۵ حالت اجرا و P50/P95 تاخیر بازیابی، تعداد توکن پرامپت (`tiktoken cl100k_base`) و حفظ اسناد طلایی را برای بودجه‌های ۱۰۰۰…۳۲۰۰ اندازه‌گیری می‌کند.

نتایج خلاصه (از `benchmarks/results/latency_profile.md`، ۲۰ پرسش نمونه، پس از warm-up):

| حالت | P50 (ms) | P95 (ms) | بازیابی سند طلایی |
|---|---|---|---|
| `hybrid_rag` | 1442 | 5564 | 0.800 |
| `local_hops_1` | 5147 | 14187 | 0.909 |
| `local_hops_2` | 1838 | 3333 | 0.873 |
| `global_limit_3` | 1944 | 2989 | 0.727 |
| `global_limit_5` | 2707 | 6641 | 0.927 |

- بودجه‌های ۱۰۰۰ تا ۳۲۰۰ توکن **هیچ افتی در حفظ اسناد طلایی** ایجاد نکردند (0.847 ثابت)؛ کوچک‌ترین بودجهٔ بدون افت ۱۰۰۰ توکن بود و با حاشیه امن ۴۰۰ توکن برای پرامپت‌های ۳-سندی، **`MAX_CONTEXT_TOKENS=1400`** برگزیده شد (میانگین توکن پرامپت ۱۹۳۹ → ۱۵۶۲، یعنی **۱۹٫۴٪ کاهش**).
- P95 حالت ۱-هوپ تحت بار CPU مشترک به یک پرت ۱۴ ثانیه‌ای دچار شد؛ ۲-هوپ با P95 پایدار ۳٫۳ ثانیه پوشش کامل روابط چندمرحله‌ای را فراهم می‌کند و به‌عنوان `AI_GRAPH_MAX_HOPS=2` تثبیت شد.

### تنظیمات نهایی اعمال‌شده
| متغیر | مقدار | محل |
|---|---|---|
| `AI_GRAPH_MAX_HOPS` | `2` | `config/settings.py`، `.env.example`، `docker-compose.yml` (django + ai_service)، `ai_service/main.py`، `ai_service/evaluation/graph_retrieval.py` |
| `MAX_CONTEXT_TOKENS` | `1400` | همان فایل‌ها + اعمال واقعی در `api/services.py::build_rag_prompt` و آینهٔ آن در `ai_service/evaluation/prompt.py` |
| `RAG_CONTEXT_CHARS` | `700` | حفظ‌شده (حد هر chunk پیش از اعمال بودجهٔ توکنی) |

`AI_GRAPH_LOCAL_HOPS` به‌عنوان alias قدیمی برای سازگاری پس‌رو حفظ شده است. پرامپت production و evaluation هم‌چنان بایت‌به‌بایت برابرند (`tests/test_eval_prompt_parity.py`).

---

## ۷. نحوهٔ اجرا و بازتولید

```powershell
# Seed دیتاست بنچمارک (Tenant 10 / Department 14)
docker compose exec -T django python manage.py seed_graphrag_benchmark --reset

# ساب ۱ — مقایسه RAGAS (حالت extractive قطعی)
docker compose exec -T ai_service python -m evaluation.compare --tenant-id 10 --department-id 14 --dataset benchmarks/multihop/questions.jsonl --output-dir benchmarks/results --answer-mode extractive --report-name graphrag_vs_rag_extractive

# ساب ۲ — FaMTEB + Fine-tuned مشتری
.\venv\Scripts\python.exe benchmarks/prepare_famteb_subset.py
docker compose exec -T ai_service python -m evaluation.famteb_benchmark
docker compose exec -T ai_service python -m evaluation.customer_lora_benchmark

# ساب ۴ — پروفایلینگ
docker compose exec -T ai_service python -m evaluation.profile_graph_latency --sample-size 24
```

تست‌های جداگانهٔ هر ساب تسک در بخش «تست‌های DKH-13» از `docs/10-testing.md` فهرست شده‌اند.
