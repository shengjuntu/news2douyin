"""Build historical weekly drafts from dated JSONL files in an isolated local database."""
import argparse
from datetime import date, datetime, timedelta, timezone
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory

from sqlmodel import Session
from news2douyin.candidates.models import SourceReport
from news2douyin.digest.calendar import BEIJING, day_bounds_utc
from news2douyin.export_weekly import edition
from news2douyin.export_weekly.runtime import WeeklyWorker, request_week
from news2douyin.finance.service import stamp
from news2douyin.geoeconomics.runtime import PolicyWorker, request_day
from news2douyin.geoeconomics.service import moment
from news2douyin.storage.db import init_db, make_engine
from news2douyin.storage.utils import loads


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('input', type=Path, nargs='+')
    parser.add_argument('--start', type=date.fromisoformat, required=True, help='First Monday')
    parser.add_argument('--weeks', type=int, default=4)
    parser.add_argument('--output', type=Path, required=True, help='New output directory')
    args=parser.parse_args()
    if args.start.weekday() or not 1<=args.weeks<=104:
        parser.error('choose a Monday and 1 to 104 complete weeks')
    if args.start+timedelta(weeks=args.weeks)>datetime.now(BEIJING).date():
        parser.error('last week is still open')
    by_day={}
    for file in args.input:
        for line in file.read_text(encoding='utf8').splitlines():
            item=json.loads(line)
            observed=moment(item['observed_at'])
            if not observed:
                parser.error('observed_at needs an explicit timezone')
            by_day.setdefault(observed.astimezone(BEIJING).date(),[]).append((item,observed))
    os.environ.update(NEWS2DOUYIN_COUNTRY_AUTO='0',NEWS2DOUYIN_COUNTRY_USE_MODEL='0',NEWS2DOUYIN_EXPORT_WEEKLY_AUTO='0')
    args.output.mkdir(parents=True,exist_ok=False)
    with TemporaryDirectory() as scratch:
        engine=make_engine('sqlite:///'+str(Path(scratch)/'replay.db'))
        init_db(engine)
        policy=PolicyWorker(engine,None)
        weekly=WeeklyWorker(engine)
        for index in range(args.weeks):
            week=args.start+timedelta(weeks=index)
            for offset in range(7):
                day=week+timedelta(days=offset)
                with Session(engine) as s:
                    for i,(row,observed) in enumerate(by_day.get(day,[])):
                        s.add(SourceReport(key=f'{day}-{i}',provider=row.get('provider','archive'),batch='replay',
                            row_index=i,title=row['title'],url=row['url'],excerpt=row.get('excerpt',''),
                            published_at=row.get('published',''),observed_at=stamp(observed)))
                    s.commit()
                request_day(engine,day.isoformat())
                end=day_bounds_utc(day)[1]
                while policy.step(end-timedelta(microseconds=1)):
                    pass
            request_week(engine,week.isoformat())
            weekly.step(end+timedelta(hours=7))
            with Session(engine) as s:
                record=edition.latest(s,week.isoformat())
                if not record:
                    raise RuntimeError(f'edition {week} failed')
                issue=loads(record.payload,{})
                (args.output/f'{week}.md').write_text(edition.markdown(issue,record.revision),encoding='utf8')
                (args.output/f'{week}.json').write_text(json.dumps(issue,ensure_ascii=False,indent=2),encoding='utf8')
                print(week,len(issue['items']),[i['kind'] for i in issue['items']])
        engine.dispose()


if __name__=='__main__':
    main()
