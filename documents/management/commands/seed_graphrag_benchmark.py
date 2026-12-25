"""
Seed the multi-hop GraphRAG benchmark corpus into a dedicated scope.

Creates (or reuses) a benchmark tenant/department, ingests the Persian
corpus under ``benchmarks/multihop/corpus`` as indexed documents with
embeddings, writes the entity graph described in ``benchmarks/multihop/
graph.json`` to Neo4j through the AI service, and stores community
summaries used by Global Graph search.

Everything is scoped to the benchmark tenant/department, so the command
is safe to run next to production tenants and is idempotent unless
``--reset`` is passed.

Example
-------
    python manage.py seed_graphrag_benchmark
    python manage.py seed_graphrag_benchmark --reset
"""

import json
from pathlib import Path

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.files.base import ContentFile
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from api.services import ai_service_post, generate_embeddings
from departments.models import Department
from documents.chunking import chunk_text
from documents.models import (
    Document,
    DocumentChunk,
    Embedding,
    GraphCommunitySummary,
)
from tenants.models import Tenant


BENCHMARK_DIR = Path("benchmarks") / "multihop"
DEFAULT_TENANT_NAME = "GraphRAG Benchmark Org"
DEFAULT_DEPARTMENT_NAME = "عملیات"
CHUNK_SIZE = 300
CHUNK_OVERLAP = 10

# Communities used by the Global Graph questions. ``documents`` lists the
# corpus filenames whose ids are stored as ``source_documents``.
COMMUNITIES = (
    {
        "community_id": "bench-community-contracts",
        "title": "زنجیره تصویب و تأیید قراردادهای پیمانکاران",
        "documents": [
            "01-آیین‌نامه-معاملات.txt",
            "02-دستورالعمل-ارزیابی-پیمانکاران.txt",
            "03-خط‌مشی-امنیت-اطلاعات.txt",
            "06-دستورالعمل-قرارداد-پیمانکاران.txt",
            "10-رویه-مدیریت-ریسک.txt",
        ],
        "summary_fa": (
            "کمیته معاملات قراردادهای بالای ۵ میلیارد ریال را با حداقل سه "
            "پیشنهاد قیمت و پس از دریافت تأییدیه امنیتی واحد امنیت اطلاعات "
            "تصویب می‌کند. پیمانکاران بر اساس امتیاز سالانه در سه سطح "
            "دسته‌بندی می‌شوند؛ سطح دو نیازمند بازرسی سالانه و گواهی انطباق "
            "امنیتی است و سطح سه فقط با قرارداد نظارتی، ضمانتنامه ۲۰ درصد و "
            "تأیید مدیر ریسک همکاری می‌کند. گزارش ریسک هر فصل به کمیته "
            "معاملات ارائه می‌شود."
        ),
        "key_points": [
            "تصویب قرارداد بالای ۵ میلیارد ریال با کمیته معاملات و حداقل سه پیشنهاد قیمت است.",
            "کمیته معاملات پیش از تصویب، تأییدیه امنیتی ۱۲ ماهه واحد امنیت اطلاعات را لازم دارد.",
            "پیمانکار سطح سه فقط با قرارداد نظارتی ۶ ماهه، ضمانتنامه ۲۰ درصد و تأیید مدیر ریسک همکاری می‌کند.",
            "پیمانکار سطح دو نیازمند بازرسی سالانه و گواهی انطباق امنیتی است.",
        ],
    },
    {
        "community_id": "bench-community-security",
        "title": "امنیت اطلاعات و حفاظت از داده محرمانه",
        "documents": [
            "03-خط‌مشی-امنیت-اطلاعات.txt",
            "04-خط‌مشی-حفاظت-داده.txt",
            "08-خط‌مشی-دورکاری.txt",
        ],
        "summary_fa": (
            "تأییدیه امنیتی را واحد امنیت اطلاعات صادر می‌کند و ۱۲ ماه اعتبار "
            "دارد. داده محرمانه معادل سطح ۳ طبقه‌بندی است و مالک داده مسئول "
            "طبقه‌بندی آن است. رمزنگاری در حالت سکون برای داده محرمانه الزامی "
            "است، انتقال آن فقط از کانال امن و با تأیید مالک داده مجاز است و "
            "تجهیزات دورکاران باید رمزنگاری‌شده باشد. لاگ‌های دسترسی ۱۸ ماه "
            "نگهداری می‌شوند و نشت داده حداکثر ظرف ۷۲ ساعت گزارش می‌شود."
        ),
        "key_points": [
            "تأییدیه امنیتی واحد امنیت اطلاعات ۱۲ ماه اعتبار دارد.",
            "داده محرمانه معادل سطح ۳ است و رمزنگاری در حالت سکون الزامی دارد.",
            "انتقال داده محرمانه فقط از کانال امن و با تأیید مالک داده مجاز است.",
            "لاگ دسترسی ۱۸ ماه نگهداری و نشت داده حداکثر ۷۲ ساعت گزارش می‌شود.",
        ],
    },
    {
        "community_id": "bench-community-finance",
        "title": "الزامات مالی و بودجه‌ای خریدها",
        "documents": [
            "01-آیین‌نامه-معاملات.txt",
            "05-رویه-بودجه-و-مالی.txt",
            "09-دستورالعمل-آموزش.txt",
        ],
        "summary_fa": (
            "هر خرید بالای ۵ میلیارد ریال باید در برنامه مالی سالانه ثبت شود. "
            "پیش‌پرداخت قرارداد حداکثر ۳۰ درصد مبلغ قرارداد است و پرداخت نهایی "
            "پس از تحویل و تأیید واحد نظارت انجام می‌شود. بودجه آموزش کارکنان "
            "حداقل ۲ درصد هزینه‌های پرسنلی است و سقف تنخواه هر واحد ۲۰۰ میلیون "
            "ریال است. هزینه دوره آگاهی امنیتی پیمانکاران بر عهده کارفرما است."
        ),
        "key_points": [
            "خرید بالای ۵ میلیارد ریال باید در برنامه مالی سالانه درج شود.",
            "پیش‌پرداخت قرارداد حداکثر ۳۰ درصد و پرداخت نهایی پس از تأیید واحد نظارت است.",
            "بودجه آموزش کارکنان حداقل ۲ درصد هزینه‌های پرسنلی است.",
            "سقف تنخواه هر واحد ۲۰۰ میلیون ریال است.",
        ],
    },
    {
        "community_id": "bench-community-people",
        "title": "منابع انسانی، دورکاری و آموزش",
        "documents": [
            "02-دستورالعمل-ارزیابی-پیمانکاران.txt",
            "07-آیین‌نامه-منابع-انسانی.txt",
            "08-خط‌مشی-دورکاری.txt",
            "09-دستورالعمل-آموزش.txt",
        ],
        "summary_fa": (
            "مرخصی استحقاقی سالانه کارکنان ۲۶ روز کاری و ساعات کاری هفتگی "
            "۴۴ ساعت است. کارکنان دورکار باید توافقنامه دورکاری را امضا کنند، "
            "تجهیزات رمزنگاری‌شده دریافت کنند و دوره آگاهی امنیتی ۴ ساعته را "
            "پیش از شروع دورکاری بگذرانند. جلسات حضوری دورکاران هر دو هفته یک "
            "بار الزامی است. گواهی‌های آموزشی هر ۲ سال تمدید می‌شوند."
        ),
        "key_points": [
            "مرخصی استحقاقی سالانه ۲۶ روز کاری و ساعات کاری هفتگی ۴۴ ساعت است.",
            "دورکاران باید توافقنامه دورکاری امضا کنند و دوره آگاهی امنیتی ۴ ساعته بگذرانند.",
            "دوره آگاهی امنیتی سالانه برای کارکنان و پیمانکاران سطح دو الزامی است.",
            "گواهی‌های آموزشی هر ۲ سال باید تمدید شوند.",
        ],
    },
)


def _normalize(value):
    import sys

    ai_service_dir = str(Path(settings.BASE_DIR) / "ai_service")
    if ai_service_dir not in sys.path:
        sys.path.insert(0, ai_service_dir)
    from entity_resolution import normalize_persian  # noqa: PLC0415

    return normalize_persian(value)


class Command(BaseCommand):
    help = "Seed the Persian multi-hop GraphRAG benchmark corpus and graph."

    def add_arguments(self, parser):
        parser.add_argument("--tenant", default=DEFAULT_TENANT_NAME)
        parser.add_argument("--department", default=DEFAULT_DEPARTMENT_NAME)
        parser.add_argument(
            "--benchmark-dir",
            default=None,
            help="Directory holding corpus/, graph.json (default: benchmarks/multihop).",
        )
        parser.add_argument(
            "--reset",
            action="store_true",
            help="Remove existing benchmark documents, graph and communities first.",
        )

    def _benchmark_dir(self, options):
        if options["benchmark_dir"]:
            return Path(options["benchmark_dir"])
        return Path(settings.BASE_DIR) / BENCHMARK_DIR

    def _resolve_user(self, tenant, department):
        user_model = get_user_model()
        user = user_model.objects.filter(
            tenant=tenant, username="benchmark_admin"
        ).first()
        if user is not None:
            return user
        user = user_model(
            username="benchmark_admin",
            email="benchmark@example.invalid",
            tenant=tenant,
            department=department,
            role="Admin",
            is_active=True,
        )
        user.set_unusable_password()
        user.save()
        return user

    def _delete_existing(self, tenant, department):
        documents = list(
            Document.objects.filter(tenant=tenant, department=department)
        )
        for document in documents:
            try:
                ai_service_post(
                    "/api/graph/cleanup/",
                    json={
                        "tenant_id": tenant.id,
                        "department_id": department.id,
                        "document_id": document.id,
                        "chunk_ids": list(
                            document.chunks.values_list("id", flat=True)
                        ),
                    },
                )
            except Exception as exc:  # pragma: no cover - best effort
                self.stderr.write(f"graph cleanup skipped: {exc}")
            if document.file_path:
                try:
                    document.file_path.delete(save=False)
                except Exception:
                    pass
            document.delete()

        GraphCommunitySummary.objects.filter(
            tenant=tenant, department=department
        ).delete()

        return len(documents)

    def _ingest_document(self, path, tenant, department, user, model_name):
        text = path.read_text(encoding="utf-8")
        chunks = chunk_text(
            text, chunk_size=CHUNK_SIZE, overlap_percent=CHUNK_OVERLAP
        )
        if not chunks:
            raise CommandError(f"{path.name} produced no chunks.")

        document = Document(
            tenant=tenant,
            title=path.name,
            file_type="text/plain",
            status="Processing",
            uploaded_by=user,
            department=department,
            file_size=len(text.encode("utf-8")),
        )
        document.file_path.save(
            path.name, ContentFile(text.encode("utf-8")), save=False
        )
        document.save()

        with transaction.atomic():
            chunk_objects = [
                DocumentChunk(
                    document=document,
                    content=chunk,
                    chunk_index=index,
                )
                for index, chunk in enumerate(chunks)
            ]
            DocumentChunk.objects.bulk_create(chunk_objects)

            vectors, _dimension, used_model = generate_embeddings(
                [item.content for item in chunk_objects],
                tenant_id=tenant.id,
                return_model_name=True,
            )
            if len(vectors) != len(chunk_objects):
                raise CommandError("Embedding count does not match chunk count.")

            Embedding.objects.bulk_create(
                [
                    Embedding(
                        chunk=item,
                        embedding_vector=vector,
                        model_name=used_model or model_name,
                    )
                    for item, vector in zip(chunk_objects, vectors)
                ]
            )

            document.status = "Indexed"
            document.save(update_fields=["status"])

        return document, list(DocumentChunk.objects.filter(document=document).order_by("chunk_index"))

    def _entity_payload(self, entity, normalized):
        aliases = []
        for alias in entity.get("aliases", []):
            normalized_alias = _normalize(alias)
            if normalized_alias and normalized_alias not in aliases:
                aliases.append(normalized_alias)
        if normalized and normalized not in aliases:
            aliases.append(normalized)
        return {
            "node_key": entity["key"],
            "name": normalized,
            "type": entity["type"],
            "description": entity.get("name", ""),
            "aliases": aliases,
        }

    def _seed_graph(self, tenant, department, graph_spec, documents_by_title):
        entities = graph_spec["entities"]
        relations = graph_spec["relations"]

        normalized_by_name = {}
        for entity in entities:
            normalized_by_name[entity["name"]] = _normalize(entity["name"])

        # Map each entity to every chunk where its name or an alias appears.
        mentions = {entity["name"]: [] for entity in entities}
        for title, (document, chunks) in documents_by_title.items():
            for chunk in chunks:
                chunk_text_normalized = _normalize(chunk.content)
                for entity in entities:
                    variants = [entity["name"], *entity.get("aliases", [])]
                    if any(
                        _normalize(variant)
                        and _normalize(variant) in chunk_text_normalized
                        for variant in variants
                    ):
                        mentions[entity["name"]].append((document.id, chunk.id))

        upserted = 0
        entity_by_name = {entity["name"]: entity for entity in entities}

        # One upsert per chunk with every entity mentioned in that chunk.
        for title, (document, chunks) in documents_by_title.items():
            for chunk in chunks:
                chunk_text_normalized = _normalize(chunk.content)
                chunk_entities = []
                for entity in entities:
                    variants = [entity["name"], *entity.get("aliases", [])]
                    if any(
                        _normalize(variant)
                        and _normalize(variant) in chunk_text_normalized
                        for variant in variants
                    ):
                        chunk_entities.append(
                            self._entity_payload(
                                entity, normalized_by_name[entity["name"]]
                            )
                        )
                if not chunk_entities:
                    continue
                ai_service_post(
                    "/api/graph/upsert/",
                    json={
                        "tenant_id": tenant.id,
                        "department_id": department.id,
                        "document_id": document.id,
                        "chunk_ids": [chunk.id],
                        "entities": chunk_entities,
                        "relationships": [],
                    },
                )
                upserted += len(chunk_entities)

        # Relations are written against the document that states them.
        edges = 0
        for relation in relations:
            source = relation["source"]
            target = relation["target"]
            title = relation["doc"]
            if source not in entity_by_name or target not in entity_by_name:
                raise CommandError(
                    f"Relation references unknown entity: {source} -> {target}"
                )
            if title not in documents_by_title:
                raise CommandError(f"Relation references unknown document: {title}")
            document, _chunks = documents_by_title[title]
            source_mentions = mentions.get(source) or []
            chunk_id = next(
                (
                    chunk_id
                    for doc_id, chunk_id in source_mentions
                    if doc_id == document.id
                ),
                source_mentions[0][1] if source_mentions else 0,
            )
            payload_entities = [
                self._entity_payload(
                    entity_by_name[source], normalized_by_name[source]
                ),
                self._entity_payload(
                    entity_by_name[target], normalized_by_name[target]
                ),
            ]
            ai_service_post(
                "/api/graph/upsert/",
                json={
                    "tenant_id": tenant.id,
                    "department_id": department.id,
                    "document_id": document.id,
                    "chunk_ids": [chunk_id],
                    "entities": payload_entities,
                    "relationships": [
                        {
                            "source": source,
                            "target": target,
                            "type": relation["type"],
                            "weight": relation.get("weight", 0.8),
                        }
                    ],
                },
            )
            edges += 1

        return {
            "entities": len(entities),
            "entity_mentions": upserted,
            "relations": edges,
        }

    def _seed_communities(self, tenant, department, documents_by_title, model_name):
        created = 0
        for spec in COMMUNITIES:
            document_ids = [
                documents_by_title[title][0].id
                for title in spec["documents"]
                if title in documents_by_title
            ]
            embedding_text = spec["summary_fa"] + "\n" + "\n".join(
                spec["key_points"]
            )
            vectors, _dimension, used_model = generate_embeddings(
                [embedding_text],
                tenant_id=tenant.id,
                return_model_name=True,
            )
            GraphCommunitySummary.objects.update_or_create(
                tenant=tenant,
                department=department,
                community_id=spec["community_id"],
                defaults={
                    "level": 0,
                    "title": spec["title"],
                    "summary_fa": spec["summary_fa"],
                    "summary_en": "",
                    "key_points": spec["key_points"],
                    "source_documents": document_ids,
                    "entity_count": len(spec["key_points"]),
                    "score": 1.0,
                    "summary_vector": vectors[0],
                    "model_name": used_model or model_name,
                    "source_signature": spec["community_id"],
                },
            )
            created += 1
        return created

    def handle(self, *args, **options):
        benchmark_dir = self._benchmark_dir(options)
        corpus_dir = benchmark_dir / "corpus"
        graph_path = benchmark_dir / "graph.json"

        if not corpus_dir.is_dir():
            raise CommandError(f"Corpus directory not found: {corpus_dir}")
        if not graph_path.exists():
            raise CommandError(f"Graph spec not found: {graph_path}")

        corpus_files = sorted(corpus_dir.glob("*.txt"))
        if len(corpus_files) < 2:
            raise CommandError("Benchmark corpus must contain at least 2 documents.")

        tenant, _ = Tenant.objects.get_or_create(
            name=options["tenant"], defaults={"is_active": True}
        )
        department, _ = Department.objects.get_or_create(
            tenant=tenant, name=options["department"]
        )
        user = self._resolve_user(tenant, department)

        removed = 0
        if options["reset"]:
            removed = self._delete_existing(tenant, department)

        base_model_name = getattr(
            settings,
            "EMBEDDING_BASE_MODEL_NAME",
            "intfloat/multilingual-e5-small",
        )

        documents_by_title = {}
        for path in corpus_files:
            existing = Document.objects.filter(
                tenant=tenant, department=department, title=path.name
            ).first()
            if existing is not None:
                chunks = list(
                    existing.chunks.order_by("chunk_index")
                )
                documents_by_title[path.name] = (existing, chunks)
                continue
            document, chunks = self._ingest_document(
                path, tenant, department, user, base_model_name
            )
            documents_by_title[path.name] = (document, chunks)
            self.stdout.write(
                f"indexed {path.name} ({len(chunks)} chunks)"
            )

        graph_spec = json.loads(graph_path.read_text(encoding="utf-8"))
        graph_summary = self._seed_graph(
            tenant, department, graph_spec, documents_by_title
        )
        communities = self._seed_communities(
            tenant, department, documents_by_title, base_model_name
        )

        summary = {
            "tenant_id": tenant.id,
            "tenant": tenant.name,
            "department_id": department.id,
            "department": department.name,
            "documents": len(documents_by_title),
            "chunks": sum(len(chunks) for _doc, chunks in documents_by_title.values()),
            "removed_documents": removed,
            "graph": graph_summary,
            "communities": communities,
        }
        self.stdout.write(json.dumps(summary, ensure_ascii=False, indent=2))
