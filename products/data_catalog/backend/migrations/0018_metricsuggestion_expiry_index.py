from django.db import migrations, models

from posthog.migration_helpers import SafeAddIndexConcurrently


class Migration(migrations.Migration):
    atomic = False

    dependencies = [
        ("data_catalog", "0017_metricsuggestion_edit_before_save_renewed_at"),
    ]

    operations = [
        SafeAddIndexConcurrently(
            model_name="metricsuggestion",
            index=models.Index(
                condition=models.Q(("dismissed", False)),
                fields=["renewed_at"],
                name="dc_metric_sugg_expiry_idx",
            ),
        ),
    ]
