from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("judging", "0002_memory_limit_verdict"),
    ]

    operations = [
        migrations.AddIndex(
            model_name="submission",
            index=models.Index(fields=["session", "kind", "status", "created_at"], name="sub_sess_kind_stat_idx"),
        ),
    ]
