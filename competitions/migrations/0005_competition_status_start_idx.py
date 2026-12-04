from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("competitions", "0004_join_code"),
    ]

    operations = [
        migrations.AddIndex(
            model_name="competition",
            index=models.Index(fields=["status", "start_time"], name="comp_status_start_idx"),
        ),
    ]
