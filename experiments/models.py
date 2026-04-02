from django.db import models
from formulations.models import Formulation
import jsonfield

class Experiment(models.Model):
    formulation = models.ForeignKey(Formulation, on_delete=models.CASCADE, related_name='experiments', help_text="The mixture/formulation tested.")
    test_type = models.CharField(max_length=100, help_text="e.g. Tensile Strength Test, Density Measurement")
    evaluation_date = models.CharField(max_length=8, blank=True, default='', help_text="YY-MM-DD format")
    
    conditions = jsonfield.JSONField(default=dict, blank=True, dump_kwargs={'ensure_ascii': False}, help_text="Dynamic conditions like RPM, Temp, etc.")
    results = jsonfield.JSONField(default=dict, blank=True, dump_kwargs={'ensure_ascii': False}, help_text="Dynamic results like Yield, Viscosity, etc.")
    result_measurements = jsonfield.JSONField(
        default=dict,
        blank=True,
        dump_kwargs={'ensure_ascii': False},
        help_text="Per-metric raw/std values, units, and conversion context."
    )
    memo = models.TextField(blank=True, default='', help_text="SOP, observations, or general notes")
    
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self):
        return f"{self.formulation.name} - {self.test_type}"

    @property
    def representative_images(self):
        images = list(self.images.all())
        reps = [img for img in images if img.is_representative]
        if not reps:
            reps = images[:2]
        return reps[:2]


class ExperimentImage(models.Model):
    CATEGORY_POROSITY = 'porosity'
    CATEGORY_GENERAL = 'general'
    CATEGORY_CHOICES = [
        (CATEGORY_POROSITY, 'Porosity'),
        (CATEGORY_GENERAL, 'General'),
    ]

    experiment = models.ForeignKey(Experiment, on_delete=models.CASCADE, related_name='images')
    image = models.ImageField(upload_to='experiments/images/')
    description = models.CharField(max_length=255, blank=True, help_text="Optional caption or description for the image")
    image_category = models.CharField(max_length=20, choices=CATEGORY_CHOICES, default=CATEGORY_GENERAL)
    is_representative = models.BooleanField(default=False, help_text="Mark as a representative image for comparisons")
    porosity_percent = models.FloatField(null=True, blank=True)
    pore_count = models.IntegerField(null=True, blank=True)
    mean_pore_area_px = models.FloatField(null=True, blank=True)
    median_pore_area_px = models.FloatField(null=True, blank=True)
    max_pore_area_px = models.FloatField(null=True, blank=True)
    mean_equivalent_diameter_px = models.FloatField(null=True, blank=True)
    porosity_threshold_mode = models.CharField(max_length=10, default='auto')
    porosity_threshold_value = models.FloatField(null=True, blank=True)
    porosity_min_pore_area = models.IntegerField(null=True, blank=True)
    porosity_roi_x = models.IntegerField(null=True, blank=True)
    porosity_roi_y = models.IntegerField(null=True, blank=True)
    porosity_roi_width = models.IntegerField(null=True, blank=True)
    porosity_roi_height = models.IntegerField(null=True, blank=True)
    porosity_overlay = models.ImageField(upload_to='experiments/porosity/', null=True, blank=True)
    porosity_analyzed_at = models.DateTimeField(null=True, blank=True)
    uploaded_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return f"Image for {self.experiment.id}"


class ExperimentRawData(models.Model):
    experiment = models.ForeignKey(Experiment, on_delete=models.CASCADE, related_name='raw_files')
    file = models.FileField(upload_to='experiments/raw_data/')
    description = models.CharField(max_length=255, blank=True, help_text="Optional description for the uploaded file(s)")
    uploaded_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return f"Raw Data for {self.experiment.id}"
