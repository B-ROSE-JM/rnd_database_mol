from django.shortcuts import render, redirect, get_object_or_404
from django.contrib import messages
from django.db.models import Q, Max
from django.utils import timezone
from django.http import HttpResponse
from .models import Experiment, ExperimentImage, ExperimentRawData
from formulations.models import Formulation
import csv
import json
from io import BytesIO
from zipfile import ZipFile, ZIP_DEFLATED
from xml.sax.saxutils import escape


def _normalize_short_date(raw_value):
    value = (raw_value or '').strip()
    if not value:
        return timezone.now().strftime('%y-%m-%d')

    digits = ''.join(ch for ch in value if ch.isdigit())
    if len(digits) != 6:
        raise ValueError('Evaluation date must be entered as YYMMDD or YY-MM-DD.')
    return f'{digits[:2]}-{digits[2:4]}-{digits[4:6]}'


def _collect_experiment_fields():
    all_cond_keys = set()
    all_res_keys = set()
    for exp in Experiment.objects.all():
        if isinstance(exp.conditions, dict):
            all_cond_keys.update(exp.conditions.keys())
        if isinstance(exp.results, dict):
            all_res_keys.update(exp.results.keys())

    cond_fields = [{'key': key, 'val': '', 'type': 'text'} for key in sorted(list(all_cond_keys))]
    res_fields = [{'key': key, 'val': '', 'type': 'text'} for key in sorted(list(all_res_keys))]
    return cond_fields, res_fields


def _serialize_experiment_payload(experiment):
    if not experiment:
        return ''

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
                'value': value,
                'type': 'number' if isinstance(value, (int, float)) else 'text',
            }
            for key, value in (experiment.results.items() if isinstance(experiment.results, dict) else [])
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
    ] + ['condition__{}'.format(key) for key in condition_keys] + ['result__{}'.format(key) for key in result_keys]

    rows = [header]
    for experiment in experiments:
        formulation = experiment.formulation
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

    return [
        ('Experiments', experiments_sheet),
        ('Formulations', formulation_sheet),
        ('Formulation_Ingredients', ingredient_sheet),
    ]

def experiment_list(request):
    query = request.GET.get('q', '').strip()
    
    experiments = Experiment.objects.select_related('formulation').prefetch_related('images', 'raw_files').all().order_by('-created_at')
    
    if query:
        experiments = experiments.filter(
            Q(formulation__name__icontains=query) |
            Q(test_type__icontains=query)
        ).distinct()
    
    # Extract unique result and condition keys
    result_keys = set()
    condition_keys = set()
    for exp in experiments:
        if isinstance(exp.results, dict):
            result_keys.update(exp.results.keys())
        if isinstance(exp.conditions, dict):
            condition_keys.update(exp.conditions.keys())
    
    result_keys = sorted(list(result_keys))
    condition_keys = sorted(list(condition_keys))
    
    return render(request, 'experiments/list.html', {
        'experiments': experiments,
        'result_keys': result_keys,
        'condition_keys': condition_keys
    })

def experiment_add(request):
    if request.method == 'POST':
        formulation_id = request.POST.get('formulation_id')
        test_type = request.POST.get('test_type')
        try:
            evaluation_date = _normalize_short_date(request.POST.get('evaluation_date'))
        except ValueError as exc:
            messages.error(request, str(exc))
            formulations = _get_formulation_queryset()
            cond_fields, res_fields = _collect_experiment_fields()
            return render(request, 'experiments/form.html', {
                'formulations': formulations,
                'formulation_picker_json': _serialize_formulation_picker_data(formulations),
                'selected_formulation_id': formulation_id or '',
                'cond_fields': cond_fields,
                'res_fields': res_fields,
                'evaluation_date': request.POST.get('evaluation_date', ''),
                'form_data': request.POST,
                'previous_experiment_json': _serialize_experiment_payload(
                    Experiment.objects.order_by('-created_at').first()
                ),
            })
        
        # Handle dynamic conditions
        conditions_dict = {}
        cond_keys = request.POST.getlist('condition_keys[]')
        cond_values = request.POST.getlist('condition_values[]')
        for k, v in zip(cond_keys, cond_values):
            k = k.strip()
            v = v.strip()
            if k and v:
                try:
                    conditions_dict[k] = float(v)
                except ValueError:
                    conditions_dict[k] = v

        # Handle dynamic result metrics
        results_dict = {}
        res_keys = request.POST.getlist('result_keys[]')
        res_values = request.POST.getlist('result_values[]')
        for k, v in zip(res_keys, res_values):
            k = k.strip()
            v = v.strip()
            if k and v:
                try:
                    results_dict[k] = float(v)
                except ValueError:
                    results_dict[k] = v
                
        memo = request.POST.get('memo', '')
        
        # Create base experiment record
        experiment = Experiment.objects.create(
            formulation_id=formulation_id,
            test_type=test_type,
            evaluation_date=evaluation_date,
            conditions=conditions_dict,
            results=results_dict,
            memo=memo
        )
        
        # Process multiple images
        images = request.FILES.getlist('image_files')
        image_descs = request.POST.getlist('image_descs[]')
        for i, img in enumerate(images):
            desc = image_descs[i].strip() if i < len(image_descs) else ''
            ExperimentImage.objects.create(experiment=experiment, image=img, description=desc)
            
        # Process multiple raw data files
        raw_files = request.FILES.getlist('raw_data_files')
        raw_data_descs = request.POST.getlist('raw_data_descs[]')
        
        for i, r_file in enumerate(raw_files):
            desc = raw_data_descs[i].strip() if i < len(raw_data_descs) else ''
            ExperimentRawData.objects.create(experiment=experiment, file=r_file, description=desc)
            
        messages.success(request, 'Experiment data successfully logged.')
        return redirect('experiments:list')
        
    formulations = _get_formulation_queryset()
    
    cond_fields, res_fields = _collect_experiment_fields()
    
    return render(request, 'experiments/form.html', {
        'formulations': formulations,
        'formulation_picker_json': _serialize_formulation_picker_data(formulations),
        'selected_formulation_id': '',
        'cond_fields': cond_fields,
        'res_fields': res_fields,
        'evaluation_date': '',
        'previous_experiment_json': _serialize_experiment_payload(
            Experiment.objects.order_by('-created_at').first()
        ),
    })


def experiment_batch_add(request):
    formulations = _get_formulation_queryset()

    if request.method == 'POST':
        try:
            evaluation_date = _normalize_short_date(request.POST.get('evaluation_date'))
            common_formulation_id = request.POST.get('formulation_id')
            payload = json.loads(request.POST.get('batch_payload') or '[]')
        except (ValueError, json.JSONDecodeError) as exc:
            messages.error(request, str(exc))
            cond_fields, res_fields = _collect_experiment_fields()
            return render(request, 'experiments/batch_form.html', {
                'formulations': formulations,
                'formulation_picker_json': _serialize_formulation_picker_data(formulations),
                'selected_formulation_id': request.POST.get('formulation_id', ''),
                'cond_fields': cond_fields,
                'res_fields': res_fields,
                'evaluation_date': request.POST.get('evaluation_date', ''),
                'batch_payload': request.POST.get('batch_payload', '[]'),
                'previous_experiment_json': _serialize_experiment_payload(
                    Experiment.objects.order_by('-created_at').first()
                ),
            })

        created_count = 0
        for item in payload:
            formulation_id = item.get('formulation_id') or common_formulation_id
            test_type = (item.get('test_type') or '').strip()
            if not formulation_id or not test_type:
                continue

            conditions = {}
            for condition in item.get('conditions', []):
                key = str(condition.get('key', '')).strip()
                value = str(condition.get('value', '')).strip()
                if not key or not value:
                    continue
                try:
                    conditions[key] = float(value)
                except ValueError:
                    conditions[key] = value

            results = {}
            for result in item.get('results', []):
                key = str(result.get('key', '')).strip()
                value = str(result.get('value', '')).strip()
                if not key or not value:
                    continue
                try:
                    results[key] = float(value)
                except ValueError:
                    results[key] = value

            Experiment.objects.create(
                formulation_id=formulation_id,
                test_type=test_type,
                evaluation_date=evaluation_date,
                memo=(item.get('memo') or '').strip(),
                conditions=conditions,
                results=results,
            )
            created_count += 1

        messages.success(request, '{} experiments logged successfully.'.format(created_count))
        return redirect('experiments:list')

    cond_fields, res_fields = _collect_experiment_fields()
    return render(request, 'experiments/batch_form.html', {
        'formulations': formulations,
        'formulation_picker_json': _serialize_formulation_picker_data(formulations),
        'selected_formulation_id': '',
        'cond_fields': cond_fields,
        'res_fields': res_fields,
        'evaluation_date': '',
        'batch_payload': '[]',
        'previous_experiment_json': _serialize_experiment_payload(
            Experiment.objects.order_by('-created_at').first()
        ),
    })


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


def experiment_compare(request):
    exp_ids = request.GET.getlist('exp_ids')
    if not exp_ids:
        messages.warning(request, "No experiments selected for comparison.")
        return redirect('experiments:list')
        
    experiments = Experiment.objects.filter(id__in=exp_ids).select_related('formulation').prefetch_related('images', 'raw_files')
    
    result_keys = set()
    condition_keys = set()
    chart_data = []
    
    for exp in experiments:
        if isinstance(exp.results, dict):
            result_keys.update(exp.results.keys())
        if isinstance(exp.conditions, dict):
            condition_keys.update(exp.conditions.keys())
            
        chart_data.append({
            'id': exp.id,
            'label': f"Exp #{exp.id} ({exp.formulation.name})",
            'conditions': exp.conditions if isinstance(exp.conditions, dict) else {},
            'results': exp.results if isinstance(exp.results, dict) else {},
        })
            
    import json
    return render(request, 'experiments/compare.html', {
        'experiments': experiments,
        'result_keys': sorted(list(result_keys)),
        'condition_keys': sorted(list(condition_keys)),
        'chart_data_json': json.dumps(chart_data)
    })

def experiment_delete(request, pk):
    if request.method != 'POST':
        messages.error(request, 'Delete must be requested with POST.')
        return redirect('experiments:list')

    exp = get_object_or_404(Experiment, pk=pk)
    exp.delete()
    messages.success(request, 'Experiment deleted successfully.')
    return redirect('experiments:list')

def experiment_edit(request, pk):
    experiment = get_object_or_404(Experiment, pk=pk)

    if request.method == 'POST':
        experiment.formulation_id = request.POST.get('formulation_id')
        experiment.test_type = request.POST.get('test_type')
        try:
            experiment.evaluation_date = _normalize_short_date(request.POST.get('evaluation_date'))
        except ValueError as exc:
            messages.error(request, str(exc))
            formulations = _get_formulation_queryset()
            all_cond_keys = set()
            all_res_keys = set()
            for exp in Experiment.objects.all():
                if isinstance(exp.conditions, dict):
                    all_cond_keys.update(exp.conditions.keys())
                if isinstance(exp.results, dict):
                    all_res_keys.update(exp.results.keys())
            cond_fields = []
            for k in sorted(list(all_cond_keys)):
                val = experiment.conditions.get(k, '') if isinstance(experiment.conditions, dict) else ''
                input_type = 'number' if isinstance(val, (int, float)) and val != '' else 'text'
                cond_fields.append({'key': k, 'val': val, 'type': input_type})
            res_fields = []
            for k in sorted(list(all_res_keys)):
                val = experiment.results.get(k, '') if isinstance(experiment.results, dict) else ''
                input_type = 'number' if isinstance(val, (int, float)) and val != '' else 'text'
                res_fields.append({'key': k, 'val': val, 'type': input_type})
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
            return render(request, 'experiments/form.html', {
                'experiment': experiment,
                'formulations': formulations,
                'formulation_picker_json': _serialize_formulation_picker_data(formulations),
                'selected_formulation_id': experiment.formulation_id or '',
                'cond_fields': cond_fields,
                'res_fields': res_fields,
                'existing_images_html': existing_images_html,
                'existing_raw_html': existing_raw_html,
            })
        
        # Handle dynamic conditions
        conditions_dict = {}
        cond_keys = request.POST.getlist('condition_keys[]')
        cond_values = request.POST.getlist('condition_values[]')
        for k, v in zip(cond_keys, cond_values):
            k = k.strip()
            v = v.strip()
            if k and v:
                try:
                    conditions_dict[k] = float(v)
                except ValueError:
                    conditions_dict[k] = v
        experiment.conditions = conditions_dict

        # Handle dynamic result metrics
        results_dict = {}
        res_keys = request.POST.getlist('result_keys[]')
        res_values = request.POST.getlist('result_values[]')
        for k, v in zip(res_keys, res_values):
            k = k.strip()
            v = v.strip()
            if k and v:
                try:
                    results_dict[k] = float(v)
                except ValueError:
                    results_dict[k] = v
        experiment.results = results_dict
        experiment.memo = request.POST.get('memo', '')
                
        experiment.save()
        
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
        
        # Process multiple images (new ones)
        images = request.FILES.getlist('image_files')
        image_descs = request.POST.getlist('image_descs[]')
        for i, img in enumerate(images):
            desc = image_descs[i].strip() if i < len(image_descs) else ''
            ExperimentImage.objects.create(experiment=experiment, image=img, description=desc)
            
        # Process multiple raw data files (new ones)
        raw_files = request.FILES.getlist('raw_data_files')
        raw_data_descs = request.POST.getlist('raw_data_descs[]')
        for i, r_file in enumerate(raw_files):
            desc = raw_data_descs[i].strip() if i < len(raw_data_descs) else ''
            ExperimentRawData.objects.create(experiment=experiment, file=r_file, description=desc)
            
        messages.success(request, 'Experiment data successfully updated.')
        return redirect('experiments:list')
        
    formulations = _get_formulation_queryset()
    
    # Get previously used condition keys and result keys for pre-population
    all_cond_keys = set()
    all_res_keys = set()
    
    for exp in Experiment.objects.all():
        if isinstance(exp.conditions, dict):
            all_cond_keys.update(exp.conditions.keys())
        if isinstance(exp.results, dict):
            all_res_keys.update(exp.results.keys())
            
    cond_fields = []
    for k in sorted(list(all_cond_keys)):
        val = experiment.conditions.get(k, '') if isinstance(experiment.conditions, dict) else ''
        input_type = 'number' if isinstance(val, (int, float)) and val != '' else 'text'
        cond_fields.append({'key': k, 'val': val, 'type': input_type})
        
    res_fields = []
    for k in sorted(list(all_res_keys)):
        val = experiment.results.get(k, '') if isinstance(experiment.results, dict) else ''
        input_type = 'number' if isinstance(val, (int, float)) and val != '' else 'text'
        res_fields.append({'key': k, 'val': val, 'type': input_type})
    
    # Pre-render existing files HTML to avoid VSCode formatter breaking template tags
    existing_images_html = ''
    for i, img in enumerate(experiment.images.all()):
        checked = 'checked' if img.is_representative else ''
        existing_images_html += (
            '<div style="display: flex; gap: 12px; align-items: center; padding: 8px; '
            'border: 1px solid var(--border-color); border-radius: 6px; background-color: white;">'
            '<img src="{}" style="height: 40px; border-radius: 4px;">'
            '<span style="flex: 1; font-size: 0.875rem; color: var(--text-main);">Image #{}</span>'
            '<label style="color: #047857; font-size: 0.875rem; display: flex; align-items: center; gap: 4px; cursor: pointer; margin-right: 12px;">'
            '<input type="checkbox" name="representative_image_ids[]" value="{}" {}> 대표 이미지 지정'
            '</label>'
            '<label style="color: #EF4444; font-size: 0.875rem; display: flex; align-items: center; gap: 4px; cursor: pointer;">'
            '<input type="checkbox" name="delete_image_ids[]" value="{}"> Delete'
            '</label></div>'
        ).format(img.image.url, i + 1, img.id, checked, img.id)
    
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
    
    return render(request, 'experiments/form.html', {
        'experiment': experiment,
        'formulations': formulations,
        'formulation_picker_json': _serialize_formulation_picker_data(formulations),
        'selected_formulation_id': experiment.formulation_id or '',
        'cond_fields': cond_fields,
        'res_fields': res_fields,
        'existing_images_html': existing_images_html,
        'existing_raw_html': existing_raw_html
    })
