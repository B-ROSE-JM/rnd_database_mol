from django.shortcuts import render, redirect, get_object_or_404
from django.contrib import messages
from django.db.models import Q, Max
from django.utils import timezone
from django.utils.html import escape as html_escape
from django.http import HttpResponse, JsonResponse
from django.core.paginator import Paginator
from django.core.files.base import ContentFile
from django.utils.http import url_has_allowed_host_and_scheme
from .models import Experiment, ExperimentImage, ExperimentRawData
from formulations.models import Formulation
from rnd_platform.porosity import analyze_porosity
from rnd_platform.authz import require_permission
import csv
import json
import os
import re
from io import BytesIO
from zipfile import ZipFile, ZIP_DEFLATED
from xml.sax.saxutils import escape

def _get_safe_next_url(request):
    next_url = (request.POST.get('next') or request.GET.get('next') or '').strip()
    if next_url and url_has_allowed_host_and_scheme(
        next_url,
        allowed_hosts={request.get_host()},
        require_https=request.is_secure(),
    ):
        return next_url
    return None


def _normalize_short_date(raw_value):
    value = (raw_value or '').strip()
    if not value:
        return timezone.now().strftime('%y-%m-%d')

    digits = ''.join(ch for ch in value if ch.isdigit())
    if len(digits) != 6:
        raise ValueError('Evaluation date must be entered as YYMMDD or YY-MM-DD.')
    return f'{digits[:2]}-{digits[2:4]}-{digits[4:6]}'


def _normalize_metric_key(value):
    return (value or '').strip().lower()


RESULT_MODE_SINGLE = 'single_number'
RESULT_MODE_MULTIPLE = 'multiple_number'
RESULT_MODE_TEXT = 'text'


def _normalize_result_mode(value):
    normalized = str(value or '').strip().lower()
    aliases = {
        'single': RESULT_MODE_SINGLE,
        'number': RESULT_MODE_SINGLE,
        'single_number': RESULT_MODE_SINGLE,
        'multiple': RESULT_MODE_MULTIPLE,
        'multi': RESULT_MODE_MULTIPLE,
        'multiple_number': RESULT_MODE_MULTIPLE,
        'text': RESULT_MODE_TEXT,
    }
    return aliases.get(normalized, '')


def _is_std_derived_metric_key(metric_key):
    return _normalize_metric_key(metric_key).endswith('_std')


def _parse_scalar_metric_value(raw_value):
    value = str(raw_value).strip()
    if not value:
        return None
    try:
        return float(value)
    except ValueError:
        return value


def _parse_repeat_numeric_values(raw_value):
    text = str(raw_value).strip()
    if not text:
        return None, []
    if ',' not in text and not re.search(r'\s+', text):
        return None, []

    tokens = [token for token in re.split(r'[\s,]+', text) if token]
    if len(tokens) < 2:
        return None, []

    parsed = []
    invalid_tokens = []
    for token in tokens:
        try:
            parsed.append(float(token))
        except ValueError:
            invalid_tokens.append(token)

    if len(parsed) >= 1:
        return parsed, invalid_tokens
    return None, invalid_tokens


def _sample_std(values):
    if len(values) < 2:
        return 0.0
    mean_value = sum(values) / len(values)
    variance = sum((value - mean_value) ** 2 for value in values) / (len(values) - 1)
    return variance ** 0.5


def _format_metric_number(value):
    return ('{:g}'.format(value)).strip()


def _round_to_1(value):
    return round(float(value), 1)


def _format_area_mm2_value(value):
    if value in (None, ''):
        return ''
    try:
        return _format_metric_number(float(value))
    except (TypeError, ValueError):
        return str(value).strip()


_STRESS_METRIC_KEYWORDS = ['strength', 'stress', 'pressure', '강도', '응력', '압력']


def _normalize_metric_unit(raw_unit):
    normalized = str(raw_unit or '').strip().lower().replace(' ', '')
    aliases = {
        'n/mm^2': 'n/mm2',
        'kgf/cm^2': 'kgf/cm2',
        'kgf/mm^2': 'kgf/mm2',
    }
    return aliases.get(normalized, normalized)


def _is_stress_metric(metric_key):
    normalized_key = _normalize_metric_key(metric_key)
    return any(keyword in normalized_key for keyword in _STRESS_METRIC_KEYWORDS)


def _parse_area_mm2(raw_value, metric_key):
    text = str(raw_value or '').strip()
    if not text:
        return None
    try:
        area_mm2 = float(text)
    except ValueError:
        raise ValueError("Invalid area(mm²) for metric '{}'.".format(metric_key))
    if area_mm2 <= 0:
        raise ValueError("area(mm²) must be greater than 0 for metric '{}'.".format(metric_key))
    return area_mm2


def _convert_numeric_metric_value(metric_key, raw_value, raw_unit, area_mm2):
    unit = _normalize_metric_unit(raw_unit)
    if not unit:
        return raw_value, '', False

    if unit in ('mpa', 'n/mm2'):
        return raw_value, 'mpa', unit != 'mpa'
    if unit == 'kgf/cm2':
        return raw_value * 0.0980665, 'mpa', True
    if unit == 'kgf/mm2':
        return raw_value * 9.80665, 'mpa', True
    if unit == 'pa':
        return raw_value / 1000000.0, 'mpa', True
    if unit == 'kpa':
        return raw_value / 1000.0, 'mpa', True

    if unit in ('kgf', 'n'):
        if area_mm2 is not None:
            force_n = raw_value * 9.80665 if unit == 'kgf' else raw_value
            return force_n / area_mm2, 'mpa', True
        if _is_stress_metric(metric_key):
            raise ValueError(
                "Metric '{}' requires area(mm²) when unit is '{}' for MPa conversion.".format(metric_key, unit)
            )

    return raw_value, unit, False


def _build_result_rows(keys, values, units=None, area_values=None, modes=None):
    keys = list(keys or [])
    values = list(values or [])
    units = list(units or [])
    area_values = list(area_values or [])
    modes = list(modes or [])
    row_count = max(len(keys), len(values), len(units), len(area_values), len(modes))
    rows = []
    for index in range(row_count):
        rows.append({
            'key': keys[index] if index < len(keys) else '',
            'value': values[index] if index < len(values) else '',
            'unit': units[index] if index < len(units) else '',
            'area_mm2': area_values[index] if index < len(area_values) else '',
            'mode': modes[index] if index < len(modes) else '',
        })
    return rows


def _build_results_payload(result_rows, base_memo):
    results_dict = {}
    result_measurements = {}
    result_memo_lines = []
    processed_result_keys = set()
    parse_warnings = []

    for row in result_rows:
        key = _normalize_metric_key(row.get('key', ''))
        raw_text = str(row.get('value', '')).strip()
        raw_unit = _normalize_metric_unit(row.get('unit', ''))
        if not key or not raw_text:
            continue

        input_mode = _normalize_result_mode(row.get('mode', ''))
        if not input_mode:
            inferred_repeat_values, _ = _parse_repeat_numeric_values(raw_text)
            scalar_candidate = _parse_scalar_metric_value(raw_text)
            if inferred_repeat_values and len(inferred_repeat_values) >= 2:
                input_mode = RESULT_MODE_MULTIPLE
            elif isinstance(scalar_candidate, (int, float)):
                input_mode = RESULT_MODE_SINGLE
            else:
                input_mode = RESULT_MODE_TEXT

        processed_result_keys.add(key)
        if input_mode == RESULT_MODE_MULTIPLE:
            repeat_values, invalid_tokens = _parse_repeat_numeric_values(raw_text)
            if not repeat_values or len(repeat_values) < 2:
                raise ValueError(
                    "Metric '{}' in multiple number mode requires at least two numeric values.".format(key)
                )

            if invalid_tokens:
                token_preview = ', '.join(invalid_tokens[:5])
                if len(invalid_tokens) > 5:
                    token_preview = '{} ...'.format(token_preview)
                parse_warnings.append(
                    "Metric '{}' ignored non-numeric token(s): {}.".format(key, token_preview)
                )

            area_mm2 = _parse_area_mm2(row.get('area_mm2', ''), key)
            converted_values = []
            std_unit = ''
            converted = False
            for raw_number in repeat_values:
                converted_number, converted_unit, did_convert = _convert_numeric_metric_value(
                    key,
                    raw_number,
                    raw_unit,
                    area_mm2,
                )
                converted_values.append(converted_number)
                if converted_unit:
                    std_unit = converted_unit
                converted = converted or did_convert

            mean_value = _round_to_1(sum(converted_values) / len(converted_values))
            std_value = _round_to_1(_sample_std(converted_values))
            converted_values_rounded = [_round_to_1(value) for value in converted_values]
            results_dict[key] = mean_value
            results_dict['{}_std'.format(key)] = std_value

            result_measurements[key] = {
                'raw_values': repeat_values,
                'raw_unit': raw_unit,
                'std_values': converted_values_rounded,
                'std_unit': std_unit or raw_unit,
                'std_value': mean_value,
                'std_dev': std_value,
                'repeat_count': len(repeat_values),
                'area_mm2': area_mm2,
                'converted': converted,
                'input_mode': RESULT_MODE_MULTIPLE,
            }

            raw_value_text = ','.join(_format_metric_number(value) for value in repeat_values)
            result_memo_lines.append('RAW[{}]={}'.format(key, raw_value_text))
            result_memo_lines.append('{}_n={}'.format(key, len(repeat_values)))
            continue

        if input_mode == RESULT_MODE_SINGLE:
            try:
                scalar_value = float(raw_text)
            except ValueError:
                raise ValueError(
                    "Metric '{}' in single number mode requires a numeric value.".format(key)
                )

            area_mm2 = _parse_area_mm2(row.get('area_mm2', ''), key)
            std_value, std_unit, converted = _convert_numeric_metric_value(
                key,
                scalar_value,
                raw_unit,
                area_mm2,
            )
            if converted:
                std_value = _round_to_1(std_value)
            results_dict[key] = std_value
            result_measurements[key] = {
                'raw_value': scalar_value,
                'raw_unit': raw_unit,
                'std_value': std_value,
                'std_unit': std_unit or raw_unit,
                'area_mm2': area_mm2,
                'converted': converted,
                'input_mode': RESULT_MODE_SINGLE,
            }
            continue

        results_dict[key] = raw_text
        result_measurements[key] = {
            'raw_text': raw_text,
            'raw_unit': raw_unit,
            'std_value': raw_text,
            'std_unit': raw_unit,
            'area_mm2': None,
            'converted': False,
            'input_mode': RESULT_MODE_TEXT,
        }

    memo = _append_memo_lines(
        _strip_repeat_memo_lines(base_memo, processed_result_keys),
        result_memo_lines,
    )
    return results_dict, result_measurements, memo, parse_warnings


def _push_result_parse_warnings(request, warnings, prefix=''):
    cleaned_warnings = []
    seen = set()
    for warning in warnings or []:
        text = str(warning or '').strip()
        if not text or text in seen:
            continue
        seen.add(text)
        cleaned_warnings.append(text)

    if not cleaned_warnings:
        return

    preview = cleaned_warnings[:3]
    message = ' '.join(preview)
    remaining_count = len(cleaned_warnings) - len(preview)
    if remaining_count > 0:
        message = '{} (+{} more)'.format(message, remaining_count)
    if prefix:
        message = '{} {}'.format(prefix.strip(), message)
    messages.warning(request, message)


def _build_result_defaults_payload(limit=200):
    defaults = {
        'global': {'unit': '', 'area_mm2': ''},
        'per_metric': {},
    }

    experiments = Experiment.objects.order_by('-created_at')[:limit]
    for experiment in experiments:
        measurement_map = experiment.result_measurements if isinstance(experiment.result_measurements, dict) else {}
        if not measurement_map:
            continue

        for metric_key, measurement in measurement_map.items():
            if not isinstance(measurement, dict):
                continue

            normalized_key = _normalize_metric_key(metric_key)
            raw_unit = _normalize_metric_unit(measurement.get('raw_unit', ''))
            area_mm2 = _format_area_mm2_value(measurement.get('area_mm2'))

            if normalized_key and normalized_key not in defaults['per_metric'] and (raw_unit or area_mm2):
                defaults['per_metric'][normalized_key] = {
                    'unit': raw_unit,
                    'area_mm2': area_mm2,
                }

            if not defaults['global']['unit'] and raw_unit:
                defaults['global']['unit'] = raw_unit
            if defaults['global']['area_mm2'] == '' and area_mm2 != '':
                defaults['global']['area_mm2'] = area_mm2

    return defaults


def _append_memo_lines(base_memo, lines):
    memo = (base_memo or '').strip()
    valid_lines = [line for line in lines if line]
    if not valid_lines:
        return memo
    if not memo:
        return '\n'.join(valid_lines)
    return '{}\n{}'.format(memo, '\n'.join(valid_lines))


def _strip_repeat_memo_lines(base_memo, metric_keys):
    memo = (base_memo or '').strip()
    if not memo:
        return ''
    normalized_keys = {str(key).strip().lower() for key in metric_keys if str(key).strip()}
    if not normalized_keys:
        return memo

    kept_lines = []
    for raw_line in memo.splitlines():
        line = raw_line.strip()
        lower_line = line.lower()
        should_remove = False
        for key in normalized_keys:
            if lower_line.startswith('raw[{}]='.format(key)) or lower_line.startswith('{}_n='.format(key)):
                should_remove = True
                break
        if not should_remove and line:
            kept_lines.append(line)
    return '\n'.join(kept_lines)


def _collect_experiment_fields(result_defaults=None):
    all_cond_keys = set()
    all_res_keys = set()
    for exp in Experiment.objects.all():
        if isinstance(exp.conditions, dict):
            all_cond_keys.update(exp.conditions.keys())
        if isinstance(exp.results, dict):
            all_res_keys.update(
                key for key in exp.results.keys()
                if not _is_std_derived_metric_key(key)
            )

    cond_fields = [{'key': key, 'val': '', 'type': 'text'} for key in sorted(list(all_cond_keys))]
    per_metric_defaults = (result_defaults or {}).get('per_metric', {})
    global_defaults = (result_defaults or {}).get('global', {})
    res_fields = [
        {
            'key': key,
            'val': '',
            'type': 'text',
            'mode': RESULT_MODE_SINGLE,
            'unit': '',
            'area_mm2': '',
            'force_convert': False,
            'force_unit': 'kgf',
        }
        for key in sorted(list(all_res_keys))
    ]
    for field in res_fields:
        metric_defaults = per_metric_defaults.get(_normalize_metric_key(field.get('key')), {})
        default_unit = metric_defaults.get('unit') or global_defaults.get('unit', '')
        default_area = metric_defaults.get('area_mm2')
        if default_area in (None, ''):
            default_area = global_defaults.get('area_mm2', '')
        field['unit'] = default_unit
        field['area_mm2'] = default_area
        normalized_unit = _normalize_metric_unit(default_unit)
        field['force_convert'] = normalized_unit in ('kgf', 'n')
        field['force_unit'] = normalized_unit if normalized_unit in ('kgf', 'n') else 'kgf'
    return cond_fields, res_fields


def _collect_edit_experiment_fields(experiment, result_defaults=None):
    all_cond_keys = set()
    all_res_keys = set()
    for exp in Experiment.objects.all():
        if isinstance(exp.conditions, dict):
            all_cond_keys.update(exp.conditions.keys())
        if isinstance(exp.results, dict):
            all_res_keys.update(
                key for key in exp.results.keys()
                if not _is_std_derived_metric_key(key)
            )

    cond_fields = []
    for key in sorted(list(all_cond_keys)):
        value = experiment.conditions.get(key, '') if isinstance(experiment.conditions, dict) else ''
        input_type = 'number' if isinstance(value, (int, float)) and value != '' else 'text'
        cond_fields.append({'key': key, 'val': value, 'type': input_type})

    measurement_map = experiment.result_measurements if isinstance(experiment.result_measurements, dict) else {}
    per_metric_defaults = (result_defaults or {}).get('per_metric', {})
    global_defaults = (result_defaults or {}).get('global', {})
    res_fields = []
    for key in sorted(list(all_res_keys)):
        measurement = measurement_map.get(key, {}) if isinstance(measurement_map, dict) else {}
        metric_defaults = per_metric_defaults.get(_normalize_metric_key(key), {})
        default_area = metric_defaults.get('area_mm2')
        if default_area in (None, ''):
            default_area = global_defaults.get('area_mm2', '')
        raw_unit = _normalize_metric_unit(measurement.get('raw_unit', ''))
        if isinstance(measurement.get('raw_values'), list) and measurement.get('raw_values'):
            value = ','.join(_format_metric_number(number) for number in measurement.get('raw_values'))
            input_type = 'text'
        elif measurement.get('raw_value') is not None:
            value = measurement.get('raw_value')
            input_type = 'number'
        elif measurement.get('raw_text'):
            value = measurement.get('raw_text')
            input_type = 'text'
        else:
            value = experiment.results.get(key, '') if isinstance(experiment.results, dict) else ''
            input_type = 'number' if isinstance(value, (int, float)) and value != '' else 'text'
        input_mode = _normalize_result_mode(measurement.get('input_mode', ''))
        if not input_mode:
            if isinstance(measurement.get('raw_values'), list) and measurement.get('raw_values'):
                input_mode = RESULT_MODE_MULTIPLE
            elif measurement.get('raw_value') is not None or isinstance(value, (int, float)):
                input_mode = RESULT_MODE_SINGLE
            else:
                input_mode = RESULT_MODE_TEXT
        res_fields.append({
            'key': key,
            'val': value,
            'type': input_type,
            'mode': input_mode,
            'unit': raw_unit,
            'area_mm2': _format_area_mm2_value(measurement.get('area_mm2'))
            if measurement.get('area_mm2') not in (None, '')
            else default_area,
            'force_convert': raw_unit in ('kgf', 'n'),
            'force_unit': raw_unit if raw_unit in ('kgf', 'n') else 'kgf',
        })
    return cond_fields, res_fields


def _build_existing_raw_html(experiment):
    existing_raw_html = ''
    for rf in experiment.raw_files.all():
        existing_raw_html += (
            '<div style="display: flex; gap: 12px; align-items: center; padding: 8px; '
            'border: 1px solid var(--border-color); border-radius: 6px; background-color: white;">'
            '<i class="fas fa-file-csv" style="color: #10B981; font-size: 1.5rem;"></i>'
            '<span style="flex: 1; font-size: 0.875rem; color: var(--text-main);">{}</span>'
            '<label style="color: #EF4444; font-size: 0.875rem; display: flex; align-items: center; gap: 4px; cursor: pointer;">'
            '<input type="checkbox" name="delete_raw_ids[]" value="{}"> Delete'
            '</label></div>'
        ).format(rf.file.name, rf.id)
    return existing_raw_html


def _build_existing_images_html(experiment):
    existing_images_html = ''
    for index, image in enumerate(experiment.images.all()):
        checked = 'checked' if image.is_representative else ''
        existing_images_html += (
            '<div style="display: flex; gap: 12px; align-items: center; padding: 8px; '
            'border: 1px solid var(--border-color); border-radius: 6px; background-color: white;">'
            '<img src="{}" style="height: 40px; border-radius: 4px;">'
            '<div style="flex: 1; display: flex; flex-direction: column; gap: 6px;">'
            '<span style="font-size: 0.875rem; color: var(--text-main);">Image #{}</span>'
            '<input type="hidden" name="existing_image_ids[]" value="{}">'
            '<input type="text" name="existing_image_descs[]" value="{}" placeholder="Image description" '
            'style="width: 100%; padding: 8px; border: 1px solid var(--border-color); border-radius: 4px;">'
            '</div>'
            '<label style="color: #047857; font-size: 0.875rem; display: flex; align-items: center; gap: 4px; cursor: pointer; margin-right: 12px;">'
            '<input type="checkbox" name="representative_image_ids[]" value="{}" {}> Representative'
            '</label>'
            '<label style="color: #EF4444; font-size: 0.875rem; display: flex; align-items: center; gap: 4px; cursor: pointer;">'
            '<input type="checkbox" name="delete_image_ids[]" value="{}"> Delete'
            '</label></div>'
        ).format(
            image.image.url,
            index + 1,
            image.id,
            html_escape(image.description or ''),
            image.id,
            checked,
            image.id,
        )
    return existing_images_html


def _serialize_experiment_image(image):
    overlay_url = image.porosity_overlay.url if image.porosity_overlay else ''
    return {
        'id': image.id,
        'url': image.image.url,
        'description': image.description or '',
        'image_category': image.image_category,
        'is_representative': image.is_representative,
        'porosity_percent': image.porosity_percent,
        'pore_count': image.pore_count,
        'mean_pore_area_px': image.mean_pore_area_px,
        'median_pore_area_px': image.median_pore_area_px,
        'max_pore_area_px': image.max_pore_area_px,
        'mean_equivalent_diameter_px': image.mean_equivalent_diameter_px,
        'porosity_threshold_mode': image.porosity_threshold_mode,
        'porosity_threshold_value': image.porosity_threshold_value,
        'porosity_min_pore_area': image.porosity_min_pore_area,
        'porosity_roi_x': image.porosity_roi_x,
        'porosity_roi_y': image.porosity_roi_y,
        'porosity_roi_width': image.porosity_roi_width,
        'porosity_roi_height': image.porosity_roi_height,
        'porosity_overlay_url': overlay_url,
        'porosity_analyzed_at': image.porosity_analyzed_at.strftime('%Y-%m-%d %H:%M:%S') if image.porosity_analyzed_at else '',
    }


def _get_experiment_image_groups(experiment):
    images = list(experiment.images.all().order_by('uploaded_at', 'id'))
    porosity_images = [image for image in images if image.image_category == ExperimentImage.CATEGORY_POROSITY]
    general_images = [image for image in images if image.image_category != ExperimentImage.CATEGORY_POROSITY]
    return porosity_images, general_images


def _save_experiment_uploaded_images(experiment, request):
    upload_specs = [
        ('porosity_image_files', 'porosity_image_descs[]', ExperimentImage.CATEGORY_POROSITY),
        ('general_image_files', 'general_image_descs[]', ExperimentImage.CATEGORY_GENERAL),
    ]
    for file_key, desc_key, category in upload_specs:
        files = request.FILES.getlist(file_key)
        descriptions = request.POST.getlist(desc_key)
        for index, image_file in enumerate(files):
            description = descriptions[index].strip() if index < len(descriptions) else ''
            ExperimentImage.objects.create(
                experiment=experiment,
                image=image_file,
                description=description,
                image_category=category,
            )


def _get_roi_payload(source):
    roi = {}
    for key in ['x', 'y', 'width', 'height']:
        raw_value = source.get(key)
        if raw_value in (None, ''):
            continue
        try:
            roi[key] = max(int(raw_value), 0)
        except (TypeError, ValueError):
            continue
    if roi.get('width', 0) > 0 and roi.get('height', 0) > 0:
        return roi
    return None


def _serialize_experiment_payload(experiment):
    if not experiment:
        return ''

    measurement_map = experiment.result_measurements if isinstance(experiment.result_measurements, dict) else {}
    payload = {
        'formulation_id': experiment.formulation_id,
        'test_type': experiment.test_type,
        'evaluation_date': experiment.evaluation_date,
        'memo': experiment.memo,
        'conditions': [
            {
                'key': key,
                'value': value,
                'type': 'number' if isinstance(value, (int, float)) else 'text',
            }
            for key, value in (experiment.conditions.items() if isinstance(experiment.conditions, dict) else [])
        ],
        'results': [
            {
                'key': key,
                'value': (
                    ', '.join(_format_metric_number(number) for number in measurement_map.get(key, {}).get('raw_values', []))
                    if isinstance(measurement_map.get(key, {}).get('raw_values'), list) and measurement_map.get(key, {}).get('raw_values')
                    else (
                        measurement_map.get(key, {}).get('raw_value')
                        if measurement_map.get(key, {}).get('raw_value') is not None
                        else (
                            measurement_map.get(key, {}).get('raw_text')
                            if measurement_map.get(key, {}).get('raw_text')
                            else value
                        )
                    )
                ),
                'type': (
                    'number'
                    if isinstance(measurement_map.get(key, {}).get('raw_value'), (int, float))
                    or (
                        not (
                            isinstance(measurement_map.get(key, {}).get('raw_values'), list)
                            and measurement_map.get(key, {}).get('raw_values')
                        )
                        and isinstance(value, (int, float))
                    )
                    else 'text'
                ),
                'mode': (
                    _normalize_result_mode(measurement_map.get(key, {}).get('input_mode'))
                    or (
                        RESULT_MODE_MULTIPLE
                        if isinstance(measurement_map.get(key, {}).get('raw_values'), list)
                        and measurement_map.get(key, {}).get('raw_values')
                        else (
                            RESULT_MODE_SINGLE
                            if isinstance(measurement_map.get(key, {}).get('raw_value'), (int, float))
                            or isinstance(value, (int, float))
                            else RESULT_MODE_TEXT
                        )
                    )
                ),
                'unit': measurement_map.get(key, {}).get('raw_unit', ''),
                'area_mm2': measurement_map.get(key, {}).get('area_mm2', ''),
            }
            for key, value in (experiment.results.items() if isinstance(experiment.results, dict) else [])
            if not _is_std_derived_metric_key(key)
        ],
    }
    return json.dumps(payload)


def _get_formulation_queryset():
    return Formulation.objects.prefetch_related('ingredients__material').annotate(
        last_experiment_at=Max('experiments__created_at')
    ).order_by('-updated_at', '-created_at')


def _serialize_formulation_picker_data(formulations):
    items = []
    for formulation in formulations:
        ingredients = list(formulation.ingredients.all())
        ingredient_names = [ingredient.material.name for ingredient in ingredients if ingredient.material_id]
        summary_parts = []
        for ingredient in ingredients[:3]:
            if not ingredient.material_id:
                continue
            summary_parts.append(
                '{} {}{}'.format(
                    ingredient.material.name,
                    ingredient.ratio_or_amount,
                    (' ' + ingredient.unit) if ingredient.unit else '',
                ).strip()
            )
        ingredient_summary = ', '.join(summary_parts)
        if len(ingredients) > 3:
            ingredient_summary += ' +{} more'.format(len(ingredients) - 3)

        search_tokens = [
            formulation.name,
            formulation.manufacture_date or '',
            formulation.description or '',
            formulation.memo or '',
            ' '.join(ingredient_names),
        ]
        if isinstance(formulation.conditions, dict):
            search_tokens.append(' '.join(formulation.conditions.keys()))
            search_tokens.append(' '.join(str(value) for value in formulation.conditions.values()))

        items.append({
            'id': formulation.id,
            'name': formulation.name,
            'manufacture_date': formulation.manufacture_date or '',
            'description': formulation.description or '',
            'memo': formulation.memo or '',
            'ingredient_summary': ingredient_summary,
            'ingredient_names': ingredient_names,
            'ingredient_count': len(ingredients),
            'last_experiment_at': formulation.last_experiment_at.strftime('%Y-%m-%d %H:%M') if formulation.last_experiment_at else '',
            'search_text': ' '.join(token for token in search_tokens if token).lower(),
        })
    return json.dumps(items)


def _sheet_safe_name(name):
    invalid_chars = ['\\', '/', '?', '*', '[', ']', ':']
    safe_name = str(name or 'Sheet')
    for char in invalid_chars:
        safe_name = safe_name.replace(char, ' ')
    return safe_name[:31] or 'Sheet'


def _xlsx_column_name(index):
    result = ''
    current = index + 1
    while current:
        current, remainder = divmod(current - 1, 26)
        result = chr(65 + remainder) + result
    return result


def _build_xlsx_bytes(sheets):
    def cell_xml(row_index, column_index, value):
        cell_ref = '{}{}'.format(_xlsx_column_name(column_index), row_index)
        if value is None or value == '':
            return '<c r="{}"/>'.format(cell_ref)
        if isinstance(value, bool):
            return '<c r="{}" t="inlineStr"><is><t>{}</t></is></c>'.format(
                cell_ref,
                escape('TRUE' if value else 'FALSE')
            )
        if isinstance(value, (int, float)):
            return '<c r="{}"><v>{}</v></c>'.format(cell_ref, value)
        return '<c r="{}" t="inlineStr"><is><t xml:space="preserve">{}</t></is></c>'.format(
            cell_ref,
            escape(str(value))
        )

    workbook_xml = [
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>',
        '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
        'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"><sheets>'
    ]
    workbook_rels_xml = [
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>',
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
    ]
    content_types_xml = [
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>',
        '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">',
        '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>',
        '<Default Extension="xml" ContentType="application/xml"/>',
        '<Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>',
        '<Override PartName="/xl/styles.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.styles+xml"/>'
    ]

    worksheet_xml_map = {}
    for sheet_index, (sheet_name, rows) in enumerate(sheets, start=1):
        safe_name = _sheet_safe_name(sheet_name)
        workbook_xml.append(
            '<sheet name="{}" sheetId="{}" r:id="rId{}"/>'.format(
                escape(safe_name), sheet_index, sheet_index
            )
        )
        workbook_rels_xml.append(
            '<Relationship Id="rId{}" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" '
            'Target="worksheets/sheet{}.xml"/>'.format(sheet_index, sheet_index)
        )
        content_types_xml.append(
            '<Override PartName="/xl/worksheets/sheet{}.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'.format(sheet_index)
        )

        sheet_xml = [
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>',
            '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"><sheetData>'
        ]
        for row_index, row in enumerate(rows, start=1):
            sheet_xml.append('<row r="{}">'.format(row_index))
            for column_index, value in enumerate(row):
                sheet_xml.append(cell_xml(row_index, column_index, value))
            sheet_xml.append('</row>')
        sheet_xml.append('</sheetData></worksheet>')
        worksheet_xml_map['xl/worksheets/sheet{}.xml'.format(sheet_index)] = ''.join(sheet_xml)

    workbook_xml.append('</sheets></workbook>')
    workbook_rels_xml.append(
        '<Relationship Id="rId{}" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles" Target="styles.xml"/>'.format(len(sheets) + 1)
    )
    workbook_rels_xml.append('</Relationships>')
    content_types_xml.append('</Types>')

    root_rels_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="xl/workbook.xml"/>'
        '</Relationships>'
    )
    styles_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<styleSheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
        '<fonts count="1"><font><sz val="11"/><name val="Calibri"/></font></fonts>'
        '<fills count="1"><fill><patternFill patternType="none"/></fill></fills>'
        '<borders count="1"><border/></borders>'
        '<cellStyleXfs count="1"><xf numFmtId="0" fontId="0" fillId="0" borderId="0"/></cellStyleXfs>'
        '<cellXfs count="1"><xf numFmtId="0" fontId="0" fillId="0" borderId="0" xfId="0"/></cellXfs>'
        '<cellStyles count="1"><cellStyle name="Normal" xfId="0" builtinId="0"/></cellStyles>'
        '</styleSheet>'
    )

    output = BytesIO()
    with ZipFile(output, 'w', ZIP_DEFLATED) as workbook_zip:
        workbook_zip.writestr('[Content_Types].xml', ''.join(content_types_xml))
        workbook_zip.writestr('_rels/.rels', root_rels_xml)
        workbook_zip.writestr('xl/workbook.xml', ''.join(workbook_xml))
        workbook_zip.writestr('xl/_rels/workbook.xml.rels', ''.join(workbook_rels_xml))
        workbook_zip.writestr('xl/styles.xml', styles_xml)
        for path, content in worksheet_xml_map.items():
            workbook_zip.writestr(path, content)

    return output.getvalue()


def _formulation_condition_summary(formulation):
    if not isinstance(formulation.conditions, dict):
        return ''
    return '; '.join(['{}={}'.format(key, value) for key, value in formulation.conditions.items()])


def _formulation_ingredient_summary(formulation):
    return '; '.join([
        '{} {}{}'.format(
            ingredient.material.name,
            ingredient.ratio_or_amount,
            (' ' + ingredient.unit) if ingredient.unit else '',
        ).strip()
        for ingredient in formulation.ingredients.all()
        if ingredient.material_id
    ])


def _build_experiment_porosity_summary(experiment):
    porosity_images = [
        image for image in experiment.images.all()
        if image.image_category == ExperimentImage.CATEGORY_POROSITY
    ]
    analyzed_images = [
        image for image in porosity_images
        if image.porosity_percent is not None
    ]
    porosity_values = [float(image.porosity_percent) for image in analyzed_images]

    value_labels = []
    for index, image in enumerate(analyzed_images, start=1):
        label = (image.description or '').strip()
        if not label:
            label = 'Image {}'.format(index)
        value_labels.append('{}: {:.2f}%'.format(label, float(image.porosity_percent)))

    return {
        'porosity_image_count': len(porosity_images),
        'analyzed_porosity_image_count': len(analyzed_images),
        'porosity_avg_percent': round(sum(porosity_values) / len(porosity_values), 4) if porosity_values else None,
        'porosity_min_percent': round(min(porosity_values), 4) if porosity_values else None,
        'porosity_max_percent': round(max(porosity_values), 4) if porosity_values else None,
        'porosity_values_percent': '; '.join(value_labels),
    }


def _attach_porosity_summary(experiment):
    summary = _build_experiment_porosity_summary(experiment)
    for key, value in summary.items():
        setattr(experiment, key, value)
    return experiment


def _build_analyzed_porosity_images_payload(experiment):
    return json.dumps(_collect_analyzed_porosity_images(experiment))


def _collect_analyzed_porosity_images(experiment):
    items = []
    for image in experiment.images.all():
        if image.image_category != ExperimentImage.CATEGORY_POROSITY:
            continue
        if image.porosity_percent is None:
            continue
        items.append({
            'url': image.image.url,
            'description': image.description or '',
            'porosity_percent': round(float(image.porosity_percent), 4),
            'pore_count': image.pore_count,
            'overlay_url': image.porosity_overlay.url if image.porosity_overlay else '',
        })
    return items


def _get_export_queryset(exp_ids):
    queryset = Experiment.objects.select_related('formulation').prefetch_related(
        'images',
        'raw_files',
        'formulation__ingredients__material',
    ).order_by('-created_at')
    if exp_ids:
        queryset = queryset.filter(id__in=exp_ids)
    return queryset


def _build_flat_export_rows(experiments):
    condition_keys = sorted({
        key
        for experiment in experiments
        for key in ((experiment.conditions or {}).keys() if isinstance(experiment.conditions, dict) else [])
    })
    result_keys = sorted({
        key
        for experiment in experiments
        for key in ((experiment.results or {}).keys() if isinstance(experiment.results, dict) else [])
    })

    header = [
        'experiment_id',
        'evaluation_date',
        'test_type',
        'created_at',
        'updated_at',
        'memo',
        'formulation_id',
        'formulation_name',
        'formulation_manufacture_date',
        'formulation_description',
        'formulation_memo',
        'ingredient_count',
        'ingredient_summary',
        'formulation_conditions_summary',
        'image_count',
        'raw_file_count',
        'porosity_image_count',
        'analyzed_porosity_image_count',
        'porosity_avg_percent',
        'porosity_min_percent',
        'porosity_max_percent',
        'porosity_values_percent',
    ] + ['condition__{}'.format(key) for key in condition_keys] + ['result__{}'.format(key) for key in result_keys]

    rows = [header]
    for experiment in experiments:
        formulation = experiment.formulation
        porosity_summary = _build_experiment_porosity_summary(experiment)
        row = [
            experiment.id,
            experiment.evaluation_date,
            experiment.test_type,
            experiment.created_at.strftime('%Y-%m-%d %H:%M:%S'),
            experiment.updated_at.strftime('%Y-%m-%d %H:%M:%S'),
            experiment.memo,
            formulation.id,
            formulation.name,
            formulation.manufacture_date,
            formulation.description,
            formulation.memo,
            formulation.ingredients.count(),
            _formulation_ingredient_summary(formulation),
            _formulation_condition_summary(formulation),
            experiment.images.count(),
            experiment.raw_files.count(),
            porosity_summary['porosity_image_count'],
            porosity_summary['analyzed_porosity_image_count'],
            porosity_summary['porosity_avg_percent'],
            porosity_summary['porosity_min_percent'],
            porosity_summary['porosity_max_percent'],
            porosity_summary['porosity_values_percent'],
        ]
        row.extend([(experiment.conditions or {}).get(key, '') if isinstance(experiment.conditions, dict) else '' for key in condition_keys])
        row.extend([(experiment.results or {}).get(key, '') if isinstance(experiment.results, dict) else '' for key in result_keys])
        rows.append(row)
    return rows


def _build_multi_export_sheets(experiments):
    experiments_sheet = _build_flat_export_rows(experiments)
    linked_formulations = []
    seen_formulation_ids = set()
    for experiment in experiments:
        if experiment.formulation_id in seen_formulation_ids:
            continue
        seen_formulation_ids.add(experiment.formulation_id)
        linked_formulations.append(experiment.formulation)

    formulation_sheet = [[
        'formulation_id',
        'name',
        'manufacture_date',
        'description',
        'memo',
        'ingredient_count',
        'ingredient_summary',
        'conditions_summary',
        'created_at',
        'updated_at',
    ]]
    ingredient_sheet = [[
        'formulation_id',
        'formulation_name',
        'material_id',
        'material_name',
        'material_type',
        'ratio_or_amount',
        'unit',
    ]]
    porosity_image_sheet = [[
        'image_id',
        'experiment_id',
        'formulation_id',
        'formulation_name',
        'image_category',
        'image_path',
        'description',
        'is_representative',
        'porosity_percent',
        'pore_count',
        'mean_pore_area_px',
        'median_pore_area_px',
        'max_pore_area_px',
        'mean_equivalent_diameter_px',
        'threshold_mode',
        'threshold_value',
        'min_pore_area',
        'roi_x',
        'roi_y',
        'roi_width',
        'roi_height',
        'analyzed_at',
        'overlay_path',
    ]]

    for formulation in linked_formulations:
        formulation_sheet.append([
            formulation.id,
            formulation.name,
            formulation.manufacture_date,
            formulation.description,
            formulation.memo,
            formulation.ingredients.count(),
            _formulation_ingredient_summary(formulation),
            _formulation_condition_summary(formulation),
            formulation.created_at.strftime('%Y-%m-%d %H:%M:%S'),
            formulation.updated_at.strftime('%Y-%m-%d %H:%M:%S'),
        ])
        for ingredient in formulation.ingredients.all():
            if not ingredient.material_id:
                continue
            ingredient_sheet.append([
                formulation.id,
                formulation.name,
                ingredient.material_id,
                ingredient.material.name,
                ingredient.material.material_type,
                ingredient.ratio_or_amount,
                ingredient.unit,
            ])

    for experiment in experiments:
        for image in experiment.images.all():
            if image.image_category != ExperimentImage.CATEGORY_POROSITY:
                continue
            porosity_image_sheet.append([
                image.id,
                experiment.id,
                experiment.formulation_id,
                experiment.formulation.name,
                image.image_category,
                image.image.name,
                image.description,
                image.is_representative,
                image.porosity_percent,
                image.pore_count,
                image.mean_pore_area_px,
                image.median_pore_area_px,
                image.max_pore_area_px,
                image.mean_equivalent_diameter_px,
                image.porosity_threshold_mode,
                image.porosity_threshold_value,
                image.porosity_min_pore_area,
                image.porosity_roi_x,
                image.porosity_roi_y,
                image.porosity_roi_width,
                image.porosity_roi_height,
                image.porosity_analyzed_at.strftime('%Y-%m-%d %H:%M:%S') if image.porosity_analyzed_at else '',
                image.porosity_overlay.name if image.porosity_overlay else '',
            ])

    return [
        ('Experiments', experiments_sheet),
        ('Formulations', formulation_sheet),
        ('Formulation_Ingredients', ingredient_sheet),
        ('Porosity_Images', porosity_image_sheet),
    ]

@require_permission('experiments.view_experiment')
def experiment_list(request):
    query = request.GET.get('q', '').strip()
    page_size = 50 if request.GET.get('page_size') == '50' else 20
    
    experiments_queryset = Experiment.objects.select_related('formulation').prefetch_related('images', 'raw_files').all().order_by('-id')
    
    if query:
        experiments_queryset = experiments_queryset.filter(
            Q(formulation__name__icontains=query) |
            Q(test_type__icontains=query) |
            Q(evaluation_date__icontains=query) |
            Q(memo__icontains=query) |
            Q(conditions__icontains=query) |
            Q(results__icontains=query)
        ).distinct()
    
    # Extract unique result and condition keys
    result_keys = set()
    condition_keys = set()
    for exp in experiments_queryset:
        if isinstance(exp.results, dict):
            result_keys.update(exp.results.keys())
        if isinstance(exp.conditions, dict):
            condition_keys.update(exp.conditions.keys())
    
    result_keys = sorted(list(result_keys))
    condition_keys = sorted(list(condition_keys))
    paginator = Paginator(experiments_queryset, page_size)
    page_obj = paginator.get_page(request.GET.get('page'))
    for exp in page_obj:
        _attach_porosity_summary(exp)
        exp.analyzed_porosity_images_json = _build_analyzed_porosity_images_payload(exp)

    query_params = request.GET.copy()
    query_params.pop('page', None)
    page_query = '&' + query_params.urlencode() if query_params else ''
    
    return render(request, 'experiments/list.html', {
        'experiments': page_obj,
        'result_keys': result_keys,
        'condition_keys': condition_keys,
        'page_obj': page_obj,
        'page_size': page_size,
        'page_query': page_query,
        'q': query,
    })

@require_permission('experiments.add_experiment')
def experiment_add(request):
    result_defaults = _build_result_defaults_payload()

    if request.method == 'POST':
        formulation_id = request.POST.get('formulation_id')
        test_type = request.POST.get('test_type')
        try:
            evaluation_date = _normalize_short_date(request.POST.get('evaluation_date'))
        except ValueError as exc:
            messages.error(request, str(exc))
            formulations = _get_formulation_queryset()
            cond_fields, res_fields = _collect_experiment_fields(result_defaults)
            return render(request, 'experiments/form.html', {
                'formulations': formulations,
                'formulation_picker_json': _serialize_formulation_picker_data(formulations),
                'selected_formulation_id': formulation_id or '',
                'cond_fields': cond_fields,
                'res_fields': res_fields,
                'evaluation_date': request.POST.get('evaluation_date', ''),
                'form_data': request.POST,
                'result_defaults_json': json.dumps(result_defaults),
                'previous_experiment_json': _serialize_experiment_payload(
                    Experiment.objects.order_by('-created_at').first()
                ),
            })
        
        # Handle dynamic conditions
        conditions_dict = {}
        cond_keys = request.POST.getlist('condition_keys[]')
        cond_values = request.POST.getlist('condition_values[]')
        for k, v in zip(cond_keys, cond_values):
            k = _normalize_metric_key(k)
            v = str(v).strip()
            if k and v:
                conditions_dict[k] = _parse_scalar_metric_value(v)

        result_rows = _build_result_rows(
            request.POST.getlist('result_keys[]'),
            request.POST.getlist('result_values[]'),
            request.POST.getlist('result_units[]'),
            request.POST.getlist('result_area_mm2[]'),
            request.POST.getlist('result_modes[]'),
        )
        try:
            results_dict, result_measurements, memo, parse_warnings = _build_results_payload(
                result_rows,
                request.POST.get('memo', ''),
            )
        except ValueError as exc:
            messages.error(request, str(exc))
            formulations = _get_formulation_queryset()
            cond_fields, res_fields = _collect_experiment_fields(result_defaults)
            return render(request, 'experiments/form.html', {
                'formulations': formulations,
                'formulation_picker_json': _serialize_formulation_picker_data(formulations),
                'selected_formulation_id': formulation_id or '',
                'cond_fields': cond_fields,
                'res_fields': res_fields,
                'evaluation_date': request.POST.get('evaluation_date', ''),
                'form_data': request.POST,
                'result_defaults_json': json.dumps(result_defaults),
                'previous_experiment_json': _serialize_experiment_payload(
                    Experiment.objects.order_by('-created_at').first()
                ),
            })
        
        # Create base experiment record
        experiment = Experiment.objects.create(
            formulation_id=formulation_id,
            test_type=test_type,
            evaluation_date=evaluation_date,
            conditions=conditions_dict,
            results=results_dict,
            result_measurements=result_measurements,
            memo=memo
        )

        _push_result_parse_warnings(
            request,
            parse_warnings,
            prefix='Some mixed metric values were auto-cleaned.',
        )
        
        _save_experiment_uploaded_images(experiment, request)
            
        # Process multiple raw data files
        raw_files = request.FILES.getlist('raw_data_files')
        raw_data_descs = request.POST.getlist('raw_data_descs[]')
        
        for i, r_file in enumerate(raw_files):
            desc = raw_data_descs[i].strip() if i < len(raw_data_descs) else ''
            ExperimentRawData.objects.create(experiment=experiment, file=r_file, description=desc)
            
        messages.success(request, 'Experiment data successfully logged.')
        return redirect('experiments:list')
        
    formulations = _get_formulation_queryset()
    
    cond_fields, res_fields = _collect_experiment_fields(result_defaults)
    
    return render(request, 'experiments/form.html', {
        'formulations': formulations,
        'formulation_picker_json': _serialize_formulation_picker_data(formulations),
        'selected_formulation_id': '',
        'cond_fields': cond_fields,
        'res_fields': res_fields,
        'evaluation_date': '',
        'porosity_images': [],
        'general_images': [],
        'existing_raw_html': '',
        'result_defaults_json': json.dumps(result_defaults),
        'previous_experiment_json': _serialize_experiment_payload(
            Experiment.objects.order_by('-created_at').first()
        ),
    })


@require_permission('experiments.add_experiment')
def experiment_batch_add(request):
    formulations = _get_formulation_queryset()
    result_defaults = _build_result_defaults_payload()

    if request.method == 'POST':
        try:
            evaluation_date = _normalize_short_date(request.POST.get('evaluation_date'))
            common_formulation_id = request.POST.get('formulation_id')
            payload = json.loads(request.POST.get('batch_payload') or '[]')
        except (ValueError, json.JSONDecodeError) as exc:
            messages.error(request, str(exc))
            cond_fields, res_fields = _collect_experiment_fields(result_defaults)
            return render(request, 'experiments/batch_form.html', {
                'formulations': formulations,
                'formulation_picker_json': _serialize_formulation_picker_data(formulations),
                'selected_formulation_id': request.POST.get('formulation_id', ''),
                'cond_fields': cond_fields,
                'res_fields': res_fields,
                'evaluation_date': request.POST.get('evaluation_date', ''),
                'batch_payload': request.POST.get('batch_payload', '[]'),
                'result_defaults_json': json.dumps(result_defaults),
                'previous_experiment_json': _serialize_experiment_payload(
                    Experiment.objects.order_by('-created_at').first()
                ),
            })

        created_count = 0
        parse_warnings = []
        for item in payload:
            formulation_id = item.get('formulation_id') or common_formulation_id
            test_type = (item.get('test_type') or '').strip()
            if not formulation_id or not test_type:
                continue

            conditions = {}
            for condition in item.get('conditions', []):
                key = _normalize_metric_key(condition.get('key', ''))
                value = str(condition.get('value', '')).strip()
                if not key or not value:
                    continue
                conditions[key] = _parse_scalar_metric_value(value)

            result_rows = _build_result_rows(
                [result.get('key', '') for result in item.get('results', [])],
                [result.get('value', '') for result in item.get('results', [])],
                [result.get('unit', '') for result in item.get('results', [])],
                [result.get('area_mm2', '') for result in item.get('results', [])],
                [result.get('mode', '') for result in item.get('results', [])],
            )
            try:
                results, result_measurements, memo, item_warnings = _build_results_payload(
                    result_rows,
                    (item.get('memo') or '').strip(),
                )
            except ValueError as exc:
                messages.error(request, 'Batch item skipped ({}): {}'.format(test_type, str(exc)))
                continue

            for warning in item_warnings:
                parse_warnings.append('[{}] {}'.format(test_type, warning))

            Experiment.objects.create(
                formulation_id=formulation_id,
                test_type=test_type,
                evaluation_date=evaluation_date,
                memo=memo,
                conditions=conditions,
                results=results,
                result_measurements=result_measurements,
            )
            created_count += 1

        _push_result_parse_warnings(
            request,
            parse_warnings,
            prefix='Batch mixed metric values were auto-cleaned.',
        )
        messages.success(request, '{} experiments logged successfully.'.format(created_count))
        return redirect('experiments:list')

    cond_fields, res_fields = _collect_experiment_fields(result_defaults)
    return render(request, 'experiments/batch_form.html', {
        'formulations': formulations,
        'formulation_picker_json': _serialize_formulation_picker_data(formulations),
        'selected_formulation_id': '',
        'cond_fields': cond_fields,
        'res_fields': res_fields,
        'evaluation_date': '',
        'batch_payload': '[]',
        'result_defaults_json': json.dumps(result_defaults),
        'previous_experiment_json': _serialize_experiment_payload(
            Experiment.objects.order_by('-created_at').first()
        ),
    })


@require_permission('experiments.view_experiment')
def experiment_export(request):
    export_format = (request.GET.get('format') or 'flat').strip().lower()
    exp_ids = [exp_id for exp_id in request.GET.getlist('exp_ids') if str(exp_id).strip()]
    experiments = list(_get_export_queryset(exp_ids))

    if not experiments:
        messages.warning(request, 'No experiments available for export.')
        return redirect('experiments:list')

    if export_format == 'multi':
        sheets = _build_multi_export_sheets(experiments)
        filename = 'experiments_multi_{}.xlsx'.format(timezone.now().strftime('%Y%m%d_%H%M%S'))
    else:
        sheets = [('Experiments', _build_flat_export_rows(experiments))]
        filename = 'experiments_flat_{}.xlsx'.format(timezone.now().strftime('%Y%m%d_%H%M%S'))

    response = HttpResponse(
        _build_xlsx_bytes(sheets),
        content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'
    )
    response['Content-Disposition'] = 'attachment; filename="{}"'.format(filename)
    return response


@require_permission('experiments.change_experiment')
def experiment_image_analyze_porosity(request, image_id):
    if request.method != 'POST':
        return JsonResponse({'status': 'error', 'message': 'Invalid request method.'}, status=405)

    image = get_object_or_404(ExperimentImage, pk=image_id)
    if image.image_category != ExperimentImage.CATEGORY_POROSITY:
        return JsonResponse({'status': 'error', 'message': 'Only porosity images can be analyzed.'}, status=400)

    try:
        payload = json.loads(request.body or '{}')
    except json.JSONDecodeError:
        return JsonResponse({'status': 'error', 'message': 'Invalid JSON payload.'}, status=400)

    auto_threshold = payload.get('auto_threshold', True)
    threshold_value = None if auto_threshold else payload.get('threshold_value')
    min_pore_area = payload.get('min_pore_area', 20)
    try:
        min_pore_area = max(int(min_pore_area), 1)
    except (TypeError, ValueError):
        min_pore_area = 20

    roi = _get_roi_payload(payload.get('roi') or {})

    try:
        result = analyze_porosity(
            image_path=image.image.path,
            threshold_value=threshold_value,
            blur_kernel_size=5,
            min_pore_area=min_pore_area,
            morph_kernel_size=3,
            roi=roi,
            return_overlay_bytes=True,
        )
    except Exception as exc:
        return JsonResponse({'status': 'error', 'message': str(exc)}, status=400)

    overlay_bytes = result.pop('overlay_bytes', None)
    if overlay_bytes:
        overlay_name = 'analysis_exp{}_img{}.png'.format(image.experiment_id, image.id)
        image.porosity_overlay.save(overlay_name, ContentFile(overlay_bytes), save=False)

    image.porosity_percent = result.get('porosity_percent')
    image.pore_count = result.get('pore_count')
    image.mean_pore_area_px = result.get('mean_pore_area_px')
    image.median_pore_area_px = result.get('median_pore_area_px')
    image.max_pore_area_px = result.get('max_pore_area_px')
    image.mean_equivalent_diameter_px = result.get('mean_equivalent_diameter_px')
    image.porosity_threshold_mode = result.get('threshold_mode') or 'auto'
    image.porosity_threshold_value = result.get('threshold_value')
    image.porosity_min_pore_area = min_pore_area
    image.porosity_analyzed_at = timezone.now()
    image.porosity_roi_x = roi.get('x') if roi else None
    image.porosity_roi_y = roi.get('y') if roi else None
    image.porosity_roi_width = roi.get('width') if roi else None
    image.porosity_roi_height = roi.get('height') if roi else None
    image.save()

    serialized = _serialize_experiment_image(image)
    serialized.update({
        'threshold_mode': result.get('threshold_mode'),
        'roi': result.get('roi'),
    })
    return JsonResponse({'status': 'success', 'image': serialized})


@require_permission('experiments.view_experiment')
def experiment_porosity_images(request, pk):
    experiment = get_object_or_404(
        Experiment.objects.prefetch_related('images'),
        pk=pk,
    )
    return JsonResponse({
        'status': 'success',
        'items': _collect_analyzed_porosity_images(experiment),
    })


@require_permission('experiments.view_experiment')
def experiment_compare(request):
    exp_ids = request.GET.getlist('exp_ids')
    if not exp_ids:
        messages.warning(request, "No experiments selected for comparison.")
        return redirect('experiments:list')
        
    experiments = list(
        Experiment.objects.filter(id__in=exp_ids)
        .select_related('formulation')
        .prefetch_related('images', 'raw_files')
    )

    result_keys = set()
    condition_keys = set()
    chart_data = []
    porosity_keys = [
        'analyzed_image_count',
        'avg_percent',
        'min_percent',
        'max_percent',
    ]

    for exp in experiments:
        _attach_porosity_summary(exp)
        if isinstance(exp.results, dict):
            result_keys.update(exp.results.keys())
        if isinstance(exp.conditions, dict):
            condition_keys.update(exp.conditions.keys())
            
        chart_data.append({
            'id': exp.id,
            'label': f"Exp #{exp.id} ({exp.formulation.name})",
            'conditions': exp.conditions if isinstance(exp.conditions, dict) else {},
            'results': exp.results if isinstance(exp.results, dict) else {},
            'porosity': {
                'analyzed_image_count': exp.analyzed_porosity_image_count,
                'avg_percent': exp.porosity_avg_percent,
                'min_percent': exp.porosity_min_percent,
                'max_percent': exp.porosity_max_percent,
            },
        })
            
    import json
    return render(request, 'experiments/compare.html', {
        'experiments': experiments,
        'result_keys': sorted(list(result_keys)),
        'condition_keys': sorted(list(condition_keys)),
        'porosity_keys': porosity_keys,
        'chart_data_json': json.dumps(chart_data)
    })

@require_permission('experiments.delete_experiment')
def experiment_delete(request, pk):
    if request.method != 'POST':
        messages.error(request, 'Delete must be requested with POST.')
        return redirect('experiments:list')

    exp = get_object_or_404(Experiment, pk=pk)
    exp.delete()
    messages.success(request, 'Experiment deleted successfully.')
    return redirect('experiments:list')

@require_permission('experiments.change_experiment')
def experiment_edit(request, pk):
    experiment = get_object_or_404(Experiment, pk=pk)
    next_url = _get_safe_next_url(request)
    result_defaults = _build_result_defaults_payload()

    def render_edit_form(form_data=None):
        formulations = _get_formulation_queryset()
        cond_fields, res_fields = _collect_edit_experiment_fields(experiment, result_defaults)
        porosity_images, general_images = _get_experiment_image_groups(experiment)
        return render(request, 'experiments/form.html', {
            'experiment': experiment,
            'next_url': next_url,
            'formulations': formulations,
            'formulation_picker_json': _serialize_formulation_picker_data(formulations),
            'selected_formulation_id': experiment.formulation_id or '',
            'cond_fields': cond_fields,
            'res_fields': res_fields,
            'porosity_images': porosity_images,
            'general_images': general_images,
            'existing_images_html': _build_existing_images_html(experiment),
            'existing_raw_html': _build_existing_raw_html(experiment),
            'result_defaults_json': json.dumps(result_defaults),
            'form_data': form_data,
            'previous_experiment_json': _serialize_experiment_payload(
                Experiment.objects.order_by('-created_at').first()
            ),
        })

    if request.method == 'POST':
        experiment.formulation_id = request.POST.get('formulation_id')
        experiment.test_type = request.POST.get('test_type')
        try:
            experiment.evaluation_date = _normalize_short_date(request.POST.get('evaluation_date'))
        except ValueError as exc:
            messages.error(request, str(exc))
            return render_edit_form(request.POST)
            existing_images_html = ''
            for i, img in enumerate(experiment.images.all()):
                checked = 'checked' if img.is_representative else ''
                existing_images_html += (
                    '<div style="display: flex; gap: 12px; align-items: center; padding: 8px; '
                    'border: 1px solid var(--border-color); border-radius: 6px; background-color: white;">'
                    '<img src="{}" style="height: 40px; border-radius: 4px;">'
                    '<span style="flex: 1; font-size: 0.875rem; color: var(--text-main);">Image #{}</span>'
                    '<label style="color: #047857; font-size: 0.875rem; display: flex; align-items: center; gap: 4px; cursor: pointer; margin-right: 12px;">'
                    '<input type="checkbox" name="representative_image_ids[]" value="{}" {}> ????대?吏 吏??'
                    '</label>'
                    '<label style="color: #EF4444; font-size: 0.875rem; display: flex; align-items: center; gap: 4px; cursor: pointer;">'
                    '<input type="checkbox" name="delete_image_ids[]" value="{}"> Delete'
                    '</label></div>'
                ).format(img.image.url, i + 1, img.id, checked, img.id)
            return render_edit_form(request.POST)
        
        # Handle dynamic conditions
        conditions_dict = {}
        cond_keys = request.POST.getlist('condition_keys[]')
        cond_values = request.POST.getlist('condition_values[]')
        for k, v in zip(cond_keys, cond_values):
            k = _normalize_metric_key(k)
            v = str(v).strip()
            if k and v:
                conditions_dict[k] = _parse_scalar_metric_value(v)
        experiment.conditions = conditions_dict

        result_rows = _build_result_rows(
            request.POST.getlist('result_keys[]'),
            request.POST.getlist('result_values[]'),
            request.POST.getlist('result_units[]'),
            request.POST.getlist('result_area_mm2[]'),
            request.POST.getlist('result_modes[]'),
        )
        try:
            results_dict, result_measurements, memo, parse_warnings = _build_results_payload(
                result_rows,
                request.POST.get('memo', ''),
            )
        except ValueError as exc:
            messages.error(request, str(exc))
            return render_edit_form(request.POST)
        experiment.results = results_dict
        experiment.result_measurements = result_measurements
        experiment.memo = memo
                
        experiment.save()
        _push_result_parse_warnings(
            request,
            parse_warnings,
            prefix='Some mixed metric values were auto-cleaned.',
        )

        existing_image_ids = request.POST.getlist('existing_image_ids[]')
        existing_image_descs = request.POST.getlist('existing_image_descs[]')
        for image_id, desc in zip(existing_image_ids, existing_image_descs):
            ExperimentImage.objects.filter(id=image_id, experiment=experiment).update(description=(desc or '').strip())
        
        ExperimentImage.objects.filter(experiment=experiment).update(is_representative=False)
        rep_ids = request.POST.getlist('representative_image_ids[]')
        if rep_ids:
            ExperimentImage.objects.filter(id__in=rep_ids, experiment=experiment).update(is_representative=True)
        
        # Handle file deletions
        images_to_delete = request.POST.getlist('delete_image_ids[]')
        if images_to_delete:
            ExperimentImage.objects.filter(id__in=images_to_delete, experiment=experiment).delete()
            
        raw_to_delete = request.POST.getlist('delete_raw_ids[]')
        if raw_to_delete:
            ExperimentRawData.objects.filter(id__in=raw_to_delete, experiment=experiment).delete()
        
        _save_experiment_uploaded_images(experiment, request)
            
        # Process multiple raw data files (new ones)
        raw_files = request.FILES.getlist('raw_data_files')
        raw_data_descs = request.POST.getlist('raw_data_descs[]')
        for i, r_file in enumerate(raw_files):
            desc = raw_data_descs[i].strip() if i < len(raw_data_descs) else ''
            ExperimentRawData.objects.create(experiment=experiment, file=r_file, description=desc)
            
        messages.success(request, 'Experiment data successfully updated.')
        if next_url:
            return redirect(next_url)
        return redirect('experiments:list')
        
    formulations = _get_formulation_queryset()
    
    cond_fields, res_fields = _collect_edit_experiment_fields(experiment, result_defaults)
    porosity_images, general_images = _get_experiment_image_groups(experiment)
    
    # Pre-render existing files HTML to avoid VSCode formatter breaking template tags
    existing_images_html = ''
    for i, img in enumerate(experiment.images.all()):
        checked = 'checked' if img.is_representative else ''
        existing_images_html += (
            '<div style="display: flex; gap: 12px; align-items: center; padding: 8px; '
            'border: 1px solid var(--border-color); border-radius: 6px; background-color: white;">'
            '<img src="{}" style="height: 40px; border-radius: 4px;">'
            '<div style="flex: 1; display: flex; flex-direction: column; gap: 6px;">'
            '<span style="font-size: 0.875rem; color: var(--text-main);">Image #{}</span>'
            '<input type="hidden" name="existing_image_ids[]" value="{}">'
            '<input type="text" name="existing_image_descs[]" value="{}" placeholder="Image description" '
            'style="width: 100%; padding: 8px; border: 1px solid var(--border-color); border-radius: 4px;">'
            '</div>'
            '<label style="color: #047857; font-size: 0.875rem; display: flex; align-items: center; gap: 4px; cursor: pointer; margin-right: 12px;">'
            '<input type="checkbox" name="representative_image_ids[]" value="{}" {}> 대표 이미지 지정'
            '</label>'
            '<label style="color: #EF4444; font-size: 0.875rem; display: flex; align-items: center; gap: 4px; cursor: pointer;">'
            '<input type="checkbox" name="delete_image_ids[]" value="{}"> Delete'
            '</label></div>'
        ).format(img.image.url, i + 1, img.id, html_escape(img.description or ''), img.id, checked, img.id)
    
    existing_raw_html = ''
    for rf in experiment.raw_files.all():
        existing_raw_html += (
            '<div style="display: flex; gap: 12px; align-items: center; padding: 8px; '
            'border: 1px solid var(--border-color); border-radius: 6px; background-color: white;">'
            '<i class="fas fa-file-csv" style="color: #10B981; font-size: 1.5rem;"></i>'
            '<span style="flex: 1; font-size: 0.875rem; color: var(--text-main);">{}</span>'
            '<label style="color: #EF4444; font-size: 0.875rem; display: flex; align-items: center; gap: 4px; cursor: pointer;">'
            '<input type="checkbox" name="delete_raw_ids[]" value="{}"> Delete'
            '</label></div>'
        ).format(rf.file.name, rf.id)
    
    return render_edit_form()
