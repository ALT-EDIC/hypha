from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("review", "0029_review_total_score"),
    ]

    operations = [
        migrations.AlterField(
            model_name="review",
            name="recommendation",
            field=models.IntegerField(
                blank=True,
                choices=[(0, "No"), (1, "Maybe"), (2, "Yes")],
                default=None,
                null=True,
                verbose_name="recommendation",
            ),
        ),
    ]
