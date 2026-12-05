import geopandas as gpd
import pandas as pd
import rasterio
import os
import shutil
from shapely.geometry import shape
from rasterio.features import shapes
from pathlib import Path
from src.aux_utils import download_gcs_to_temp, TEMP_DATA_DIR

def create_intersections(new_urban_path, sac_path, reserva_path, eep_path, output_dir, anio, mes):
    """
    Genera intersecciones de polígonos de expansión urbana con SAC, Reserva y EEP.
    Ahora trabaja directamente con GeoJSON en lugar de raster.
    
    Args:
        new_urban_path: Ruta al archivo GeoJSON con polígonos de construcciones nuevas
        sac_path: Ruta a SAC
        reserva_path: Ruta a Reserva
        eep_path: Ruta a EEP
        output_dir: Directorio de salida
        anio: Año del análisis
        mes: Mes del análisis
    """
    base_name = f"new_urban_{anio}_{mes:02d}"
    
    # Leer GeoJSON directamente
    if not os.path.exists(new_urban_path):
        print(f"⚠️ Archivo {new_urban_path} no existe. Se omite intersección.")
        empty_path = os.path.join(output_dir, f"{base_name}_intersections.geojson")
        gpd.GeoDataFrame(geometry=[], crs='EPSG:4326').to_file(empty_path)
        return
    
    gdf_newurban = gpd.read_file(new_urban_path)
    
    # Validar si hay geometrías
    if len(gdf_newurban) == 0:
        print(f"⚠️ No hay polígonos en {base_name}. Se omite intersección.")
        empty_path = os.path.join(output_dir, f"{base_name}_intersections.geojson")
        gpd.GeoDataFrame(geometry=[], crs=gdf_newurban.crs).to_file(empty_path)
        return

    print(f"✅ Polígonos de construcciones nuevas: {len(gdf_newurban):,}")

    sac_local = download_gcs_to_temp(sac_path)
    res_local = download_gcs_to_temp(reserva_path)
    eep_local = download_gcs_to_temp(eep_path)

    gdf_sac = gpd.read_file(sac_local).to_crs(gdf_newurban.crs)
    gdf_res = gpd.read_file(res_local).to_crs(gdf_newurban.crs)
    gdf_eep = gpd.read_file(eep_local).to_crs(gdf_newurban.crs)

    # Clean up temp files
    for p, lp in [(sac_path, sac_local), (reserva_path, res_local), (eep_path, eep_local)]:
        if str(p).startswith("gs://"):
            temp_dir = os.path.dirname(lp)
            # Only delete if it's a subdirectory within TEMP_DATA_DIR, not TEMP_DATA_DIR itself
            if temp_dir != str(TEMP_DATA_DIR) and os.path.isdir(temp_dir):
                try:
                    shutil.rmtree(temp_dir)
                except PermissionError as e:
                    print(f"⚠️ No se pudo eliminar el directorio temporal {temp_dir}: {e}. Continuando...")
            elif os.path.isfile(lp):
                try:
                    os.unlink(lp)
                except (PermissionError, OSError) as e:
                    print(f"⚠️ No se pudo eliminar el archivo temporal {lp}: {e}. Continuando...")

    # Disolver SAC + Reserva + EEP en una sola área protegida antes de intersectar.
    # Las capas se superponen entre sí (y EEP tiene rasgos superpuestos internamente);
    # intersectar cada capa por separado y concatenar contaba la misma área varias veces.
    protegidas = pd.concat(
        [gdf_sac.geometry, gdf_res.geometry, gdf_eep.geometry], ignore_index=True
    ).make_valid().union_all()
    gdf_protegidas = gpd.GeoDataFrame(geometry=[protegidas], crs=gdf_newurban.crs)

    gdf_inter = gpd.overlay(gdf_newurban, gdf_protegidas, how="intersection")

    # Marcar a qué capa(s) pertenece cada pedazo (informativo; no se suma por capa)
    if len(gdf_inter) > 0:
        for nombre, capa in [("en_sac", gdf_sac), ("en_reserva", gdf_res), ("en_eep", gdf_eep)]:
            gdf_inter[nombre] = gdf_inter.intersection(capa.make_valid().union_all()).area > 0

    gdf_inter.to_file(os.path.join(output_dir, f"{base_name}_intersections.geojson"))

    if len(gdf_inter) == 0:
        print(f"⚠️ No hubo intersecciones para {base_name}.")
        gdf_newurban.to_file(os.path.join(output_dir, f"{base_name}_no_intersections.geojson"))
        return

    no_inter = gpd.overlay(gdf_newurban, gdf_inter, how="difference")
    no_inter.to_file(os.path.join(output_dir, f"{base_name}_no_intersections.geojson"))
    print(f"✅ Intersecciones generadas correctamente para {base_name}.")


def calculate_expansion_areas(input_dir, output_dir, upl_path, anio, mes):
    """
    Calcula áreas de expansión por UPL
    
    Args:
        input_dir: directorio con archivos de intersecciones
        output_dir: directorio de salida
        upl_path: ruta a archivo UPL
        anio: año del análisis
        mes: mes del análisis
    """
    crs = "EPSG:9377"
    
    # Archivos de intersecciones
    path_no = os.path.join(input_dir, f"new_urban_{anio}_{mes:02d}_no_intersections.geojson")
    path_inter = os.path.join(input_dir, f"new_urban_{anio}_{mes:02d}_intersections.geojson")

    # Verificar si los archivos existen
    if not os.path.exists(path_no) or not os.path.exists(path_inter):
        print(f"⏭️ Omitiendo cálculo: archivos de intersección no existen (sin expansión detectada)")
        return

    gdf_no = gpd.read_file(path_no).to_crs(crs)
    gdf_inter = gpd.read_file(path_inter).to_crs(crs)

    upl_local = download_gcs_to_temp(upl_path)
    gdf_upl = gpd.read_file(upl_local).to_crs(crs)
    print(f"Debug: UPL columns: {list(gdf_upl.columns)}")
    if "NOMBRE" not in gdf_upl.columns:
        raise ValueError(f"La columna 'NOMBRE' no existe en el archivo UPL. Columnas disponibles: {list(gdf_upl.columns)}")

    # Clean up temp file
    if str(upl_path).startswith("gs://"):
        temp_dir = os.path.dirname(upl_local)
        # Only delete if it's a subdirectory within TEMP_DATA_DIR, not TEMP_DATA_DIR itself
        if temp_dir != str(TEMP_DATA_DIR) and os.path.isdir(temp_dir):
            try:
                shutil.rmtree(temp_dir)
            except PermissionError as e:
                print(f"⚠️ No se pudo eliminar el directorio temporal {temp_dir}: {e}. Continuando...")
        elif os.path.isfile(upl_local):
            try:
                os.unlink(upl_local)
            except (PermissionError, OSError) as e:
                print(f"⚠️ No se pudo eliminar el archivo temporal {upl_local}: {e}. Continuando...")

    inter_upl = gpd.overlay(gdf_upl, gdf_inter, how="intersection")
    nointer_upl = gpd.overlay(gdf_upl, gdf_no, how="intersection")

    inter_upl["area_ha"] = inter_upl.geometry.area / 10000
    nointer_upl["area_ha"] = nointer_upl.geometry.area / 10000

    resumen = (
        inter_upl.groupby("NOMBRE")["area_ha"].sum().reset_index().rename(columns={"area_ha": "interseccion_ha"})
        .merge(nointer_upl.groupby("NOMBRE")["area_ha"].sum().reset_index().rename(columns={"area_ha": "no_interseccion_ha"}),
               on="NOMBRE", how="outer").fillna(0)
    )
    resumen["total_ha"] = resumen["interseccion_ha"] + resumen["no_interseccion_ha"]

    out_csv = os.path.join(output_dir, f"resumen_expansion_upl_ha_{anio}_{mes:02d}.csv")
    resumen.to_csv(out_csv, index=False)
    print(f"✅ Guardado: {out_csv}")
    return resumen, None