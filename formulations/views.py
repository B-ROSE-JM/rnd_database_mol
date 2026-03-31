from django.shortcuts import render, redirect, get_object_or_404
from django.contrib import messages
from django.utils import timezone
from django.http import HttpResponse
from django.core.paginator import Paginator
from django.db.models import Q
from django.utils.http import url_has_allowed_host_and_scheme
import json
from .models import Formulation, FormulationIngredient
from materials.models import Material
from om.models import OrganicMaterial
from mm.models import MetalMaterial
from rnd_platform.xlsx_export import build_xlsx_bytes
from rnd_platform.authz import require_permission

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
        raise ValueError('Manufacture date must be entered as YYMMDD or YY-MM-DD.')
    return f'{digits[:2]}-{digits[2:4]}-{digits[4:6]}'


def _sync_material_catalog():
    om_keys = set()
    for source in OrganicMaterial.objects.all():
        om_keys.add((source.name, source.material_type))
        custom_attributes = dict(source.custom_attributes) if isinstance(source.custom_attributes, dict) else {}
        custom_attributes['_source_abbr'] = 'OM'
        Material.objects.update_or_create(
            name=source.name,
            material_type=source.material_type,
            defaults={
                'cost_per_kg': source.cost_per_kg,
                'is_commercial': source.is_commercial,
                'custom_attributes': custom_attributes,
            },
        )

    mm_keys = set()
    for source in MetalMaterial.objects.all():
        mm_keys.add((source.name, source.material_type))
        custom_attributes = dict(source.custom_attributes) if isinstance(source.custom_attributes, dict) else {}
        custom_attributes['_source_abbr'] = 'MM'
        Material.objects.update_or_create(
            name=source.name,
            material_type=source.material_type,
            defaults={
                'cost_per_kg': source.cost_per_kg,
                'is_commercial': source.is_commercial,
                'custom_attributes': custom_attributes,
            },
        )

    stale_material_ids = []
    for material in Material.objects.all():
        custom_attributes = material.custom_attributes if isinstance(material.custom_attributes, dict) else {}
        source_abbr = custom_attributes.get('_source_abbr')
        material_key = (material.name, material.material_type)
        if source_abbr == 'OM' and material_key not in om_keys:
            stale_material_ids.append(material.id)
        elif source_abbr == 'MM' and material_key not in mm_keys:
            stale_material_ids.append(material.id)

    if stale_material_ids:
        Material.objects.filter(id__in=stale_material_ids).delete()

    materials = []
    for material in Material.objects.all():
        custom_attributes = material.custom_attributes if isinstance(material.custom_attributes, dict) else {}
        if '_source_abbr' not in custom_attributes:
            custom_attributes['_source_abbr'] = 'RM'
            material.custom_attributes = custom_attributes
            material.save(update_fields=['custom_attributes'])
        materials.append(material)

    return sorted(
        materials,
        key=lambda material: (
            (material.custom_attributes or {}).get('_source_abbr', 'RM'),
            material.material_type.lower(),
            material.name.lower(),
        ),
    )


def _get_material_catalog():
    materials_qs = Material.objects.all()
    if not materials_qs.exists() and (OrganicMaterial.objects.exists() or MetalMaterial.objects.exists()):
        return _sync_material_catalog()

    materials = []
    materials_to_update = []
    for material in materials_qs:
        custom_attributes = material.custom_attributes if isinstance(material.custom_attributes, dict) else {}
        if '_source_abbr' not in custom_attributes:
            custom_attributes['_source_abbr'] = 'RM'
            material.custom_attributes = custom_attributes
            materials_to_update.append(material)
        materials.append(material)

    if materials_to_update:
        Material.objects.bulk_update(materials_to_update, ['custom_attributes'])

    return sorted(
        materials,
        key=lambda material: (
            (material.custom_attributes or {}).get('_source_abbr', 'RM'),
            material.material_type.lower(),
            material.name.lower(),
        ),
    )


def _get_material_source_abbr(material):
    custom_attributes = material.custom_attributes if isinstance(material.custom_attributes, dict) else {}
    return custom_attributes.get('_source_abbr', 'RM')


def _build_material_option_html(materials, selected_id=None):
    options_html = '<option value="">Select a material...</option>'
    for material in materials:
        selected = ' selected' if selected_id == material.id else ''
        source_abbr = _get_material_source_abbr(material)
        favorite_key = '{}|{}|{}'.format(source_abbr, material.material_type, material.name)
        option_label = '{} / {} / {}'.format(source_abbr, material.material_type, material.name)
        options_html += '<option value="{}" data-favorite-key="{}" data-source-abbr="{}"{}>{}</option>'.format(
            material.id,
            favorite_key,
            source_abbr,
            selected,
            option_label,
        )
    return options_html


def _serialize_formulation_payload(formulation):
    if not formulation:
        return ''

    payload = {
        'description': formulation.description,
        'memo': formulation.memo,
        'ingredients': [
            {
                'material_id': ingredient.material_id,
                'ratio': ingredient.ratio_or_amount,
                'unit': ingredient.unit,
            }
            for ingredient in formulation.ingredients.all()
        ],
        'conditions': [
            {
                'key': key,
                'value': value,
                'type': 'number' if isinstance(value, (int, float)) else 'text',
            }
            for key, value in (formulation.conditions.items() if isinstance(formulation.conditions, dict) else [])
        ],
    }
    return json.dumps(payload)


def _get_formulation_export_queryset(formulation_ids):
    queryset = Formulation.objects.prefetch_related('ingredients__material').all().order_by('-created_at')
    if formulation_ids:
        queryset = queryset.filter(id__in=formulation_ids)
    return queryset


def _build_formulation_export_rows(formulations):
    condition_keys = sorted({
        key
        for formulation in formulations
        for key in ((formulation.conditions or {}).keys() if isinstance(formulation.conditions, dict) else [])
    })
    header = [
        'formulation_id',
        'name',
        'manufacture_date',
        'description',
        'memo',
        'ingredient_count',
        'ingredient_summary',
        'mm_ratio_percent',
        'estimated_cost_per_kg',
        'created_at',
        'updated_at',
    ] + ['condition__{}'.format(key) for key in condition_keys]
    rows = [header]
    for formulation in formulations:
        rows.append([
            formulation.id,
            formulation.name,
            formulation.manufacture_date,
            formulation.description,
            formulation.memo,
            formulation.ingredients.count(),
            '; '.join([
                '{} {}{}'.format(ingredient.material.name, ingredient.ratio_or_amount, (' ' + ingredient.unit) if ingredient.unit else '').strip()
                for ingredient in formulation.ingredients.all() if ingredient.material_id
            ]),
            formulation.mm_weight_ratio_percent,
            formulation.estimated_cost_per_kg,
            formulation.created_at.strftime('%Y-%m-%d %H:%M:%S'),
            formulation.updated_at.strftime('%Y-%m-%d %H:%M:%S'),
        ] + [
            (formulation.conditions or {}).get(key, '') if isinstance(formulation.conditions, dict) else ''
            for key in condition_keys
        ])
    return rows


def _build_formulation_ingredient_sheet(formulations):
    rows = [[
        'formulation_id', 'formulation_name', 'material_id', 'material_name',
        'material_type', 'source_abbr', 'ratio_or_amount', 'unit',
    ]]
    for formulation in formulations:
        for ingredient in formulation.ingredients.all():
            if not ingredient.material_id:
                continue
            custom_attributes = ingredient.material.custom_attributes if isinstance(ingredient.material.custom_attributes, dict) else {}
            rows.append([
                formulation.id,
                formulation.name,
                ingredient.material_id,
                ingredient.material.name,
                ingredient.material.material_type,
                custom_attributes.get('_source_abbr', 'RM'),
                ingredient.ratio_or_amount,
                ingredient.unit,
            ])
    return rows

@require_permission('formulations.view_formulation')
def formulation_list(request):
    page_size = 50 if request.GET.get('page_size') == '50' else 20
    query = request.GET.get('q', '').strip()
    formulations_queryset = Formulation.objects.prefetch_related('ingredients__material').all().order_by('-id')
    if query:
        formulations_queryset = formulations_queryset.filter(
            Q(name__icontains=query) |
            Q(description__icontains=query) |
            Q(memo__icontains=query) |
            Q(manufacture_date__icontains=query) |
            Q(ingredients__material__name__icontains=query) |
            Q(ingredients__material__material_type__icontains=query) |
            Q(conditions__icontains=query)
        ).distinct()
    
    # Extract unique condition keys
    condition_keys = set()
    for form in formulations_queryset:
        if isinstance(form.conditions, dict):
            condition_keys.update(form.conditions.keys())
    
    condition_keys = sorted(list(condition_keys))
    paginator = Paginator(formulations_queryset, page_size)
    page_obj = paginator.get_page(request.GET.get('page'))

    query_params = request.GET.copy()
    query_params.pop('page', None)
    page_query = '&' + query_params.urlencode() if query_params else ''
    
    return render(request, 'formulations/list.html', {
        'formulations': page_obj,
        'condition_keys': condition_keys,
        'page_obj': page_obj,
        'page_size': page_size,
        'page_query': page_query,
        'q': query,
    })

@require_permission('formulations.add_formulation')
def formulation_add(request):
    if request.method == 'POST':
        name = request.POST.get('name')
        try:
            manufacture_date = _normalize_short_date(request.POST.get('manufacture_date'))
        except ValueError as exc:
            messages.error(request, str(exc))
            manufacture_date = request.POST.get('manufacture_date', '')
            materials = _get_material_catalog()
            all_cond_keys = set()
            for form in Formulation.objects.all():
                if isinstance(form.conditions, dict):
                    all_cond_keys.update(form.conditions.keys())
            cond_fields = []
            for k in sorted(list(all_cond_keys)):
                cond_fields.append({'key': k, 'val': '', 'type': 'number'})
            return render(request, 'formulations/form.html', {
                'materials': materials,
                'material_options_html': _build_material_option_html(materials),
                'cond_fields': cond_fields,
                'manufacture_date': manufacture_date,
                'form_data': request.POST,
                'previous_formulation_json': _serialize_formulation_payload(
                    Formulation.objects.prefetch_related('ingredients').order_by('-created_at').first()
                ),
            })
        description = request.POST.get('description', '')
        
        # Handle dynamic conditions
        conditions_dict = {}
        cond_keys = request.POST.getlist('condition_keys[]')
        cond_values = request.POST.getlist('condition_values[]')
        for k, v in zip(cond_keys, cond_values):
            k_st = k.strip()
            v_st = v.strip()
            if k_st and v_st:
                try:
                    f_val = float(v_st)
                    conditions_dict[k_st] = int(f_val) if f_val.is_integer() else f_val
                except ValueError:
                    conditions_dict[k_st] = v_st
                
        memo = request.POST.get('memo', '')
        formulation = Formulation.objects.create(
            name=name,
            manufacture_date=manufacture_date,
            description=description,
            conditions=conditions_dict,
            memo=memo
        )
        
        # Handle hierarchical ingredients list
        material_ids = request.POST.getlist('materials[]')
        ratios = request.POST.getlist('ratios[]')
        
        for mat_id, ratio in zip(material_ids, ratios):
            if mat_id and ratio:
                FormulationIngredient.objects.create(
                    formulation=formulation,
                    material_id=mat_id,
                    ratio_or_amount=float(ratio),
                    unit='g'
                )
                
        messages.success(request, 'Formulation successfully created.')
        return redirect('formulations:list')
        
    materials = _get_material_catalog()
    
    # Get previously used condition keys for pre-population
    all_cond_keys = set()
    for form in Formulation.objects.all():
        if isinstance(form.conditions, dict):
            all_cond_keys.update(form.conditions.keys())
            
    cond_fields = []
    for k in sorted(list(all_cond_keys)):
        cond_fields.append({'key': k, 'val': '', 'type': 'number'})
    
    return render(request, 'formulations/form.html', {
        'materials': materials,
        'material_options_html': _build_material_option_html(materials),
        'cond_fields': cond_fields,
        'manufacture_date': '',
        'previous_formulation_json': _serialize_formulation_payload(
            Formulation.objects.prefetch_related('ingredients').order_by('-created_at').first()
        ),
    })

@require_permission('formulations.change_formulation')
def formulation_edit(request, pk):
    formulation = get_object_or_404(Formulation, pk=pk)
    next_url = _get_safe_next_url(request)

    if request.method == 'POST':
        formulation.name = request.POST.get('name')
        try:
            formulation.manufacture_date = _normalize_short_date(request.POST.get('manufacture_date'))
        except ValueError as exc:
            messages.error(request, str(exc))
            materials = _get_material_catalog()
            ingredients_data = []
            for ing in formulation.ingredients.all():
                ingredients_data.append({
                    'options_html': _build_material_option_html(materials, ing.material_id),
                    'ratio': ing.ratio_or_amount,
                    'unit': ing.unit,
                })
            all_cond_keys = set()
            for form in Formulation.objects.all():
                if isinstance(form.conditions, dict):
                    all_cond_keys.update(form.conditions.keys())
            cond_fields = []
            for k in sorted(list(all_cond_keys)):
                val = formulation.conditions.get(k, '') if isinstance(formulation.conditions, dict) else ''
                val_type = 'number' if isinstance(val, (int, float)) else 'text'
                cond_fields.append({'key': k, 'val': val, 'type': val_type})
            return render(request, 'formulations/form.html', {
                'formulation': formulation,
                'next_url': next_url,
                'materials': materials,
                'material_options_html': _build_material_option_html(materials),
                'cond_fields': cond_fields,
                'ingredients_data': ingredients_data,
                'previous_formulation_json': _serialize_formulation_payload(
                    Formulation.objects.prefetch_related('ingredients').exclude(pk=formulation.pk).order_by('-created_at').first()
                ),
            })
        formulation.description = request.POST.get('description', '')
        
        # Handle dynamic conditions
        conditions_dict = {}
        cond_keys = request.POST.getlist('condition_keys[]')
        cond_values = request.POST.getlist('condition_values[]')
        for k, v in zip(cond_keys, cond_values):
            k_st = k.strip()
            v_st = v.strip()
            if k_st and v_st:
                try:
                    f_val = float(v_st)
                    conditions_dict[k_st] = int(f_val) if f_val.is_integer() else f_val
                except ValueError:
                    conditions_dict[k_st] = v_st
        formulation.conditions = conditions_dict
        formulation.memo = request.POST.get('memo', '')
        
        formulation.save()
        
        # Recreate hierarchical ingredients list
        formulation.ingredients.all().delete()
        
        material_ids = request.POST.getlist('materials[]')
        ratios = request.POST.getlist('ratios[]')
        
        for mat_id, ratio in zip(material_ids, ratios):
            if mat_id and ratio:
                FormulationIngredient.objects.create(
                    formulation=formulation,
                    material_id=mat_id,
                    ratio_or_amount=float(ratio),
                    unit='g'
                )
                
        messages.success(request, 'Formulation successfully updated.')
        if next_url:
            return redirect(next_url)
        return redirect('formulations:list')
        
    materials = _get_material_catalog()
    
    # Build ingredients data with pre-rendered option HTML
    # to avoid using == in template (VSCode formatter strips spaces)
    ingredients_data = []
    for ing in formulation.ingredients.all():
        ingredients_data.append({
            'options_html': _build_material_option_html(materials, ing.material_id),
            'ratio': ing.ratio_or_amount,
            'unit': ing.unit,
        })
    
    # Get previously used condition keys for pre-population
    all_cond_keys = set()
    for form in Formulation.objects.all():
        if isinstance(form.conditions, dict):
            all_cond_keys.update(form.conditions.keys())
            
    cond_fields = []
    for k in sorted(list(all_cond_keys)):
        val = formulation.conditions.get(k, '') if isinstance(formulation.conditions, dict) else ''
        val_type = 'number' if isinstance(val, (int, float)) else 'text'
        cond_fields.append({'key': k, 'val': val, 'type': val_type})
    
    return render(request, 'formulations/form.html', {
        'formulation': formulation,
        'next_url': next_url,
        'materials': materials,
        'material_options_html': _build_material_option_html(materials),
        'cond_fields': cond_fields,
        'ingredients_data': ingredients_data,
        'previous_formulation_json': _serialize_formulation_payload(
            Formulation.objects.prefetch_related('ingredients').exclude(pk=formulation.pk).order_by('-created_at').first()
        ),
    })


@require_permission('formulations.delete_formulation')
def formulation_delete(request, pk):
    if request.method != 'POST':
        messages.error(request, 'Delete must be requested with POST.')
        return redirect('formulations:list')

    formulation = get_object_or_404(Formulation, pk=pk)
    formulation.delete()
    messages.success(request, 'Formulation deleted successfully.')
    return redirect('formulations:list')


@require_permission('formulations.view_formulation')
def formulation_export(request):
    formulation_ids = request.GET.getlist('formulation_ids')
    formulations = list(_get_formulation_export_queryset(formulation_ids))
    if not formulations:
        messages.warning(request, 'No formulations available for export.')
        return redirect('formulations:list')

    sheets = [
        ('Formulations', _build_formulation_export_rows(formulations)),
        ('Formulation_Ingredients', _build_formulation_ingredient_sheet(formulations)),
    ]
    filename = 'formulations_{}.xlsx'.format(timezone.now().strftime('%Y%m%d_%H%M%S'))
    response = HttpResponse(
        build_xlsx_bytes(sheets),
        content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
    )
    response['Content-Disposition'] = 'attachment; filename="{}"'.format(filename)
    return response
