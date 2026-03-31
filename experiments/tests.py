import os
import tempfile

import cv2
import numpy as np
from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import SimpleTestCase, TestCase, override_settings
from django.urls import reverse

from experiments.models import Experiment, ExperimentImage
from experiments.views import _build_flat_export_rows, _build_multi_export_sheets
from formulations.models import Formulation, FormulationIngredient
from materials.models import Material
from rnd_platform.porosity import analyze_porosity


class PorosityAnalysisTests(SimpleTestCase):
    def test_analyze_porosity_returns_expected_fraction_for_simple_mask(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            image_path = os.path.join(temp_dir, 'synthetic.png')
            overlay_path = os.path.join(temp_dir, 'overlay.png')

            image = np.full((100, 100), 255, dtype=np.uint8)
            image[30:50, 30:50] = 0
            cv2.imwrite(image_path, image)

            result = analyze_porosity(
                image_path=image_path,
                output_path=overlay_path,
                blur_kernel_size=0,
                min_pore_area=1,
                morph_kernel_size=0,
            )

            self.assertAlmostEqual(result['porosity_percent'], 4.0, places=2)
            self.assertEqual(result['pore_count'], 1)
            self.assertTrue(os.path.exists(overlay_path))


@override_settings(MEDIA_ROOT=tempfile.gettempdir())
class ExperimentPorosityIntegrationTests(TestCase):
    def setUp(self):
        user = get_user_model().objects.create_superuser(
            username='exp_admin',
            email='exp_admin@example.com',
            password='test-pass-123',
        )
        self.client.force_login(user)

        self.material = Material.objects.create(name='Cu Powder', material_type='mm')
        self.formulation = Formulation.objects.create(name='F-1', manufacture_date='26-03-26')
        FormulationIngredient.objects.create(
            formulation=self.formulation,
            material=self.material,
            ratio_or_amount=100,
            unit='wt%'
        )
        self.experiment = Experiment.objects.create(
            formulation=self.formulation,
            test_type='Porosity Test',
            evaluation_date='26-03-26',
            conditions={'temp': 250},
            results={'shear': 12.3},
        )
        image_bytes = (
            b'\x47\x49\x46\x38\x39\x61\x01\x00\x01\x00\x80\x00\x00'
            b'\x00\x00\x00\xff\xff\xff\x21\xf9\x04\x01\x00\x00\x00\x00'
            b'\x2c\x00\x00\x00\x00\x01\x00\x01\x00\x00\x02\x02\x44\x01'
            b'\x00\x3b'
        )
        self.image1 = ExperimentImage.objects.create(
            experiment=self.experiment,
            image=SimpleUploadedFile('p1.gif', image_bytes, content_type='image/gif'),
            description='Top',
            image_category=ExperimentImage.CATEGORY_POROSITY,
            porosity_percent=25.5,
            pore_count=10,
        )
        self.image2 = ExperimentImage.objects.create(
            experiment=self.experiment,
            image=SimpleUploadedFile('p2.gif', image_bytes, content_type='image/gif'),
            description='Bottom',
            image_category=ExperimentImage.CATEGORY_POROSITY,
            porosity_percent=31.0,
            pore_count=12,
        )
        self.general_image = ExperimentImage.objects.create(
            experiment=self.experiment,
            image=SimpleUploadedFile('g1.gif', image_bytes, content_type='image/gif'),
            description='Reference',
            image_category=ExperimentImage.CATEGORY_GENERAL,
        )

    def test_flat_export_rows_include_porosity_summary(self):
        rows = _build_flat_export_rows([self.experiment])
        header = rows[0]
        row = rows[1]

        self.assertIn('porosity_avg_percent', header)
        self.assertIn('porosity_values_percent', header)
        self.assertEqual(row[header.index('porosity_image_count')], 2)
        self.assertEqual(row[header.index('analyzed_porosity_image_count')], 2)
        self.assertAlmostEqual(row[header.index('porosity_avg_percent')], 28.25, places=2)
        self.assertIn('Top: 25.50%', row[header.index('porosity_values_percent')])

    def test_multi_export_contains_porosity_sheet(self):
        sheets = dict(_build_multi_export_sheets([self.experiment]))
        self.assertIn('Porosity_Images', sheets)
        self.assertEqual(len(sheets['Porosity_Images']), 3)

    def test_compare_page_includes_porosity_metrics(self):
        response = self.client.get(reverse('experiments:compare'), {'exp_ids': [self.experiment.id]})
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Porosity Analysis')
        self.assertContains(response, 'Average Porosity (%)')
        self.assertContains(response, 'Top: 25.50%')
