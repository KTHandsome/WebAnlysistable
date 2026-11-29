"""One-time schema creation; run with the project's Python environment."""
from services.w785_calculation_void_service import ensure_void_schema
if __name__ == '__main__':
    ensure_void_schema()
    print('W785 calc void audit table ready')
