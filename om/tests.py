from django.test import TestCase
from django.urls import reverse


class OMSmilesPreviewTests(TestCase):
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
