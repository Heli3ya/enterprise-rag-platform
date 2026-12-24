"""Build and store a tenant's embedding training dataset (DKH-12 subtask 1)."""

from django.core.management.base import BaseCommand, CommandError

from documents.embedding_dataset import (
    DatasetBuildError,
    build_training_dataset,
    store_dataset,
)


class Command(BaseCommand):
    help = "Generate synthetic + feedback training pairs for a tenant."

    def add_arguments(self, parser):
        parser.add_argument("--tenant-id", type=int, required=True)
        parser.add_argument("--version", type=int, default=1)
        parser.add_argument("--max-chunks", type=int, default=None)

    def handle(self, *args, **options):
        tenant_id = options["tenant_id"]
        version = options["version"]
        try:
            rows, stats = build_training_dataset(
                tenant_id,
                version=version,
                max_chunks=options.get("max_chunks"),
            )
            stored = store_dataset(tenant_id, version, rows, stats)
        except DatasetBuildError as exc:
            raise CommandError(str(exc)) from exc

        self.stdout.write(
            self.style.SUCCESS(
                f"Stored {stored['counts']['total']} pairs at {stored['dataset_key']}"
            )
        )
