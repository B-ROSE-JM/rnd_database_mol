# OM/MM/Formulation/Experiment 안정적 적재 가이드

이 문서는 현재 Django 프로젝트 모델(`OM`, `MM`, `Formulation`, `Experiment`) 기준으로
데이터를 안정적으로 넣는 방법을 정리한다.

## 0) 공통 원칙

- 항상 `transaction.atomic()`으로 묶어서 부분 반영을 방지한다.
- 헤더는 사전 정규화한다: 소문자 + 공백을 `_`로 변환.
- `NaN`/`None`/빈 문자열을 명확히 구분한다.
- 날짜(`manufacture_date`, `evaluation_date`)는 `YYMMDD` 또는 `YY-MM-DD`만 허용하고, 빈값은 현재일자로 채운다.
- 숫자 컬럼은 `float` 파싱 실패 시 `None` 처리하고 로그를 남긴다.
- Batch Import 타입 규칙:
  - 기존에 생성된 열 타입은 고정(이미 코드 반영됨)
  - 새 열만 타입 추론 또는 지정 허용

---

## 1) DataFrame에서 안정적으로 넣는 코드 가이드

아래 코드는 `manage.py shell` 또는 별도 스크립트에서 바로 사용할 수 있는 형태다.

```python
import re
from datetime import datetime
from typing import Dict, Any, Iterable, Tuple

import pandas as pd
from django.db import transaction

from om.models import OrganicMaterial
from mm.models import MetalMaterial
from formulations.models import Formulation, FormulationIngredient
from experiments.models import Experiment
from materials.models import Material
from formulations.views import _sync_material_catalog


def norm_col(name: str) -> str:
    return re.sub(r"_+", "_", str(name).strip().lower().replace(" ", "_"))


def to_none(v):
    if v is None:
        return None
    if isinstance(v, float) and pd.isna(v):
        return None
    s = str(v).strip()
    return None if s == "" else s


def to_float(v):
    s = to_none(v)
    if s is None:
        return None
    try:
        return float(str(s).replace(",", ""))
    except Exception:
        return None


def norm_date_yy_mm_dd(v):
    s = to_none(v)
    if s is None:
        return datetime.now().strftime("%y-%m-%d")
    s = str(s).strip()
    if re.fullmatch(r"\d{6}", s):
        return f"{s[0:2]}-{s[2:4]}-{s[4:6]}"
    if re.fullmatch(r"\d{2}-\d{2}-\d{2}", s):
        return s
    raise ValueError(f"invalid date format: {v}")


def split_fixed_and_custom(row: Dict[str, Any], fixed_cols: Iterable[str]) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    fixed = {}
    custom = {}
    fixed_set = {norm_col(c) for c in fixed_cols}
    for k, v in row.items():
        nk = norm_col(k)
        if nk in fixed_set:
            fixed[nk] = v
        else:
            custom[k.strip().title()] = v
    return fixed, custom


@transaction.atomic
def import_om_from_df(df: pd.DataFrame):
    fixed_cols = ["name", "material_type", "smiles", "cost_per_kg", "is_commercial"]
    for _, r in df.iterrows():
        row = {c: r[c] for c in df.columns}
        fixed, custom = split_fixed_and_custom(row, fixed_cols)

        name = to_none(fixed.get("name"))
        if not name:
            continue

        payload = {
            "name": name,
            "material_type": to_none(fixed.get("material_type")) or "Uncategorized",
            "smiles": to_none(fixed.get("smiles")) or "",
            "cost_per_kg": to_float(fixed.get("cost_per_kg")),
            "is_commercial": str(to_none(fixed.get("is_commercial"))).lower() in ("1", "true", "yes", "y", "on"),
            "custom_attributes": {k: to_none(v) for k, v in custom.items() if to_none(v) is not None},
        }
        OrganicMaterial.objects.create(**payload)

    _sync_material_catalog()


@transaction.atomic
def import_mm_from_df(df: pd.DataFrame):
    fixed_cols = ["name", "material_type", "cost_per_kg", "is_commercial"]
    for _, r in df.iterrows():
        row = {c: r[c] for c in df.columns}
        fixed, custom = split_fixed_and_custom(row, fixed_cols)

        name = to_none(fixed.get("name"))
        if not name:
            continue

        payload = {
            "name": name,
            "material_type": to_none(fixed.get("material_type")) or "Uncategorized",
            "cost_per_kg": to_float(fixed.get("cost_per_kg")),
            "is_commercial": str(to_none(fixed.get("is_commercial"))).lower() in ("1", "true", "yes", "y", "on"),
            "custom_attributes": {k: to_none(v) for k, v in custom.items() if to_none(v) is not None},
        }
        MetalMaterial.objects.create(**payload)

    _sync_material_catalog()


@transaction.atomic
def import_formulation_from_df(df_header: pd.DataFrame, df_ingredients: pd.DataFrame):
    """
    df_header 필수 컬럼 예:
      - formulation_key (고유키)
      - name
      - manufacture_date
      - description
      - memo

    df_ingredients 필수 컬럼 예:
      - formulation_key
      - material_name
      - ratio_or_amount
      - unit
    """
    key_to_formulation = {}

    for _, r in df_header.iterrows():
        key = to_none(r.get("formulation_key"))
        name = to_none(r.get("name"))
        if not key or not name:
            continue

        f = Formulation.objects.create(
            name=name,
            manufacture_date=norm_date_yy_mm_dd(r.get("manufacture_date")),
            description=to_none(r.get("description")) or "",
            memo=to_none(r.get("memo")) or "",
            conditions={},  # 필요 시 별도 규칙으로 매핑
        )
        key_to_formulation[key] = f

    for _, r in df_ingredients.iterrows():
        key = to_none(r.get("formulation_key"))
        mat_name = to_none(r.get("material_name"))
        amt = to_float(r.get("ratio_or_amount"))
        if not key or not mat_name or amt is None:
            continue
        f = key_to_formulation.get(key)
        if not f:
            continue
        mat = Material.objects.filter(name=mat_name).first()
        if not mat:
            continue
        FormulationIngredient.objects.create(
            formulation=f,
            material=mat,
            ratio_or_amount=amt,
            unit="g",  # 현재 정책: g 고정
        )


@transaction.atomic
def import_experiment_from_df(df: pd.DataFrame):
    """
    권장 필수 컬럼:
      - formulation_name (또는 formulation_id)
      - test_type
      - evaluation_date
      - memo
    """
    for _, r in df.iterrows():
        formulation_id = to_none(r.get("formulation_id"))
        formulation_name = to_none(r.get("formulation_name"))
        test_type = to_none(r.get("test_type"))
        if not test_type:
            continue

        if formulation_id:
            f = Formulation.objects.filter(id=int(formulation_id)).first()
        else:
            f = Formulation.objects.filter(name=formulation_name).first()
        if not f:
            continue

        Experiment.objects.create(
            formulation=f,
            test_type=test_type,
            evaluation_date=norm_date_yy_mm_dd(r.get("evaluation_date")),
            memo=to_none(r.get("memo")) or "",
            conditions={},
            results={},
        )
```

---

## 2) Excel 파일에서 안정적으로 넣는 코드 가이드

권장 방식은 **멀티시트 템플릿**이다.

- `OM`
- `MM`
- `FORMULATION_HEADER`
- `FORMULATION_INGREDIENTS`
- `EXPERIMENT`

```python
import pandas as pd
from django.db import transaction

# 위 1)에서 정의한 함수 import 가정
# from your_import_module import (
#     import_om_from_df, import_mm_from_df,
#     import_formulation_from_df, import_experiment_from_df
# )


def read_sheet(path, sheet_name):
    df = pd.read_excel(path, sheet_name=sheet_name, dtype=object)
    df.columns = [str(c).strip() for c in df.columns]
    return df


@transaction.atomic
def import_all_from_excel(path: str):
    om_df = read_sheet(path, "OM")
    mm_df = read_sheet(path, "MM")
    f_h_df = read_sheet(path, "FORMULATION_HEADER")
    f_i_df = read_sheet(path, "FORMULATION_INGREDIENTS")
    exp_df = read_sheet(path, "EXPERIMENT")

    import_om_from_df(om_df)
    import_mm_from_df(mm_df)
    import_formulation_from_df(f_h_df, f_i_df)
    import_experiment_from_df(exp_df)
```

### Excel 템플릿 필수 권장 컬럼

- `OM`: `name`, `material_type`, `smiles`, `cost_per_kg`, `is_commercial`, ...
- `MM`: `name`, `material_type`, `cost_per_kg`, `is_commercial`, ...
- `FORMULATION_HEADER`: `formulation_key`, `name`, `manufacture_date`, `description`, `memo`
- `FORMULATION_INGREDIENTS`: `formulation_key`, `material_name`, `ratio_or_amount`, `unit`
- `EXPERIMENT`: `formulation_id` 또는 `formulation_name`, `test_type`, `evaluation_date`, `memo`

---

## 3) 실패를 줄이는 체크리스트

- 시트명 고정(`OM`, `MM`, `FORMULATION_HEADER`, `FORMULATION_INGREDIENTS`, `EXPERIMENT`)
- 숫자 컬럼은 엑셀에서 문자열 혼입 금지
- `name`, `test_type` 등 필수값 누락행은 import 대상에서 제외
- `formulation_name` 매칭 충돌 방지를 위해 가능하면 `formulation_id` 사용
- 대량 적재 전 `dry-run` 모드(행별 오류 수집만, DB 미반영) 구현 권장

---

## 4) 운영 팁

- 대량 적재는 웹 Batch Import보다 **관리 커맨드/스크립트**가 안정적이다.
- 파일/이미지까지 포함하려면 2단계로 분리:
  1) 본문 데이터(OM/MM/Formulation/Experiment) 적재
  2) 이미지/첨부파일은 경로 기반 별도 적재
- 적재 후 최소 검증 쿼리:
  - 총 건수
  - 필수 필드 누락 건수
  - 날짜 형식 오류 건수
  - Formulation-Ingredient 연결 누락 건수

