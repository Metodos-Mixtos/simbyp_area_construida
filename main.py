#!/usr/bin/env python3
import argparse
from datetime import datetime, date
import locale
import sys
import os
import json
import logging
from google.cloud import storage
import warnings
import dotenv

# Load environment variables FIRST, before any other imports that depend on them
dotenv.load_dotenv()

# Set GOOGLE_APPLICATION_CREDENTIALS if specified in .env
credentials_path = os.getenv("GOOGLE_APPLICATION_CREDENTIALS")
if credentials_path:
    os.environ["GOOGLE_APPLICATION_CREDENTIALS"] = credentials_path
    # Verify the credentials file exists
    if os.path.exists(credentials_path):
        print(f"✓ Archivo de credenciales encontrado: {credentials_path}")
    else:
        print(f"✗ ADVERTENCIA: Archivo de credenciales no encontrado: {credentials_path}")
        print(f"  Por favor verifica la ruta en tu archivo .env")
        sys.exit(1)

from src.config import AOI_PATH, SAC_PATH, RESERVA_PATH, EEP_PATH, UPL_PATH, HEADER_IMG1_PATH, HEADER_IMG2_PATH, FOOTER_IMG_PATH, GOOGLE_CLOUD_PROJECT, BASE_PATH, GCS_OUTPUT_BUCKET, GCS_OUTPUT_PREFIX, NDVI_THRESHOLD, SENTINELHUB_CLIENT_ID, SENTINELHUB_CLIENT_SECRET, BUFFER_CONSTRUCCIONES_METROS, SENTINEL1_RESOLUTION, SENTINEL1_LOOKBACK_DAYS
from src.aux_utils import authenticate_gee, load_geometry, set_dates, cleanup_temp_data
from src.stats_utils import calculate_expansion_areas, create_intersections
from src.pipeline_utils import prepare_folders, build_report, initialize_sentinel_hub_config, process_new_constructions
from src.maps_utils import generate_maps, get_map_url
from src.database_config import get_database_url
from src.report_logger import ReportLogger

# Suppress warnings
warnings.filterwarnings("ignore", message="urllib3 v2 only supports OpenSSL 1.1.1+")
warnings.filterwarnings("ignore", message="pkg_resources is deprecated as an API")

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s - %(message)s")
logger = logging.getLogger(__name__)

# === Configurar idioma español para nombres de meses ===
try:
    locale.setlocale(locale.LC_TIME, "es_ES.UTF-8")
except:
    locale.setlocale(locale.LC_TIME, "es_CO.UTF-8")


def main(anio: int, mes: int):
    # Check required environment variables
    if not GOOGLE_CLOUD_PROJECT:
        raise ValueError("GOOGLE_CLOUD_PROJECT environment variable is not set. Please add it to your .env file.")

    db_logging_enabled = True
    try:
        _ = get_database_url()
        logger.info("Database connection parameters validated")
    except ValueError as exc:
        db_logging_enabled = False
        logger.warning("Database not configured: %s", exc)
        logger.warning("Reports will be generated and uploaded, but they will not be logged in reports_sent.")
    
    month_str = datetime(anio, mes, 1).strftime("%B").capitalize()
    # Handle January wraparound to previous year's December
    if mes == 1:
        previous_month_str = datetime(anio - 1, 12, 1).strftime("%B").capitalize()
    else:
        previous_month_str = datetime(anio, mes - 1, 1).strftime("%B").capitalize()
    print(f"[INICIO] Ejecutando análisis para {month_str} {anio}")

    # === 1. Limpiar temp_data al inicio ===
    print("\n[CLEANUP] Limpiando carpeta temporal antes de iniciar...")
    cleanup_temp_data()

    # === Fechas ===
    last_day_curr, last_day_prev = set_dates(mes, anio)

    # === Preparar carpetas de salida ===
    dirs = prepare_folders(BASE_PATH, anio, mes)
    fecha_rango = f"{anio}_{mes:02d}"
    OUTPUT_FOLDER = os.path.join(BASE_PATH, "urban_sprawl", "outputs", fecha_rango)

    # === Publicación (GCS + base de datos) ===
    def publicar(report_local_path, top_upls_for_log, map_generado):
        """Sube la carpeta de outputs a GCS y registra el reporte en reports_sent."""
        def upload_folder_to_gcs(local_folder, gcs_bucket, gcs_prefix):
            # Archivos que NO deben subirse
            exclude_patterns = [
                'dw_and_sar', 'dw_only', 'sar_only', '_sar.csv',  # Legacy Dynamic World
                'urban_sprawl_reporte.json',  # Archivos JSON temporales del renderizado
                'urban_sprawl_reporte_temp.json'  # Otros temporales
            ]
        
            client = storage.Client()
            bucket = client.bucket(gcs_bucket)
            for root, dirs_files, files in os.walk(local_folder):
                for file in files:
                    # Saltar archivos excluidos
                    if any(pattern in file for pattern in exclude_patterns):
                        print(f"[SKIP] Omitiendo {file} (excluido)")
                        continue
                    
                    local_path = os.path.join(root, file)
                    relative_path = os.path.relpath(local_path, local_folder)
                    gcs_path = os.path.join(gcs_prefix, relative_path).replace("\\", "/")
                    blob = bucket.blob(gcs_path)
                    blob.upload_from_filename(local_path)
                    print(f"✅ Subido {local_path} a gs://{gcs_bucket}/{gcs_path}")

        print("[GCS] Subiendo outputs a GCS...")
        upload_folder_to_gcs(OUTPUT_FOLDER, GCS_OUTPUT_BUCKET, f"{GCS_OUTPUT_PREFIX}/{fecha_rango}")

        if db_logging_enabled:
            try:
                report_filename = f"urban_sprawl_reporte_{anio}_{mes:02d}.html"
                if report_local_path:
                    report_filename = os.path.basename(report_local_path)

                report_url = (
                    f"https://storage.googleapis.com/{GCS_OUTPUT_BUCKET}/"
                    f"{GCS_OUTPUT_PREFIX}/{fecha_rango}/reportes/{report_filename}"
                )
                map_url = get_map_url(anio, mes) if map_generado else None

                report_id = ReportLogger.log_report(
                    alert_type="monthly_built_area",
                    report_title=f"Reporte Mensual - Area Construida {month_str} {anio}",
                    report_url=report_url,
                    report_date=date(anio, mes, 1),
                    gcs_bucket=GCS_OUTPUT_BUCKET,
                    gcs_prefix=GCS_OUTPUT_PREFIX,
                    year=anio,
                    month=mes,
                    top_upls=top_upls_for_log,
                    map_url=map_url,
                )

                if report_id:
                    logger.info("Report logged to reports_sent with ID: %s", report_id)
                else:
                    logger.warning("Report generated but failed to log in reports_sent.")
            except Exception as exc:
                logger.error("Unexpected error logging report to database: %s", exc, exc_info=True)

    # === Autenticación y carga del AOI ===
    authenticate_gee(project=GOOGLE_CLOUD_PROJECT)
    print(f"Debug: AOI_PATH = {AOI_PATH}")
    geometry = load_geometry(AOI_PATH)

    # === 1. Detección de Construcciones Nuevas (Sentinel-1 VV + NDVI) ===
    print("\n" + "="*70)
    print("[DETECCION] INICIANDO DETECCION DE CONSTRUCCIONES NUEVAS")
    print("   Metodología: Sentinel-1 VV Temporal + NDVI")
    print("="*70)
    
    # Verificar credenciales Sentinel Hub
    if not SENTINELHUB_CLIENT_ID or not SENTINELHUB_CLIENT_SECRET:
        raise ValueError(
            "Credenciales de Sentinel Hub no configuradas.\n"
            "Asegúrate de que los secretos estén en GCP Secret Manager:\n"
            "  - sentinelhub-client-id\n"
            "  - sentinelhub-client-secret"
        )
    
    # Inicializar Sentinel Hub
    sh_config = initialize_sentinel_hub_config(
        client_id=SENTINELHUB_CLIENT_ID,
        client_secret=SENTINELHUB_CLIENT_SECRET
    )
    print(f"✅ Sentinel Hub configurado")
    
    # Ejecutar detección
    try:
        new_urban_path = process_new_constructions(
            geometry=geometry,
            output_dir=dirs["new_constructions"],
            year=anio,
            month=mes,
            sh_config=sh_config
        )
        
        if new_urban_path and os.path.exists(new_urban_path):
            print(f"\n✅ Construcciones nuevas detectadas: {new_urban_path}")
        else:
            print(f"\n[RESULTADO] No se detectaron construcciones nuevas para {month_str} {anio}")
            print(f"📄 Generando reporte sin expansión...")
            from src.pipeline_utils import build_no_expansion_report
            report_local_path = build_no_expansion_report(
                header_img1_path=HEADER_IMG1_PATH,
                header_img2_path=HEADER_IMG2_PATH,
                footer_img_path=FOOTER_IMG_PATH,
                output_dir=dirs["reportes"],
                month=month_str,
                year=anio,
                mes_num=mes
            )
            # Publicar el reporte aunque no haya detecciones (antes se salía sin subirlo)
            publicar(report_local_path, [], map_generado=False)
            cleanup_temp_data()
            return
            
    except Exception as e:
        print(f"\n❌ Error en detección de construcciones: {e}")
        import traceback
        traceback.print_exc()
        raise

    # === 2. Intersecciones con Áreas Protegidas ===
    print("\n" + "="*70)
    print("[INTERSECCIONES] CALCULANDO INTERSECCIONES CON AREAS PROTEGIDAS")
    print("="*70)
    create_intersections(new_urban_path, SAC_PATH, RESERVA_PATH, EEP_PATH, dirs["intersections"], anio, mes)
    
    # === 3. Estadísticas ===
    print("\n" + "="*70)
    print("[ESTADISTICAS] CALCULANDO ESTADISTICAS")
    print("="*70)
    calculate_expansion_areas(dirs["intersections"], dirs["stats"], UPL_PATH, anio, mes)

    # === 4. Mapas Sentinel ===
    print("\n" + "="*70)
    print("[MAPAS] GENERANDO MAPAS")
    print("="*70)
    try:
        map_html = generate_maps(
            aoi_path=AOI_PATH,
            bounds_prev=last_day_prev,
            bounds_curr=last_day_curr,
            dirs=dirs,
            month_str=month_str,
            previous_month_str=previous_month_str,
            year=anio,
            mes=mes,
            sac=SAC_PATH,
            reserva=RESERVA_PATH,
            eep=EEP_PATH,
            construcciones_path=new_urban_path  # Pasar ruta de construcciones nuevas
        )
        print(f"✅ Mapa generado: {map_html}")
    except Exception as e:
        print(f"❌ Error generando mapa: {e}")
        import traceback
        traceback.print_exc()
        map_html = None

    report_local_path = None
    top_upls_for_log = []

    # === 5. Reporte ===
    print("\n" + "="*70)
    print("📄 GENERANDO REPORTE")
    print("="*70)
    stats_csv = f"{dirs['stats']}/resumen_expansion_upl_ha_{anio}_{mes:02d}.csv"
    
    if os.path.exists(stats_csv):
        # Verificar si el CSV tiene datos
        import pandas as pd
        try:
            df = pd.read_csv(stats_csv)
            if len(df) == 0 or df['total_ha'].sum() == 0:
                print(f"⚠️ No se detectó expansión urbana para {month_str} {anio}")
                print(f"📄 Generando reporte sin expansión...")
                from src.pipeline_utils import build_no_expansion_report
                report_local_path = build_no_expansion_report(
                    header_img1_path=HEADER_IMG1_PATH,
                    header_img2_path=HEADER_IMG2_PATH,
                    footer_img_path=FOOTER_IMG_PATH,
                    output_dir=dirs["reportes"],
                    month=month_str,
                    year=anio,
                    mes_num=mes
                )
            else:
                # CSV tiene datos, generar reporte normal
                top_upls_for_log = df.nlargest(5, 'interseccion_ha')[['NOMBRE', 'interseccion_ha', 'total_ha']].to_dict('records')
                report_local_path = build_report(
                    df_path=stats_csv,
                    map_html=map_html,
                    header_img1_path=HEADER_IMG1_PATH,
                    header_img2_path=HEADER_IMG2_PATH,
                    footer_img_path=FOOTER_IMG_PATH,
                    output_dir=dirs["reportes"],
                    month=month_str,
                    year=anio,
                    mes_num=mes
                )
        except Exception as e:
            print(f"⚠️ Error leyendo CSV: {e}")
            # Si hay error leyendo CSV, intentar generar reporte normal
            report_local_path = build_report(
                df_path=stats_csv,
                map_html=map_html,
                header_img1_path=HEADER_IMG1_PATH,
                header_img2_path=HEADER_IMG2_PATH,
                footer_img_path=FOOTER_IMG_PATH,
                output_dir=dirs["reportes"],
                month=month_str,
                year=anio,
                mes_num=mes
            )
    else:
        print(f"[RESULTADO] No se detectó expansión urbana para {month_str} {anio}")
        print(f"📄 Generando reporte sin expansión...")
        from src.pipeline_utils import build_no_expansion_report
        report_local_path = build_no_expansion_report(
            header_img1_path=HEADER_IMG1_PATH,
            header_img2_path=HEADER_IMG2_PATH,
            footer_img_path=FOOTER_IMG_PATH,
            output_dir=dirs["reportes"],
            month=month_str,
            year=anio,
            mes_num=mes
        )

    # === Publicar en GCS y registrar en reports_sent ===
    # Si no hubo detecciones, top_upls queda vacío: el notificador lo interpreta
    # como "sin expansión" y no envía el correo ese mes (igual que GFW).
    publicar(report_local_path, top_upls_for_log, map_generado=bool(map_html))

    print("✅ Proceso completo. Archivos guardados en:")
    print(f"   - Local: {OUTPUT_FOLDER}")
    print(f"   - GCS: gs://{GCS_OUTPUT_BUCKET}/{GCS_OUTPUT_PREFIX}/{fecha_rango}/")

if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Pipeline de expansión urbana mensual (mosaico 1 año atrás)")
    
    # Calculate default values: previous month and current year
    today = datetime.now()
    if today.month == 1:
        default_year = today.year - 1
        default_month = 12
    else:
        default_year = today.year
        default_month = today.month - 1
    
    parser.add_argument("--anio", type=int, default=default_year, 
                        help=f"Año en formato YYYY (default: {default_year})")
    parser.add_argument("--mes", type=int, default=default_month, 
                        help=f"Mes en formato numérico 1-12 (default: {default_month})")
    args = parser.parse_args()

    main(args.anio, args.mes)
