from django.shortcuts import render, redirect, get_object_or_404
from django.contrib import messages
import json
from django.http import JsonResponse, HttpResponse
from django.utils.html import escape
from django.core.paginator import Paginator
from django.utils.http import url_has_allowed_host_and_scheme
from django.db.models import Q
from .models import OrganicMaterial, OMImage, OMRawData
from materials.models import SearchSlotConfig
from django.utils import timezone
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

@require_permission('om.view_organicmaterial')
def om_list(request):
    page_size = 50 if request.GET.get('page_size') == '50' else 20
    query = request.GET.get('q', '').strip()
    om_queryset = OrganicMaterial.objects.prefetch_related('images', 'raw_files').all().order_by('-id')
    if query:
        om_queryset = om_queryset.filter(
            Q(name__icontains=query) |
            Q(material_type__icontains=query) |
            Q(smiles__icontains=query) |
            Q(custom_attributes__icontains=query)
        ).distinct()
    
    custom_keys = set()
    for mat in om_queryset:
        normalized_attrs = _normalize_custom_attributes(mat.custom_attributes)
        mat.custom_attributes = normalized_attrs
        custom_keys.update(normalized_attrs.keys())
            
    config = SearchSlotConfig.objects.filter(category='om').first()
    _, custom_type_map = _collect_custom_key_types(om_queryset)
    existing_custom_type_map = {
        _normalize_batch_key(key): field_type
        for key, field_type in custom_type_map.items()
    }

    custom_keys = sorted(list(custom_keys))
    paginator = Paginator(om_queryset, page_size)
    page_obj = paginator.get_page(request.GET.get('page'))

    query_params = request.GET.copy()
    query_params.pop('page', None)
    page_query = '&' + query_params.urlencode() if query_params else ''

    return render(request, 'om/list.html', {
        'om': page_obj,
        'page_obj': page_obj,
        'page_size': page_size,
        'page_query': page_query,
        'q': query,
        'custom_keys': custom_keys,
        'slot_config': config,
        'existing_custom_type_map_json': json.dumps(existing_custom_type_map),
    })

def _normalize_batch_key(value):
    return (value or '').strip().lower().replace(' ', '_')

def _normalize_column_name(value):
    return (value or '').strip().lower()

def _normalize_custom_attributes(raw_attributes):
    normalized = {}
    if not isinstance(raw_attributes, dict):
        return normalized

    for key, value in raw_attributes.items():
        normalized_key = _normalize_column_name(key)
        if not normalized_key:
            continue
        normalized[normalized_key] = value
    return normalized


def _render_smiles_svg(smiles):
    normalized_smiles = (smiles or '').strip()
    if not normalized_smiles:
        raise ValueError('SMILES is required.')

    try:
        from rdkit import Chem
        from rdkit.Chem import rdDepictor
        from rdkit.Chem.Draw import rdMolDraw2D
    except ImportError as exc:
        raise RuntimeError('RDKit is not installed.') from exc

    molecule = Chem.MolFromSmiles(normalized_smiles)
    if molecule is None:
        raise ValueError('Invalid SMILES string.')

    rdDepictor.Compute2DCoords(molecule)
    drawer = rdMolDraw2D.MolDraw2DSVG(480, 320)
    options = drawer.drawOptions()
    options.padding = 0.08
    rdMolDraw2D.PrepareAndDrawMolecule(drawer, molecule)
    drawer.FinishDrawing()
    svg = drawer.GetDrawingText().replace('svg:', '')
    canonical_smiles = Chem.MolToSmiles(molecule)
    return canonical_smiles, svg

def _infer_field_type(value):
    return 'number' if isinstance(value, (int, float)) and value is not None else 'text'

def _collect_custom_key_types(queryset):
    all_keys = set()
    type_map = {}
    for material in queryset:
        for key, value in _normalize_custom_attributes(material.custom_attributes).items():
            all_keys.add(key)
            inferred_type = _infer_field_type(value)
            if inferred_type == 'number' or key not in type_map:
                type_map[key] = inferred_type
    return all_keys, type_map


def _merge_locked_column_types(config, column_types, existing_type_map):
    normalized_types = {}
    if isinstance(column_types, dict):
        for key, field_type in column_types.items():
            normalized_types[_normalize_batch_key(key)] = 'number' if field_type == 'number' else 'text'

    if config:
        for slot_name in [
            config.slot_1_name,
            config.slot_2_name,
            config.slot_3_name,
            config.slot_4_name,
            config.slot_5_name,
        ]:
            if slot_name:
                normalized_types[_normalize_batch_key(slot_name)] = 'number'

    for key, field_type in existing_type_map.items():
        normalized_types[_normalize_batch_key(key)] = 'number' if field_type == 'number' else 'text'

    return normalized_types

def _parse_slots(config, keys, values, types=None):
    slot_names = {}
    if config:
        if config.slot_1_name: slot_names[_normalize_column_name(config.slot_1_name)] = 'num_attr_1'
        if config.slot_2_name: slot_names[_normalize_column_name(config.slot_2_name)] = 'num_attr_2'
        if config.slot_3_name: slot_names[_normalize_column_name(config.slot_3_name)] = 'num_attr_3'
        if config.slot_4_name: slot_names[_normalize_column_name(config.slot_4_name)] = 'num_attr_4'
        if config.slot_5_name: slot_names[_normalize_column_name(config.slot_5_name)] = 'num_attr_5'

    custom_attrs = {}
    slot_values = {'num_attr_1': None, 'num_attr_2': None, 'num_attr_3': None, 'num_attr_4': None, 'num_attr_5': None}
    
    type_map = {}
    if types:
        if isinstance(types, dict):
            for key, field_type in types.items():
                type_map[_normalize_batch_key(key)] = 'number' if field_type == 'number' else 'text'
        else:
            for key, field_type in zip(keys, types):
                type_map[_normalize_batch_key(key)] = 'number' if field_type == 'number' else 'text'

    for k, v in zip(keys, values):
        val_str = str(v).strip()
        if k and k.strip() and val_str:
            normalized_key = _normalize_column_name(k)
            normalized_lookup = _normalize_batch_key(k)
            slot_field = slot_names.get(normalized_key)
            if slot_field:
                try:
                    slot_values[slot_field] = float(val_str)
                except (ValueError, TypeError):
                    continue
            else:
                if type_map.get(normalized_lookup) == 'number':
                    try:
                        custom_attrs[normalized_key] = float(val_str)
                    except (ValueError, TypeError):
                        continue
                else:
                    custom_attrs[normalized_key] = val_str
    
    return custom_attrs, slot_values


@require_permission('om.view_organicmaterial')
def om_smiles_preview(request):
    smiles = request.GET.get('smiles', '')
    try:
        canonical_smiles, svg = _render_smiles_svg(smiles)
    except ValueError as exc:
        return JsonResponse({'status': 'error', 'message': str(exc)}, status=400)
    except RuntimeError as exc:
        return JsonResponse({'status': 'error', 'message': str(exc)}, status=500)

    return JsonResponse({
        'status': 'success',
        'canonical_smiles': canonical_smiles,
        'svg': svg,
    })


@require_permission('om.view_organicmaterial')
def om_smiles_preview_by_material(request, pk):
    material = get_object_or_404(OrganicMaterial, pk=pk)
    try:
        canonical_smiles, svg = _render_smiles_svg(material.smiles)
    except ValueError as exc:
        return JsonResponse({'status': 'error', 'message': str(exc)}, status=400)
    except RuntimeError as exc:
        return JsonResponse({'status': 'error', 'message': str(exc)}, status=500)

    return JsonResponse({
        'status': 'success',
        'canonical_smiles': canonical_smiles,
        'svg': svg,
    })

@require_permission('om.add_organicmaterial')
def om_add(request):
    config = SearchSlotConfig.objects.filter(category='om').first()
    
    if request.method == 'POST':
        name = request.POST.get('name')
        material_type = request.POST.get('material_type')
        smiles = (request.POST.get('smiles') or '').strip()
        
        keys = request.POST.getlist('custom_keys[]')
        values = request.POST.getlist('custom_values[]')
        types = request.POST.getlist('custom_types[]')
        
        custom_attrs, slot_values = _parse_slots(config, keys, values, types)
        
        cost_per_kg = request.POST.get('cost_per_kg')
        is_commercial = request.POST.get('is_commercial') == 'on'
                
        om = OrganicMaterial.objects.create(
            name=name,
            material_type=material_type,
            smiles=smiles,
            cost_per_kg=float(cost_per_kg) if cost_per_kg else None,
            is_commercial=is_commercial,
            custom_attributes=custom_attrs,
            num_attr_1=slot_values['num_attr_1'],
            num_attr_2=slot_values['num_attr_2'],
            num_attr_3=slot_values['num_attr_3'],
            num_attr_4=slot_values['num_attr_4'],
            num_attr_5=slot_values['num_attr_5']
        )
        
        images = request.FILES.getlist('image_files')
        image_descs = request.POST.getlist('image_descs[]')
        for i, img in enumerate(images):
            desc = image_descs[i].strip() if i < len(image_descs) else ''
            OMImage.objects.create(om=om, image=img, description=desc)
            
        raw_files = request.FILES.getlist('raw_data_files')
        raw_data_descs = request.POST.getlist('raw_data_descs[]')
        for i, r_file in enumerate(raw_files):
            desc = raw_data_descs[i].strip() if i < len(raw_data_descs) else ''
            OMRawData.objects.create(om=om, file=r_file, description=desc)

        from formulations.views import _sync_material_catalog
        _sync_material_catalog()
        
        messages.success(request, 'OrganicMaterial successfully created with custom attributes and files.')
        return redirect('om:list')
        
    all_keys, custom_type_map = _collect_custom_key_types(OrganicMaterial.objects.all())
            
    if config:
        for s_name in [config.slot_1_name, config.slot_2_name, config.slot_3_name, config.slot_4_name, config.slot_5_name]:
            if s_name:
                all_keys.add(_normalize_column_name(s_name))
    slot_keys = {
        _normalize_column_name(config.slot_1_name) if config and config.slot_1_name else '',
        _normalize_column_name(config.slot_2_name) if config and config.slot_2_name else '',
        _normalize_column_name(config.slot_3_name) if config and config.slot_3_name else '',
        _normalize_column_name(config.slot_4_name) if config and config.slot_4_name else '',
        _normalize_column_name(config.slot_5_name) if config and config.slot_5_name else '',
    }
            
    custom_fields = []
    for k in sorted(list(all_keys)):
        custom_fields.append({
            'key': k,
            'val': '',
            'type': 'number' if k in slot_keys else custom_type_map.get(k, 'text')
        })
    
    existing_types = list(OrganicMaterial.objects.values_list('material_type', flat=True).distinct().order_by('material_type'))
    
    return render(request, 'om/form.html', {
        'custom_fields': custom_fields,
        'existing_types': existing_types
    })

@require_permission('om.change_organicmaterial')
def om_edit(request, pk):
    om = get_object_or_404(OrganicMaterial, pk=pk)
    config = SearchSlotConfig.objects.filter(category='om').first()
    next_url = _get_safe_next_url(request)

    if request.method == 'POST':
        om.name = request.POST.get('name')
        om.material_type = request.POST.get('material_type')
        om.smiles = (request.POST.get('smiles') or '').strip()
        
        keys = request.POST.getlist('custom_keys[]')
        values = request.POST.getlist('custom_values[]')
        types = request.POST.getlist('custom_types[]')
        
        custom_attrs, slot_values = _parse_slots(config, keys, values, types)
        om.custom_attributes = custom_attrs
        
        cost_per_kg = request.POST.get('cost_per_kg')
        om.cost_per_kg = float(cost_per_kg) if cost_per_kg else None
        om.is_commercial = request.POST.get('is_commercial') == 'on'
        
        om.num_attr_1 = slot_values['num_attr_1']
        om.num_attr_2 = slot_values['num_attr_2']
        om.num_attr_3 = slot_values['num_attr_3']
        om.num_attr_4 = slot_values['num_attr_4']
        om.num_attr_5 = slot_values['num_attr_5']
        
        om.save()

        existing_image_ids = request.POST.getlist('existing_image_ids[]')
        existing_image_descs = request.POST.getlist('existing_image_descs[]')
        for image_id, desc in zip(existing_image_ids, existing_image_descs):
            OMImage.objects.filter(id=image_id, om=om).update(description=(desc or '').strip())
        
        images_to_delete = request.POST.getlist('delete_image_ids[]')
        if images_to_delete:
            OMImage.objects.filter(id__in=images_to_delete, om=om).delete()
            
        raw_to_delete = request.POST.getlist('delete_raw_ids[]')
        if raw_to_delete:
            OMRawData.objects.filter(id__in=raw_to_delete, om=om).delete()
            
        images = request.FILES.getlist('image_files')
        image_descs = request.POST.getlist('image_descs[]')
        for i, img in enumerate(images):
            desc = image_descs[i].strip() if i < len(image_descs) else ''
            OMImage.objects.create(om=om, image=img, description=desc)
            
        raw_files = request.FILES.getlist('raw_data_files')
        raw_data_descs = request.POST.getlist('raw_data_descs[]')
        for i, r_file in enumerate(raw_files):
            desc = raw_data_descs[i].strip() if i < len(raw_data_descs) else ''
            OMRawData.objects.create(om=om, file=r_file, description=desc)

        from formulations.views import _sync_material_catalog
        _sync_material_catalog()
        
        messages.success(request, 'OrganicMaterial successfully updated.')
        if next_url:
            return redirect(next_url)
        return redirect('om:list')
        
    all_keys, custom_type_map = _collect_custom_key_types(OrganicMaterial.objects.all())
    normalized_custom_attrs = _normalize_custom_attributes(om.custom_attributes)
            
    slot_mapping = {}
    if config:
        if config.slot_1_name: 
            norm_name = _normalize_column_name(config.slot_1_name)
            all_keys.add(norm_name)
            slot_mapping[norm_name] = om.num_attr_1
        if config.slot_2_name: 
            norm_name = _normalize_column_name(config.slot_2_name)
            all_keys.add(norm_name)
            slot_mapping[norm_name] = om.num_attr_2
        if config.slot_3_name: 
            norm_name = _normalize_column_name(config.slot_3_name)
            all_keys.add(norm_name)
            slot_mapping[norm_name] = om.num_attr_3
        if config.slot_4_name: 
            norm_name = _normalize_column_name(config.slot_4_name)
            all_keys.add(norm_name)
            slot_mapping[norm_name] = om.num_attr_4
        if config.slot_5_name: 
            norm_name = _normalize_column_name(config.slot_5_name)
            all_keys.add(norm_name)
            slot_mapping[norm_name] = om.num_attr_5
            
    custom_fields = []
    for k in sorted(list(all_keys)):
        if k in slot_mapping and slot_mapping[k] is not None:
            val = slot_mapping[k]
            input_type = 'number'
        else:
            val = normalized_custom_attrs.get(k, '')
            input_type = _infer_field_type(val) if val != '' else custom_type_map.get(k, 'text')
        custom_fields.append({'key': k, 'val': val, 'type': input_type})
    
    existing_types = list(OrganicMaterial.objects.values_list('material_type', flat=True).distinct().order_by('material_type'))
    
    existing_images_html = ''
    for i, img in enumerate(om.images.all()):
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
            '<label style="color: #EF4444; font-size: 0.875rem; display: flex; align-items: center; gap: 4px; cursor: pointer;">'
            '<input type="checkbox" name="delete_image_ids[]" value="{}"> Delete'
            '</label></div>'
        ).format(img.image.url, i + 1, img.id, escape(img.description or ''), img.id)
    
    existing_raw_html = ''
    for rf in om.raw_files.all():
        existing_raw_html += (
            '<div style="display: flex; gap: 12px; align-items: center; padding: 8px; '
            'border: 1px solid var(--border-color); border-radius: 6px; background-color: white;">'
            '<i class="fas fa-file-csv" style="color: #10B981; font-size: 1.5rem;"></i>'
            '<span style="flex: 1; font-size: 0.875rem; color: var(--text-main);">{}</span>'
            '<label style="color: #EF4444; font-size: 0.875rem; display: flex; align-items: center; gap: 4px; cursor: pointer;">'
            '<input type="checkbox" name="delete_raw_ids[]" value="{}"> Delete'
            '</label></div>'
        ).format(rf.file.name, rf.id)
            
    return render(request, 'om/form.html', {
        'om': om,
        'next_url': next_url,
        'custom_fields': custom_fields,
        'existing_types': existing_types,
        'existing_images_html': existing_images_html,
        'existing_raw_html': existing_raw_html
    })

@require_permission('om.add_organicmaterial')
def om_batch_import(request):
    if request.method == 'POST':
        try:
            data = json.loads(request.body)
            materials_data = data.get('materials', [])
            config = SearchSlotConfig.objects.filter(category='om').first()
            _, existing_type_map = _collect_custom_key_types(OrganicMaterial.objects.all())
            column_types = _merge_locked_column_types(config, data.get('column_types', {}), existing_type_map)
            
            created_count = 0
            for item in materials_data:
                name = item.get('name')
                mtype = item.get('material_type', 'Uncategorized')
                cost_per_kg = item.get('cost_per_kg')
                raw_custom_attrs = item.get('custom_attributes', {})
                
                keys = list(raw_custom_attrs.keys())
                values = list(raw_custom_attrs.values())
                
                custom_attrs, slot_values = _parse_slots(config, keys, values, column_types)
                
                parsed_cost = None
                if cost_per_kg not in (None, ''):
                    try:
                        parsed_cost = float(cost_per_kg)
                    except (TypeError, ValueError):
                        parsed_cost = None

                if name:
                    OrganicMaterial.objects.create(
                name=name,
                material_type=mtype,
                smiles=(item.get('smiles') or '').strip(),
                cost_per_kg=parsed_cost,
                custom_attributes=custom_attrs,
                        num_attr_1=slot_values['num_attr_1'],
                        num_attr_2=slot_values['num_attr_2'],
                        num_attr_3=slot_values['num_attr_3'],
                        num_attr_4=slot_values['num_attr_4'],
                        num_attr_5=slot_values['num_attr_5']
                    )
                    created_count += 1

            from formulations.views import _sync_material_catalog
            _sync_material_catalog()
            
            return JsonResponse({'status': 'success', 'created_count': created_count})
        except Exception as e:
            return JsonResponse({'status': 'error', 'message': str(e)}, status=400)
    return JsonResponse({'status': 'error', 'message': 'Invalid request method.'}, status=405)

@require_permission('om.delete_organicmaterial')
def om_batch_delete(request):
    if request.method == 'POST':
        try:
            data = json.loads(request.body)
            mat_ids = data.get('mat_ids', [])
            if not mat_ids:
                return JsonResponse({'status': 'error', 'message': 'No IDs provided.'}, status=400)
            
            deleted_count, _ = OrganicMaterial.objects.filter(id__in=mat_ids).delete()
            from formulations.views import _sync_material_catalog
            _sync_material_catalog()
            return JsonResponse({'status': 'success', 'deleted_count': deleted_count})
        except Exception as e:
            return JsonResponse({'status': 'error', 'message': str(e)}, status=400)
    return JsonResponse({'status': 'error', 'message': 'Invalid request method.'}, status=405)


@require_permission('om.delete_organicmaterial')
def om_delete(request, pk):
    if request.method != 'POST':
        messages.error(request, 'Delete must be requested with POST.')
        return redirect('om:list')

    om = get_object_or_404(OrganicMaterial, pk=pk)
    om.delete()
    from formulations.views import _sync_material_catalog
    _sync_material_catalog()
    messages.success(request, 'Organic material deleted successfully.')
    return redirect('om:list')


@require_permission('om.view_organicmaterial')
def om_export(request):
    mat_ids = request.GET.getlist('mat_ids')
    queryset = OrganicMaterial.objects.prefetch_related('images', 'raw_files').all().order_by('-created_at')
    if mat_ids:
        queryset = queryset.filter(id__in=mat_ids)
    materials = list(queryset)
    if not materials:
        messages.warning(request, 'No organic materials available for export.')
        return redirect('om:list')

    custom_keys = sorted({
        key
        for material in materials
        for key in _normalize_custom_attributes(material.custom_attributes).keys()
    })
    rows = [[
        'id', 'name', 'material_type', 'smiles', 'cost_per_kg', 'is_commercial',
        'created_at', 'updated_at', 'image_count', 'raw_file_count',
    ] + ['custom__{}'.format(key) for key in custom_keys]]
    for material in materials:
        normalized_attrs = _normalize_custom_attributes(material.custom_attributes)
        rows.append([
            material.id,
            material.name,
            material.material_type,
            material.smiles,
            material.cost_per_kg,
            material.is_commercial,
            material.created_at.strftime('%Y-%m-%d %H:%M:%S'),
            material.updated_at.strftime('%Y-%m-%d %H:%M:%S'),
            material.images.count(),
            material.raw_files.count(),
        ] + [
            normalized_attrs.get(key, '')
            for key in custom_keys
        ])

    filename = 'organic_materials_{}.xlsx'.format(timezone.now().strftime('%Y%m%d_%H%M%S'))
    response = HttpResponse(
        build_xlsx_bytes([('Organic_Materials', rows)]),
        content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
    )
    response['Content-Disposition'] = 'attachment; filename="{}"'.format(filename)
    return response
