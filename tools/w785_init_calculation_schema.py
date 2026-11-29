"""Explicit W785 Stage 02B schema initialization; no changes to Stage 01 table."""
from services.w785_calculation_service import ensure_calculation_schema
ensure_calculation_schema()
print("PHYON_W785_CALC_SNAPSHOT schema ready")
