from django.core.management.base import BaseCommand, CommandError

from rnd_platform.porosity import analyze_porosity, analysis_to_json


class Command(BaseCommand):
    help = 'Analyze a porous cross-section image and calculate 2D porosity.'

    def add_arguments(self, parser):
        parser.add_argument('--input', required=True, help='Absolute or relative path to the source image.')
        parser.add_argument('--output', help='Optional path to save the overlay image.')
        parser.add_argument('--blur-kernel-size', type=int, default=5, help='Odd gaussian blur kernel size. Use 0 or 1 to disable.')
        parser.add_argument('--min-pore-area', type=int, default=20, help='Minimum pore area in pixels to keep.')
        parser.add_argument('--morph-kernel-size', type=int, default=3, help='Odd morphology kernel size. Use 0 or 1 to disable.')

    def handle(self, *args, **options):
        try:
            result = analyze_porosity(
                image_path=options['input'],
                output_path=options.get('output'),
                blur_kernel_size=options['blur_kernel_size'],
                min_pore_area=options['min_pore_area'],
                morph_kernel_size=options['morph_kernel_size'],
            )
        except Exception as exc:
            raise CommandError(str(exc))

        self.stdout.write(analysis_to_json(result))
