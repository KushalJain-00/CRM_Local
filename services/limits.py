# services/limits.py — the one place upload/scan size caps live.
# Intake, the folder scan and the API spool all consume these.
MAX_FILE_SIZE = 10 * 1024 * 1024        # per-file bytes
MAX_EML_SIZE = 25 * 1024 * 1024         # serialized MIME, including ignored attachments
MAX_TOTAL_SIZE = 100 * 1024 * 1024      # per batch bytes
MAX_FILE_COUNT = 50                     # per batch


def file_size_limit(filename):
    return MAX_EML_SIZE if str(filename or "").lower().endswith(".eml") else MAX_FILE_SIZE
