from django.db import models
from materials.models import Material
import jsonfield

class Formulation(models.Model):
    name = models.CharField(max_length=255)
    manufacture_date = models.CharField(max_length=8, blank=True, default='', help_text="YY-MM-DD format")
    description = models.TextField(blank=True, default='')
    conditions = jsonfield.JSONField(default=dict, blank=True, dump_kwargs={'ensure_ascii': False}, help_text="Mixing conditions like RPM, Temp, etc.")
    memo = models.TextField(blank=True, default='', help_text="Mixing instructions, SOP, or general notes")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self):
        return self.name
        
    @property
    def estimated_cost_per_kg(self):
        total_weight = sum(ing.ratio_or_amount for ing in self.ingredients.all())
        if total_weight == 0:
            return 0
        total_cost = sum(ing.ratio_or_amount * (ing.material.cost_per_kg or 0) for ing in self.ingredients.all())
        return round(total_cost / total_weight, 2)

    @property
    def mm_weight_ratio_percent(self):
        mm_weight = 0
        om_weight = 0
        for ingredient in self.ingredients.all():
            custom_attributes = ingredient.material.custom_attributes if isinstance(ingredient.material.custom_attributes, dict) else {}
            source_abbr = custom_attributes.get('_source_abbr', 'RM')
            if source_abbr == 'MM':
                mm_weight += ingredient.ratio_or_amount
            elif source_abbr == 'OM':
                om_weight += ingredient.ratio_or_amount

        denominator = mm_weight + om_weight
        if denominator <= 0:
            return None
        return round((mm_weight / denominator) * 100, 2)

class FormulationIngredient(models.Model):
    formulation = models.ForeignKey(Formulation, related_name='ingredients', on_delete=models.CASCADE)
    material = models.ForeignKey(Material, on_delete=models.CASCADE)
    ratio_or_amount = models.FloatField()
    unit = models.CharField(max_length=50)

    def __str__(self):
        return f"{self.material.name} - {self.ratio_or_amount} {self.unit}"
