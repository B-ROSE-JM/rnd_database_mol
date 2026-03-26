from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('experiments', '0010_experimentimage_porosity_fields'),
    ]

    operations = [
        migrations.AddField(
            model_name='experimentimage',
            name='porosity_threshold_mode',
            field=models.CharField(default='auto', max_length=10),
        ),
    ]
