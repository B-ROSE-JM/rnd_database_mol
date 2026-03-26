from io import BytesIO
from zipfile import ZipFile, ZIP_DEFLATED
from xml.sax.saxutils import escape


def _xlsx_column_name(index):
    result = ''
    current = index + 1
    while current:
        current, remainder = divmod(current - 1, 26)
        result = chr(65 + remainder) + result
    return result


def build_xlsx_bytes(sheets):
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

    workbook_sheets = []
    worksheet_xml_map = {}
    workbook_relationships = []
    content_type_overrides = []

    for index, (sheet_name, rows) in enumerate(sheets, start=1):
        safe_sheet_name = str(sheet_name or 'Sheet{}'.format(index))[:31]
        workbook_sheets.append(
            '<sheet name="{}" sheetId="{}" r:id="rId{}"/>'.format(
                escape(safe_sheet_name),
                index,
                index,
            )
        )
        workbook_relationships.append(
            '<Relationship Id="rId{}" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet{}.xml"/>'.format(
                index,
                index,
            )
        )
        content_type_overrides.append(
            '<Override PartName="/xl/worksheets/sheet{}.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'.format(
                index
            )
        )

        sheet_rows = []
        for row_index, row in enumerate(rows, start=1):
            cells = ''.join([
                cell_xml(row_index, column_index, value)
                for column_index, value in enumerate(row)
            ])
            sheet_rows.append('<row r="{}">{}</row>'.format(row_index, cells))

        worksheet_xml_map['xl/worksheets/sheet{}.xml'.format(index)] = (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
            'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
            '<sheetData>{}</sheetData>'
            '</worksheet>'
        ).format(''.join(sheet_rows))

    workbook_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
        'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
        '<sheets>{}</sheets>'
        '</workbook>'
    ).format(''.join(workbook_sheets))

    workbook_rels_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '{}'
        '<Relationship Id="rIdStyles" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles" Target="styles.xml"/>'
        '</Relationships>'
    ).format(''.join(workbook_relationships))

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
        '<fills count="2"><fill><patternFill patternType="none"/></fill><fill><patternFill patternType="gray125"/></fill></fills>'
        '<borders count="1"><border><left/><right/><top/><bottom/><diagonal/></border></borders>'
        '<cellStyleXfs count="1"><xf numFmtId="0" fontId="0" fillId="0" borderId="0"/></cellStyleXfs>'
        '<cellXfs count="1"><xf numFmtId="0" fontId="0" fillId="0" borderId="0" xfId="0"/></cellXfs>'
        '<cellStyles count="1"><cellStyle name="Normal" xfId="0" builtinId="0"/></cellStyles>'
        '</styleSheet>'
    )

    content_types_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
        '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
        '<Default Extension="xml" ContentType="application/xml"/>'
        '<Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>'
        '<Override PartName="/xl/styles.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.styles+xml"/>'
        '{}'
        '</Types>'
    ).format(''.join(content_type_overrides))

    output = BytesIO()
    with ZipFile(output, 'w', ZIP_DEFLATED) as workbook_zip:
        workbook_zip.writestr('[Content_Types].xml', content_types_xml)
        workbook_zip.writestr('_rels/.rels', root_rels_xml)
        workbook_zip.writestr('xl/workbook.xml', workbook_xml)
        workbook_zip.writestr('xl/_rels/workbook.xml.rels', workbook_rels_xml)
        workbook_zip.writestr('xl/styles.xml', styles_xml)
        for path, content in worksheet_xml_map.items():
            workbook_zip.writestr(path, content)
    return output.getvalue()
