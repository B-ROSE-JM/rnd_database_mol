import json

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse

from .models import MetalMaterial


class MMBatchImportTypeLockTests(TestCase):
    def setUp(self):
        user = get_user_model().objects.create_superuser(
            username='mm_batch_admin',
            email='mm_batch_admin@example.com',
            password='test-pass-123',
        )
        self.client.force_login(user)

    def test_existing_custom_column_type_remains_locked_during_batch_import(self):
        MetalMaterial.objects.create(
            name='Existing MM',
            material_type='Powder',
            custom_attributes={'Particle Size': 3.2},
        )

        response = self.client.post(
            reverse('mm:batch_import'),
            data=json.dumps({
                'materials': [{
                    'name': 'Imported MM',
                    'material_type': 'Powder',
                    'custom_attributes': {'particle_size': 'invalid'},
                }],
                'column_types': {'particle_size': 'text'},
            }),
            content_type='application/json',
        )

        self.assertEqual(response.status_code, 200)
        created = MetalMaterial.objects.get(name='Imported MM')
        self.assertEqual(created.custom_attributes, {})
