import json

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse

from .models import OrganicMaterial


class OMSmilesPreviewTests(TestCase):
    def setUp(self):
        user = get_user_model().objects.create_superuser(
            username='om_admin',
            email='om_admin@example.com',
            password='test-pass-123',
        )
        self.client.force_login(user)

    def test_smiles_preview_returns_svg_for_valid_smiles(self):
        response = self.client.get(reverse('om:smiles_preview'), {'smiles': 'CCO'})
        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertEqual(payload['status'], 'success')
        self.assertIn('<svg', payload['svg'])
        self.assertTrue(payload['canonical_smiles'])

    def test_smiles_preview_rejects_invalid_smiles(self):
        response = self.client.get(reverse('om:smiles_preview'), {'smiles': 'invalid@@'})
        self.assertEqual(response.status_code, 400)
        payload = response.json()
        self.assertEqual(payload['status'], 'error')


class OMBatchImportTypeLockTests(TestCase):
    def setUp(self):
        user = get_user_model().objects.create_superuser(
            username='om_batch_admin',
            email='om_batch_admin@example.com',
            password='test-pass-123',
        )
        self.client.force_login(user)

    def test_existing_custom_column_type_remains_locked_during_batch_import(self):
        OrganicMaterial.objects.create(
            name='Existing OM',
            material_type='Binder',
            custom_attributes={'Viscosity': 12.5},
        )

        response = self.client.post(
            reverse('om:batch_import'),
            data=json.dumps({
                'materials': [{
                    'name': 'Imported OM',
                    'material_type': 'Binder',
                    'custom_attributes': {'viscosity': 'not-a-number'},
                }],
                'column_types': {'viscosity': 'text'},
            }),
            content_type='application/json',
        )

        self.assertEqual(response.status_code, 200)
        created = OrganicMaterial.objects.get(name='Imported OM')
        self.assertEqual(created.custom_attributes, {})
