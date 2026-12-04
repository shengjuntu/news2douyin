from datetime import datetime, timezone as utc
from zoneinfo import ZoneInfo


def local_ts(value, timezone, with_seconds=False):
    try:
        moment = datetime.fromisoformat(value.replace('Z', '+00:00'))
        if moment.tzinfo is None:
            moment = moment.replace(tzinfo=utc.utc)
        format_string = '%Y-%m-%d %H:%M:%S' if with_seconds else '%Y-%m-%d %H:%M'
        return moment.astimezone(ZoneInfo(timezone)).strftime(format_string)
    except (ValueError, TypeError, AttributeError):
        return value or '时间未知'
