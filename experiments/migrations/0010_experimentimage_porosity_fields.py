from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('experiments', '0009_auto_20260320_1551'),
    ]

    operations = [
        migrations.AddField(
            model_name='experimentimage',
            name='image_category',
            field=models.CharField(choices=[('porosity', 'Porosity'), ('general', 'General')], default='general', max_length=20),
        ),
        migrations.AddField(
            model_name='experimentimage',
            name='max_pore_area_px',
            field=models.FloatField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name='experimentimage',
            name='mean_equivalent_diameter_px',
            field=models.FloatField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name='experimentimage',
            name='mean_pore_area_px',
            field=models.FloatField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name='experimentimage',
            name='median_pore_area_px',
            field=models.FloatField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name='experimentimage',
            name='pore_count',
            field=models.IntegerField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name='experimentimage',
            name='porosity_analyzed_at',
            field=models.DateTimeField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name='experimentimage',
            name='porosity_min_pore_area',
            field=models.IntegerField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name='experimentimage',
            name='porosity_overlay',
            field=models.ImageField(blank=True, null=True, upload_to='experiments/porosity/'),
        ),
        migrations.AddField(
            model_name='experimentimage',
            name='porosity_percent',
            field=models.FloatField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name='experimentimage',
            name='porosity_roi_height',
            field=models.IntegerField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name='experimentimage',
            name='porosity_roi_width',
            field=models.IntegerField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name='experimentimage',
            name='porosity_roi_x',
            field=models.IntegerField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name='experimentimage',
            name='porosity_roi_y',
            field=models.IntegerField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name='experimentimage',
            name='porosity_threshold_value',
            field=models.FloatField(blank=True, null=True),
        ),
    ]
