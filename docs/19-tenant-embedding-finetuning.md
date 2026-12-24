# ۱۹. توسعهٔ پایپ‌لاین Fine-tuning اختیاری مدل‌های Embedding اختصاصی سازمان (DKH-12)

## هدف

بدنهٔ اصلی مدل Embedding (`intfloat/multilingual-e5-small`) عمومی و بدون تغییر باقی می‌ماند، اما برای هر سازمان یک لایهٔ سبک **LoRA** روی دادگان همان سازمان و بازخوردهای ثبت‌شدهٔ آن آموزش داده می‌شود. آداپتور آموزش‌دیده در Object Storage با نسخه‌بندی ذخیره می‌شود، میکروسرویس FastAPI به‌صورت پویا آن را برای درخواست‌های همان سازمان بارگذاری می‌کند و Re-indexing بردارها در پس‌زمینه و **بدون قطعی جست‌وجو** انجام می‌شود؛ پس از اتمام، فیلد `model_name` ردیف‌های جدول `Embedding` به نام نسخهٔ جدید به‌روز و جابه‌جایی اتمیک فعال می‌شود.

## معماری و جریان کلی

```
اسناد سازمان (DocumentChunk فعال)
        │
        ▼
[ساب ۱] documents/embedding_dataset.py
   ├─ تولید پرسش مصنوعی از هر چانک با LLM سازمان (با fallback قطعی)
   ├─ استخراج زوج مثبت از AnswerFeedback(is_positive=True)
   ├─ استخراج Hard Negative صریح از AnswerFeedback(is_positive=False)
   └─ استخراج Hard Negative با شباهت Embedding فعلی
        │  train.jsonl / val.jsonl / manifest.json
        ▼
Object Storage: tenants/<tenant_id>/datasets/v<version>/
        │
        ▼
[ساب ۲] Celery task روی صف training → ai_service/lora_training.py
   ├─ SentenceTransformer(base, device) + PEFT LoraConfig روی query/key/value/dense
   ├─ MultipleNegativesRankingLoss + AdamW (حلقهٔ دستی، بدون دست‌زدن به وزن‌های پایه)
   └─ ذخیرهٔ adapter_config.json + adapter_model.safetensors + manifest.json
        │  tenants/<tenant_id>/adapters/v<version>/
        ▼
[ساب ۴] Celery task reindex_tenant_embeddings (صف پیش‌فرض)
   ├─ برای هر بچ چانک فعال: POST /api/embed/ با tenant_id و model_version_id
   ├─ درج بردارها با model_name = tenant-<id>-lora-v<version> (کلید یکتای chunk+model_name)
   ├─ پس از پوشش کامل: activate_embedding_model (تراکنش + قفل ردیف)
   └─ باطل‌سازی کش اشاره‌گر آداپتور در Redis
        │
        ▼
[ساب ۳] ai_service/adapters.py
   ├─ resolve_descriptor: Redis → جدول documents_tenantembeddingmodel
   ├─ دانلود آداپتور از Object Storage + بررسی SHA-256
   ├─ PeftModel(adapter_name="__base__") + load_adapter/set_adapter/delete_adapter (LRU)
   └─ encode(): در صورت نبود/خرابی آداپتور → disable_adapter() روی مدل پایه
```

## ساب‌تسک ۱ — تولید دیتاست آموزشی

فایل‌ها: `documents/embedding_dataset.py`، `documents/management/commands/build_embedding_dataset.py`

- **زوج‌های سنتتیک:** برای هر چانک فعالِ اسناد غیرآرشیوی همان سازمان، از `/api/llm/` (با مدل Ollama سازمان) پرسش تولید می‌شود؛ در صورت خطا/تأخیر LLM، پرسش‌های قطعی جایگزین تولید می‌شوند (`stats["fallback_questions"]`).
- **بازخورد مثبت:** از `AnswerFeedback` با `answer__is_complete=True` و `is_positive=True`، چانک‌های ارجاع‌شده در `answer.citations` به‌عنوان مثبت استفاده می‌شوند (`source="feedback_positive"`).
- **Hard Negative صریح:** بازخورد منفی همان پرسش، چانک‌های ارجاع‌شده را به‌عنوان منفی صریح به ردیف مثبت همان پرسش متصل می‌کند (`explicit_hard_negative_rows`).
- **Hard Negative با شباهت:** برای هر ردیف، چانک‌های نزدیک‌تر از نظر کسینوسی (به‌جز مثبت خودش) به‌عنوان منفی انتخاب می‌شوند؛ در صورت خطای Embedder، fallback ترتیبی فعال می‌شود.
- **محدودیت‌ها:** `EMBEDDING_DATASET_MAX_CHUNKS=200`، `EMBEDDING_QUESTIONS_PER_CHUNK=2`، `EMBEDDING_HARD_NEGATIVES=2`، `EMBEDDING_MIN_DATASET_PAIRS=4`، `EMBEDDING_HARD_NEGATIVE_POOL=80`.
- **قالب خروجی:** هر ردیف JSONL شامل `anchor, positive, negatives[], source, chunk_id, department_id` است. تقسیم train/val با بذر قطعی `sha256(tenant:version)` (۱۰٪ اعتبارسنجی برای دیتاست‌های ۵ ردیف به بالا) و ذخیره در `tenants/<tenant_id>/datasets/v<version>/` همراه `manifest.json` و `dataset_sha256`.
- **جداسازی سازمان:** همهٔ کوئری‌ها با `document__tenant_id=tenant_id` محدود می‌شوند؛ چانک سازمان دیگر نه مثبت می‌شود و نه منفی.
- **CLI:** `python manage.py build_embedding_dataset --tenant-id 1 --version 1 --max-chunks 20`.

## ساب‌تسک ۲ — جاب آموزش LoRA و ثبت مدل

فایل‌ها: `ai_service/lora_training.py`، `documents/models.py` (`TenantEmbeddingModel`)، `documents/tasks.py`، `documents/migrations/0019_tenant_embedding_model.py`، `ai_service/object_storage.py`، `documents/object_storage.py`

- **مدل پایه ثابت:** `SentenceTransformer` بارگذاری و فریز می‌شود؛ `peft.get_peft_model` فقط آداپتور LoRA (`r=8`, `alpha=16`, `dropout=0.05`) روی ماژول‌های `query,key,value,dense` (یا `all-linear` در نبود آن‌ها) اضافه می‌کند. هیچ فایلی از مدل پایه بازنویسی یا آپلود نمی‌شود.
- **تابع هزینه:** `MultipleNegativesRankingLoss` با حلقهٔ آموزش دستی `AdamW` (بدون نیاز به بستهٔ `datasets`)؛ سه ستون `anchor/positive/negative` برای هر بچ ساخته می‌شود و منفی درون‌بچی هم پوشش داده می‌شود.
- **کنترل‌های CPU:** `AI_LORA_EPOCHS=1`، `AI_LORA_LEARNING_RATE=2e-4`، `AI_LORA_BATCH_SIZE=2`، `AI_LORA_MAX_STEPS=40`، `AI_LORA_MAX_LENGTH=256`، `AI_TORCH_THREADS=2`؛ همین‌ها روی CPU بدون GPU قابل اجرا هستند.
- **خروجی نسخه‌دار:** `tenants/<tenant_id>/adapters/v<version>/adapter_config.json`، `adapter_model.safetensors`، `manifest.json` (شامل `adapter_sha256`، `metrics`، `base_model_name`، `dataset_key`).
- **ثبت در Django:** مدل `TenantEmbeddingModel` با وضعیت‌های `pending/training/ready/reindexing/active/failed/archived`، قید یکتای `(tenant, version)`، قید یکتای جزئی «فقط یک نسخهٔ فعال برای هر سازمان» (`one_active_embedding_model_per_tenant`) و نام `tenant-<tenant_id>-lora-v<version>`.
- **صف اختصاصی:** تسک‌های `documents.build_tenant_embedding_dataset` و `documents.train_tenant_embedding_model` با `CELERY_TASK_ROUTES` به صف `training` (`celery_worker_training` با `concurrency=1`) می‌روند و در سرویس AI با `training_lock` سریال می‌شوند.
- **خطا:** هر خطای آموزش، وضعیت نسخه را `failed` و `error_message` را ثبت می‌کند و نسخهٔ فعال قبلی دست‌نخورده می‌ماند.
- **کلید یکتا در Embedding:** قید `unique_chunk_embedding_model` روی `(chunk, model_name)` اجازه می‌دهد بردارهای نسخهٔ قبلی و جدید کنار هم بمانند تا Rollback بدون محاسبهٔ مجدد ممکن باشد.

## ساب‌تسک ۳ — بارگذاری پویا (Dynamic Adapter Loading)

فایل‌ها: `ai_service/adapters.py`، `ai_service/main.py`، `api/services.py`

- **ورودی‌های `/api/embed/`:** علاوه بر `texts`، دو فیلد اختیاری `tenant_id` و `model_version_id` اضافه شده است. خروجی شامل `embeddings`، `dimension` و `model_name` است.
- **مسیریابی:** `AdapterManager.encode` ابتدا `resolve_descriptor` را صدا می‌زند:
  - اگر `model_version_id` داده شده باشد (مسیر Re-index)، مستقیم نسخهٔ مشخص از جدول خوانده می‌شود.
  - در غیر این صورت اشاره‌گر فعال از Redis (`embedding:active:<tenant>:<generation>`) خوانده می‌شود؛ در صورت نبود کش، `fetch_active_model` از جدول `documents_tenantembeddingmodel` (فقط `is_active=TRUE AND status='active' AND adapter_key<>''`) استفاده می‌کند. نتیجهٔ منفی (`{"_none": true}`) هم کش می‌شود.
- **بارگذاری:** مدل سروینگ یک‌بار با `PeftModel(auto_model, LoraConfig(...), adapter_name="__base__")` پوشانده می‌شود؛ آداپتور هر سازمان با نام `adapter_<id>` بارگذاری و با `set_adapter` فعال می‌شود. آداپتورهای اخیر در حافظه (LRU با ظرفیت `AI_ADAPTER_CACHE_SIZE=4`) و روی دیسک (`AI_ADAPTER_CACHE_DIR`) نگه داشته می‌شوند.
- **بررسی صحت:** قبل از بارگذاری، `sha256` فایل وزن‌ها با `adapter_sha256` ثبت‌شده مقایسه می‌شود؛ عدم تطابق باعث رد آداپتور می‌شود.
- **Fallback خودکار:** اگر سازمان آداپتور فعال نداشته باشد یا بارگذاری/بررسی صحت شکست بخورد، پاسخ با `disable_adapter()` و مدل پایهٔ دست‌نخورده تولید می‌شود و `model_name` برابر نام مدل پایه برمی‌گردد.
- **جست‌وجوی برداری:** `/api/vector-search/` بردار پرسش را از همان مسیر (`encode_query`) می‌گیرد، نام نسخهٔ فعال را در `WHERE e.model_name = %s` اعمال می‌کند (جلوگیری از اختلاط بردارهای دو فضای متفاوت) و `model_name` را در پاسخ برمی‌گرداند.
- **هم‌روندی:** همهٔ عملیات encode/switch زیر `inference_lock` انجام می‌شود تا سوییچ آداپتور در میانهٔ درخواست هم‌زمان رخ ندهد.

## ساب‌تسک ۴ — Re-indexing بدون قطعی و APIهای مدیریت مدل

فایل‌ها: `documents/tasks.py` (`train_tenant_embedding_model`, `reindex_tenant_embeddings`)، `documents/embedding_lifecycle.py`، `api/embedding_views.py`، `api/urls.py`

- **جریان کامل:** `POST /api/admin/embedding-models/train/` → ساخت نسخهٔ `pending` با شمارهٔ نسخهٔ بعدی (قفل ردیف Tenant) → صف `training` → تسک آموزش (ساخت/ذخیرهٔ دیتاست + فراخوانی `/api/embedding/train/`) → وضعیت `ready` → صف پیش‌فرض `reindex_tenant_embeddings`.
- **Re-index بدون قطعی:** تسک Re-index وضعیت را `reindexing` و `progress_total` را تعداد چانک‌های فعال می‌کند و چانک‌ها را بچ‌بچ (`EMBEDDING_REINDEX_BATCH_SIZE=32`) با `model_version_id` جدید Embed می‌کند و با `bulk_create(update_conflicts=True, unique_fields=["chunk","model_name"])` می‌نویسد. تا پیش از پایان کامل، نسخهٔ فعال قبلی و بردارهایش پاسخ‌دهندهٔ جست‌وجو هستند؛ بنابراین جست‌وجو در تمام مدت Re-index در دسترس است. قفل Redis (`embedding_reindex:<tenant>`) از اجرای هم‌زمان دو Re-index برای یک سازمان جلوگیری می‌کند.
- **جابه‌جایی اتمیک:** پس از پوشش کامل (`embedding_vectors_complete`)، `activate_embedding_model` در یک تراکنش با `select_for_update` نسخهٔ فعال قبلی را به `ready/is_active=False` و نسخهٔ جدید را `active/is_active=True` می‌کند (قید یکتای جزئی پشتوانهٔ دیتابیس است) و پس از commit کش Redis را با `POST /api/embedding/invalidate/` باطل می‌کند. در خطا، نسخهٔ نامزد `failed` می‌شود و نسخهٔ فعال قبلی دست‌نخورده می‌ماند.
- **APIهای مدیریت (فقط Admin و محدود به Tenant از JWT):**
  - `GET /api/admin/embedding-models/` — فهرست نسخه‌ها + `active_model` (فیلتر `?status=`)
  - `POST /api/admin/embedding-models/train/` — شروع آموزش (۴۰۰ بدون چانک فعال، ۴۰۹ اگر جابی در جریان باشد، ۵۰۳ اگر صف در دسترس نباشد)
  - `GET /api/admin/embedding-models/<id>/` — جزئیات، درصد پیشرفت، متریک‌ها، خطا
  - `POST /api/admin/embedding-models/<id>/activate/` — فعال‌سازی نسخهٔ آماده با بردارهای کامل
  - `POST /api/admin/embedding-models/<id>/rollback/` — بازگشت به نسخهٔ آموزش‌دیدهٔ قبلی؛ اگر نسخهٔ قبلی وجود نداشته باشد، سازمان به مدل پایه برمی‌گردد (`rolled_back_to: "base"`) بدون حذف آداپتور و بردارها
  - `POST /api/admin/embedding-models/<id>/reindex/` — اجرای مجدد Re-index برای یک نسخهٔ موجود

## تنظیمات و متغیرهای محیطی

| متغیر | پیش‌فرض | توضیح |
|---|---|---|
| `EMBEDDING_BASE_MODEL_NAME` | `intfloat/multilingual-e5-small` | نام مدل پایه برای ثبت نسخه |
| `EMBEDDING_DATASET_MAX_CHUNKS` | `200` | سقف چانک در ساخت دیتاست |
| `EMBEDDING_QUESTIONS_PER_CHUNK` | `2` | تعداد پرسش سنتتیک هر چانک |
| `EMBEDDING_HARD_NEGATIVES` | `2` | تعداد منفی سخت هر ردیف |
| `EMBEDDING_MIN_DATASET_PAIRS` | `4` | حداقل زوج برای شروع آموزش |
| `EMBEDDING_REINDEX_BATCH_SIZE` | `32` | اندازهٔ بچ Re-index |
| `OBJECT_STORAGE_BACKEND` | `local` (در Compose: `s3`) | backend ذخیره‌سازی |
| `OBJECT_STORAGE_ENDPOINT` / `OBJECT_STORAGE_BUCKET` | `http://minio:9000` / `rag-models` | MinIO/S3 |
| `OBJECT_STORAGE_ACCESS_KEY` / `OBJECT_STORAGE_SECRET_KEY` | `minioadmin` | کلیدهای دسترسی |
| `AI_LORA_EPOCHS` / `AI_LORA_BATCH_SIZE` / `AI_LORA_MAX_STEPS` | `1` / `2` / `40` | کنترل هزینهٔ آموزش |
| `AI_LORA_R` / `AI_LORA_ALPHA` / `AI_LORA_DROPOUT` | `8` / `16` / `0.05` | پارامترهای LoRA |
| `AI_EMBEDDING_TRAIN_TIMEOUT` | `900` | مهلت HTTP آموزش در Django |
| `AI_ADAPTER_POINTER_TTL` | `30` | TTL کش اشاره‌گر فعال |
| `AI_ADAPTER_CACHE_SIZE` | `4` | تعداد آداپتور گرم در حافظه |
| `AI_ADAPTER_CACHE_DIR` | `/tmp/rag-adapters` | مسیر کش محلی آداپتور |

## اثبات اجرای زنده (سازمان نمونه: Tenant 1 با ۱۱۹ چانک فعال)

- `POST /api/admin/embedding-models/train/` → نسخهٔ `tenant-1-lora-v1` (id=1) با وضعیت `pending`.
- دیتاست ساخته‌شده: ۱۲ زوج در `tenants/1/datasets/v1/` (شامل manifest و val).
- آداپتور در MinIO: `tenants/1/adapters/v1/adapter_model.safetensors` (۲٫۷ مگابایت)، `adapter_config.json`، `manifest.json`؛ `trainable_params=669696`.
- Re-index: ۱۱۹ چانک، پیشرفت تا ۱۰۰٪؛ در حین Re-index جست‌وجو پاسخ ۲۰۰ داد و پس از اتمام `Embedding` دارای ۱۱۹ ردیف با `model_name='tenant-1-lora-v1'` در کنار ۱۱۹ ردیف مدل پایه شد.
- مسیریابی AI: `tenant_id=1` → `model_name="tenant-1-lora-v1"` (کسینوس ۰٫۹۹۹۳۷۷ نسبت به مدل پایه، یعنی بردارها واقعاً از آداپتور آمده‌اند)؛ بدون `tenant_id` و `tenant_id=9` → `intfloat/multilingual-e5-small` (کسینوس ۱٫۰).
- Rollback: `POST /api/admin/embedding-models/1/rollback/` → `rolled_back_to="base"` و پس از آن پاسخ AI برای Tenant 1 مدل پایه شد؛ سپس `POST /api/admin/embedding-models/1/activate/` نسخهٔ LoRA را دوباره فعال کرد.
- وضعیت نهایی: `tenant-1-lora-v1` با `status=active` و `is_active=True`.

## محدودیت‌ها و نکات

- آموزش روی CPU (بدون GPU) با `AI_LORA_MAX_STEPS` و اندازهٔ دیتاست کوچک قابل اجراست؛ برای کیفیت بالاتر در محیط تولید GPU و دیتاست بزرگ‌تر توصیه می‌شود.
- ساخت دیتاست برای هر چانک یک فراخوانی LLM دارد؛ روی سخت‌افزار کوچک `EMBEDDING_DATASET_MAX_CHUNKS` را پایین نگه دارید (در نبود LLM، پرسش‌های قطعی جایگزین می‌شوند).
- هنگام `docker compose build` روی ماشینی که تصویر پایه را دارد، لایهٔ `pip install` به‌خاطر افزوده‌شدن `peft`/`accelerate`/`boto3` بازسازی می‌شود؛ برای اثبات محلی بدون بازسازی کامل، همان کد در کانتینرهای در حال اجرا کپی و وابستگی‌ها نصب شد.
