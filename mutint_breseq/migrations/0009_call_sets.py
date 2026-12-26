"""Which breseq run a row of evidence is from, and whether a run keeps edits made by hand."""

from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('mutint_breseq', '0008_evidence_and_checks'),
    ]

    operations = [
        migrations.AddField(
            model_name='evidence',
            name='source',
            field=models.CharField(default='breseq', max_length=50),
        ),
        migrations.AddField(
            model_name='breseqrun',
            name='keep_edits',
            field=models.BooleanField(default=False),
        ),
    ]
