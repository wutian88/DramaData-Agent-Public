"""Per-query calendar selection; wall clock never contributes to index identity."""
from datetime import date,datetime,timezone,timedelta
import re


def current_day():
    return datetime.now(timezone(timedelta(hours=8))).date().isoformat()


def day_number(value):
    if not isinstance(value,str) or re.fullmatch(r'[0-9]{4}-[0-9]{2}-[0-9]{2}',value) is None:
        raise ValueError('effective dates must use YYYY-MM-DD')
    return date.fromisoformat(value).toordinal()


def effective(chunk,day):
    return (chunk.get('valid_from','0001-01-01')<=day and
            (chunk.get('valid_to') is None or day<=chunk['valid_to']))
