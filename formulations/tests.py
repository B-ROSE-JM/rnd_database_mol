from django.test import TestCase

from formulations.models import Formulation, FormulationIngredient
from materials.models import Material


class FormulationRatioTests(TestCase):
    def test_mm_weight_ratio_percent_uses_mm_plus_om_only(self):
        formulation = Formulation.objects.create(name='F-1')
        mm_material = Material.objects.create(
            name='Copper',
            material_type='metal',
            custom_attributes={'_source_abbr': 'MM'}
        )
        om_material = Material.objects.create(
            name='Binder',
            material_type='organic',
            custom_attributes={'_source_abbr': 'OM'}
        )
        rm_material = Material.objects.create(
            name='Etc',
            material_type='other',
            custom_attributes={'_source_abbr': 'RM'}
        )
        FormulationIngredient.objects.create(formulation=formulation, material=mm_material, ratio_or_amount=60, unit='wt%')
        FormulationIngredient.objects.create(formulation=formulation, material=om_material, ratio_or_amount=40, unit='wt%')
        FormulationIngredient.objects.create(formulation=formulation, material=rm_material, ratio_or_amount=20, unit='wt%')

        self.assertEqual(formulation.mm_weight_ratio_percent, 60.0)

    def test_mm_weight_ratio_percent_returns_none_without_mm_or_om(self):
        formulation = Formulation.objects.create(name='F-2')
        rm_material = Material.objects.create(
            name='Etc',
            material_type='other',
            custom_attributes={'_source_abbr': 'RM'}
        )
        FormulationIngredient.objects.create(formulation=formulation, material=rm_material, ratio_or_amount=20, unit='wt%')

        self.assertIsNone(formulation.mm_weight_ratio_percent)
