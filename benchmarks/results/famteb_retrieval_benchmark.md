# بنچمارک بازیابی FaMTEB: مدل پایه در برابر مدل Fine-tuned

- تاریخ اجرا: `2026-12-25T07:14:39.828139+00:00`
- tenant مدل Fine-tuned: `1`
- معیارها: `NDCG@10`، `MRR` و `Recall@10` ( FaMTEB / MTEB retrieval )

## نتایج عددی

| مجموعه دادگان | مدل | NDCG@10 | MRR | Recall@10 | تعداد پرسش |
|---|---|---|---|---|---|
| `famteb_persian_web` | پایه (`intfloat/multilingual-e5-small`) | 0.8729 | 0.9018 | 0.7761 | 60 |
| `famteb_persian_web` | Fine-tuned (`tenant-1-lora-v1`) | 0.8892 | 0.9048 | 0.7962 | 60 |
| **اختلاف (`famteb_persian_web`)** | Fine-tuned − Base | +0.0163 | +0.0030 | +0.0200 | — |
| `customer_multihop` | پایه (`intfloat/multilingual-e5-small`) | 0.9190 | 0.9706 | 0.9828 | 34 |
| `customer_multihop` | Fine-tuned (`tenant-1-lora-v1`) | 0.9186 | 0.9706 | 0.9828 | 34 |
| **اختلاف (`customer_multihop`)** | Fine-tuned − Base | -0.0004 | +0.0000 | +0.0000 | — |

## یادداشت روش‌شناسی

- مجموعه `famteb_persian_web` زیرمجموعه قطعی (seed=42) از `mteb/PersianWebDocumentRetrieval` است: ۶۰ پرسش با qrels مثبت، ۹۰۱ سند فهرست و qrels محدود به همان مجموعه (برای اجرای CPU-only).
- مجموعه `customer_multihop` شامل ۵۰ سند سیاست سازمانی فارسی و ۳۴ پرسش چندمرحله‌ای با qrels طلایی `required_documents` است.
- مدل پایه در پلتفرم `intfloat/multilingual-e5-small` است؛ اگر در محیط دیگری Hakim/BGE-m3 پیکربندی شود، همان مسیر `adapters.manager.encode` بدون تغییر کد استفاده می‌شود.
- بردارها L2 نرمال شده و شباهت کسینوسی محاسبه شده است.
