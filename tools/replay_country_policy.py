"""Replay a JSONL source stream by observation date in a new, isolated database."""
import argparse
from datetime import date, datetime, timedelta
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory

from sqlmodel import Session, select

from news2douyin.candidates.models import SourceReport
from news2douyin.digest.calendar import BEIJING, day_bounds_utc
from news2douyin.geoeconomics.models import PolicyAction, PolicyDocument
from news2douyin.geoeconomics.runtime import PolicyWorker, request_day
from news2douyin.geoeconomics.service import moment, states
from news2douyin.storage.db import init_db, make_engine


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('input', type=Path, help='JSONL: title, url, observed_at with timezone, optional excerpt, provider, published')
    parser.add_argument('--start', required=True, type=date.fromisoformat)
    parser.add_argument('--end', required=True, type=date.fromisoformat)
    args = parser.parse_args()
    if args.start > args.end:
        parser.error('end precedes start')
    days = {}
    with args.input.open(encoding='utf-8') as feed:
        for index, line in enumerate(feed):
            item = json.loads(line)
            observed = moment(item['observed_at'])
            if not observed:
                raise ValueError(f'invalid observation time on line {index+1}')
            day = observed.astimezone(BEIJING).date()
            days.setdefault(day, []).append((str(index), item, observed))
    os.environ.update(NEWS2DOUYIN_COUNTRY_AUTO='0', NEWS2DOUYIN_COUNTRY_USE_MODEL='0')
    with TemporaryDirectory() as temp:
        engine = make_engine('sqlite:///' + str(Path(temp)/'replay.db'))
        init_db(engine)
        worker = PolicyWorker(engine, None)
        day = args.start
        while day <= args.end:
            with Session(engine) as session:
                for key, item, observed in days.get(day, []):
                    session.add(SourceReport(key=key, provider=item.get('provider','archive'),batch='',row_index=0,
                        url=item['url'],title=item['title'],excerpt=item.get('excerpt',''),published_at=item.get('published',''),
                        observed_at=observed.strftime('%Y-%m-%dT%H:%M:%SZ')))
                session.commit()
            cutoff = day_bounds_utc(day)[1] - timedelta(microseconds=1)
            request_day(engine,day.isoformat())
            while worker.step(cutoff):
                pass
            day += timedelta(days=1)
        with Session(engine) as session:
            actions = session.exec(select(PolicyAction).order_by(PolicyAction.day,PolicyAction.key)).all()
            print(json.dumps(dict(start=str(args.start),end=str(args.end),inputs=sum(len(v) for k,v in days.items() if args.start<=k<=args.end),
                candidates=len(session.exec(select(PolicyDocument.key)).all()), distinct_matters=len({a.matter for a in actions}),
                states=[dict(issue=a.issue,day=a.day,actor=a.actor,target=a.target,stage=a.stage,previous=p)
                        for a,p in states(session,str(args.end),limit=10000)]),ensure_ascii=False,indent=2))
        engine.dispose()


if __name__ == '__main__':
    main()
