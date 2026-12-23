import json
import re
from pathlib import Path
from google.cloud import storage

SECTION_PAT = re.compile(r"{{#(\w+)}}(.*?){{/\1}}", re.DOTALL)
TOKEN_PAT = re.compile(r"{{\s*([\w\.]+)\s*}}")

def _read_text(path):
    p = str(path)
    if p.startswith("gs://"):
        # parse gs://bucket/path/to/blob
        _, rest = p.split("gs://", 1)
        bucket_name, blob_path = rest.split("/", 1)
        client = storage.Client()
        bucket = client.bucket(bucket_name)
        blob = bucket.blob(blob_path)
        return blob.download_as_bytes().decode("utf-8")
    else:
        return Path(p).read_text(encoding="utf-8")

def render(template_path: Path, data_path: Path, out_path: Path):
    template = _read_text(template_path)
    data = json.loads(_read_text(data_path))
    data = aplicar_estado_alertas(data)
    html = render_template(template, data)
    if str(out_path).startswith("gs://"):
        # upload to GCS
        _, rest = str(out_path).split("gs://", 1)
        bucket_name, blob_path = rest.split("/", 1)
        client = storage.Client()
        bucket = client.bucket(bucket_name)
        blob = bucket.blob(blob_path)
        blob.upload_from_string(html.encode("utf-8"), content_type="text/html")
    else:
        out_path.write_text(html, encoding="utf-8")
    return out_path

MENSAJE_SIN_ALERTAS = "Para el periodo {periodo} no se detectaron alertas de expansión urbana en Bogotá."
DETALLE_SIN_ALERTAS = (
    "La metodología no identificó nuevas áreas construidas frente al mes anterior; "
    "por esta razón el reporte no incluye tabla por UPL, mapa ni archivos descargables."
)


def _to_float(value):
    try:
        return float(value)
    except (TypeError, ValueError):
        return 0.0


def aplicar_estado_alertas(data: dict) -> dict:
    """Decide si el reporte muestra el contenido o solo el recuadro de 'sin alertas'.

    Igual que en el reporte de GFW: si no hay UPLs con nueva área construida
    (TOP_UPLS vacío o con total en cero), se oculta tabla, mapa y descargas y se
    muestra un recuadro rojo con el mensaje del periodo.
    """
    data = dict(data)
    top_upls = data.get("TOP_UPLS") if isinstance(data.get("TOP_UPLS"), list) else []
    total_ha = sum(_to_float(row.get("TOTAL_HA")) for row in top_upls)

    if data.get("SIN_DETECCIONES") or total_ha == 0:
        periodo = data.get("FECHA_REPORTE", "seleccionado")
        data["TOP_UPLS"] = []
        data["MOSTRAR_SOLO_MENSAJE_SIN_ALERTAS"] = [{
            "MENSAJE_ALERTAS": data.get("MENSAJE_ALERTAS") or MENSAJE_SIN_ALERTAS.format(periodo=periodo),
            "MENSAJE_DETALLE": data.get("MENSAJE_DETALLE") or DETALLE_SIN_ALERTAS,
        }]
        data["MOSTRAR_CONTENIDO_ALERTAS"] = []
    else:
        data["MOSTRAR_SOLO_MENSAJE_SIN_ALERTAS"] = []
        data["MOSTRAR_CONTENIDO_ALERTAS"] = [{}]
    return data


def render_template(tpl: str, root: dict) -> str:
    def _render_block(block: str, ctx: dict) -> str:
        def _section(m):
            key, inner = m.group(1), m.group(2)
            arr = ctx.get(key, [])
            if not isinstance(arr, list):
                return ""
            return "".join(_render_block(inner, {**ctx, **item}) for item in arr)

        out = SECTION_PAT.sub(_section, block)
        def _token(m):
            k = m.group(1)
            return str(ctx.get(k, root.get(k, "")))
        return TOKEN_PAT.sub(_token, out)
    return _render_block(tpl, root)
