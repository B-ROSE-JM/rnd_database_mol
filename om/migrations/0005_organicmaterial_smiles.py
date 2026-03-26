from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('om', '0004_auto_20260320_1453'),
    ]

    operations = [
        migrations.AddField(
            model_name='organicmaterial',
            name='smiles',
            field=models.CharField(blank=True, default='', max_length=1000),
        ),
    ]
