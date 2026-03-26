import json
import os

import cv2
import numpy as np


def _odd_kernel_size(value):
    size = int(value or 0)
    if size <= 1:
        return 0
    return size if size % 2 == 1 else size + 1


def analyze_porosity(
    image_path,
    output_path=None,
    threshold_value=None,
    blur_kernel_size=5,
    min_pore_area=20,
    morph_kernel_size=3,
    roi=None,
    return_overlay_bytes=False,
):
    image = cv2.imread(image_path, cv2.IMREAD_GRAYSCALE)
    if image is None:
        raise ValueError('Failed to load image: {}'.format(image_path))

    roi_bounds = None
    if roi:
        x = max(int(roi.get('x', 0) or 0), 0)
        y = max(int(roi.get('y', 0) or 0), 0)
        width = max(int(roi.get('width', 0) or 0), 0)
        height = max(int(roi.get('height', 0) or 0), 0)
        if width > 0 and height > 0:
            x2 = min(x + width, image.shape[1])
            y2 = min(y + height, image.shape[0])
            if x < x2 and y < y2:
                roi_bounds = {'x': x, 'y': y, 'width': x2 - x, 'height': y2 - y}
                image = image[y:y2, x:x2]

    processed = image.copy()
    blur_size = _odd_kernel_size(blur_kernel_size)
    if blur_size:
        processed = cv2.GaussianBlur(processed, (blur_size, blur_size), 0)

    if threshold_value in (None, ''):
        applied_threshold_value, binary = cv2.threshold(
            processed,
            0,
            255,
            cv2.THRESH_BINARY_INV + cv2.THRESH_OTSU,
        )
        threshold_mode = 'auto'
    else:
        applied_threshold_value = float(threshold_value)
        _, binary = cv2.threshold(
            processed,
            applied_threshold_value,
            255,
            cv2.THRESH_BINARY_INV,
        )
        threshold_mode = 'manual'

    morph_size = _odd_kernel_size(morph_kernel_size)
    if morph_size:
        kernel = np.ones((morph_size, morph_size), dtype=np.uint8)
        binary = cv2.morphologyEx(binary, cv2.MORPH_OPEN, kernel)
        binary = cv2.morphologyEx(binary, cv2.MORPH_CLOSE, kernel)

    pore_mask = binary > 0
    if min_pore_area and min_pore_area > 1:
        num_labels, labels, stats, _ = cv2.connectedComponentsWithStats(binary.astype(np.uint8), connectivity=8)
        filtered_mask = np.zeros_like(binary, dtype=np.uint8)
        for label_index in range(1, num_labels):
            area = int(stats[label_index, cv2.CC_STAT_AREA])
            if area >= int(min_pore_area):
                filtered_mask[labels == label_index] = 255
        pore_mask = filtered_mask > 0
        binary = filtered_mask
        num_labels, labels, stats, _ = cv2.connectedComponentsWithStats(binary.astype(np.uint8), connectivity=8)
    else:
        num_labels, labels, stats, _ = cv2.connectedComponentsWithStats(binary.astype(np.uint8), connectivity=8)

    pore_areas = []
    for label_index in range(1, num_labels):
        area = int(stats[label_index, cv2.CC_STAT_AREA])
        if area > 0:
            pore_areas.append(area)

    total_pixels = int(image.shape[0] * image.shape[1])
    pore_pixels = int(np.count_nonzero(pore_mask))
    porosity_fraction = (float(pore_pixels) / float(total_pixels)) if total_pixels else 0.0
    equivalent_diameters = [
        float(np.sqrt((4.0 * area) / np.pi))
        for area in pore_areas
    ]

    result = {
        'image_path': image_path,
        'threshold_mode': threshold_mode,
        'threshold_value': float(applied_threshold_value),
        'total_pixels': total_pixels,
        'pore_pixels': pore_pixels,
        'porosity_fraction': porosity_fraction,
        'porosity_percent': porosity_fraction * 100.0,
        'pore_count': len(pore_areas),
        'mean_pore_area_px': float(np.mean(pore_areas)) if pore_areas else 0.0,
        'median_pore_area_px': float(np.median(pore_areas)) if pore_areas else 0.0,
        'max_pore_area_px': float(np.max(pore_areas)) if pore_areas else 0.0,
        'mean_equivalent_diameter_px': float(np.mean(equivalent_diameters)) if equivalent_diameters else 0.0,
        'analysis_params': {
            'blur_kernel_size': blur_size,
            'min_pore_area': int(min_pore_area),
            'morph_kernel_size': morph_size,
        },
        'roi': roi_bounds,
    }

    color_image = None
    if output_path or return_overlay_bytes:
        color_image = cv2.cvtColor(image, cv2.COLOR_GRAY2BGR)
        contours, _ = cv2.findContours(binary, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
        cv2.drawContours(color_image, contours, -1, (0, 0, 255), 1)
        overlay_text = 'Porosity: {:.2f}% | Pores: {}'.format(
            result['porosity_percent'],
            result['pore_count'],
        )
        cv2.putText(
            color_image,
            overlay_text,
            (10, 24),
            cv2.FONT_HERSHEY_SIMPLEX,
            0.6,
            (0, 255, 0),
            2,
            cv2.LINE_AA,
        )

    if output_path and color_image is not None:
        output_dir = os.path.dirname(output_path)
        if output_dir:
            os.makedirs(output_dir, exist_ok=True)
        cv2.imwrite(output_path, color_image)
        result['overlay_path'] = output_path

    if return_overlay_bytes and color_image is not None:
        success, encoded = cv2.imencode('.png', color_image)
        if not success:
            raise ValueError('Failed to encode overlay image.')
        result['overlay_bytes'] = encoded.tobytes()

    return result


def analysis_to_json(result):
    return json.dumps(result, ensure_ascii=False, indent=2)
