"""Run explicitly once after installing Stage 01. No modification of existing tables."""
from services.w785_calibration_service import ensure_schema
ensure_schema()
print('PHYON_W785_CALIBRATION schema ready')
