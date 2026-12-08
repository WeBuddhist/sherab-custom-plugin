from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('course_from_recording', '0007_course_draft'),
    ]

    operations = [
        migrations.AddField(
            model_name='recordingjob',
            name='course_context',
            field=models.JSONField(blank=True, default=dict, help_text='What the course already had: its sections and lessons, in short.'),
        ),
    ]
