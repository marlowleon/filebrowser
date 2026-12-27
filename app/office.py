"""Office preview limits shared by the web app and the offline worker."""

WORD = ("docx", "doc")
EXCEL = ("xlsx", "xlsm", "xls")
INPUT_LIMIT = 32 * 1024 * 1024
GRID_LIMIT = 2 * 1024 * 1024
MAX_SHEETS = 256
ROWS = 100
COLUMNS = 32
MAX_ROW = 1_048_576
MAX_COLUMN = 16_384
ROW_PAGES = (MAX_ROW + ROWS - 1) // ROWS
COLUMN_PAGES = MAX_COLUMN // COLUMNS
