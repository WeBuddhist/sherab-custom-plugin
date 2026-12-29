from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('course_from_recording', '0008_course_context'),
    ]

    operations = [
        migrations.AddField(
            model_name='recordingjob',
            name='lesson_rewrite',
            field=models.JSONField(blank=True, default=dict, help_text='The latest request to write lessons again, and its result.'),
        ),
        migrations.AddField(
            model_name='recordingjob',
            name='rewritten_lessons',
            field=models.JSONField(blank=True, default=dict, help_text='The suggested lessons, and each one written again since.'),
        ),
        migrations.AddField(
            model_name='recordingjob',
            name='draft_revision',
            field=models.PositiveIntegerField(default=0, help_text="How many times the author's draft has been saved."),
        ),
    ]
