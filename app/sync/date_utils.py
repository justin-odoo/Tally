"""
Date conversion utility for Tally sync functions.
Converts UI date format (DD-MMM-YYYY) to Tally format (YYYYMMDD).
"""
from datetime import datetime
from typing import Optional
import logging

logger = logging.getLogger(__name__)


def convert_date_to_tally_format(date_str: str) -> Optional[str]:
    """
    Convert date from UI format to Tally format (YYYYMMDD like '20250401').
    Supports multiple input formats:
    - DD-MMM-YYYY (e.g., "01-Apr-2025")
    - YYYY-MM-DD (ISO format, e.g., "2025-04-01")
    - DD-MM-YYYY (e.g., "01-04-2025")
    - YYYYMMDD (already in Tally format)
    Returns None if date_str is empty or invalid.
    """
    if not date_str:
        return None
    
    # If already in YYYYMMDD format, return as-is
    if date_str.isdigit() and len(date_str) == 8:
        logger.debug(f"Date already in Tally format: {date_str}")
        return date_str
    
    # Try different date formats
    formats_to_try = [
        ("%d-%b-%Y", "DD-MMM-YYYY"),  # 01-Apr-2025
        ("%Y-%m-%d", "YYYY-MM-DD"),    # 2025-04-01
        ("%d-%m-%Y", "DD-MM-YYYY"),    # 01-04-2025
    ]
    
    for date_format, format_name in formats_to_try:
        try:
            date_obj = datetime.strptime(date_str, date_format)
            result = date_obj.strftime("%Y%m%d")
            logger.debug(f"Converted date '{date_str}' ({format_name}) -> '{result}'")
            return result
        except ValueError:
            continue
    
    # If none of the formats worked, log error and return None
    logger.error(f"Failed to parse date '{date_str}' - unsupported format")
    return None
