from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("exams", "0004_attempts_and_controls"),
    ]

    operations = [
        migrations.AddIndex(
            model_name="examsession",
            index=models.Index(fields=["competition", "superseded_at", "started_at"], name="exam_comp_curr_start_idx"),
        ),
        migrations.AddIndex(
            model_name="examsession",
            index=models.Index(fields=["status"], name="exam_status_idx"),
        ),
        migrations.AddIndex(
            model_name="violation",
            index=models.Index(fields=["session", "counted", "occurred_at"], name="viol_sess_cnt_occ_idx"),
        ),
    ]
