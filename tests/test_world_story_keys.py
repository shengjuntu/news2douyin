from news2douyin.world_radar.stories import story_key


def reading(title, *, date='2026-11-25', key='gdelt:1', country='eg', event=''):
    return dict(key=key, title=title, occurred_on=date, country=country, event_key=event, source_kind='gdelt')


def test_named_facility_episode_crosses_language_but_limits_time_and_reason():
    closure = reading('Suez Canal closed after ship grounding')
    reopening = reading('苏伊士运河搁浅货轮获救后恢复通航', date='2026-11-27', key='gdelt:2')
    assert story_key(closure) == story_key(reopening)
    for other in [
        reading('Suez Canal closed for maintenance', key='gdelt:3'),
        {**reopening, 'occurred_on': '2026-12-14'},
        {**reopening, 'country': 'pa'},
    ]:
        assert story_key(closure) != story_key(other)
    for title in ['Suez Canal to reopen', 'Canal closed after ship grounding',
                  'Suez Canal blocked by drought and grounding',
                  'Panama Canal and Suez Canal face closures due to drought',
                  'Drought affected shipping in 2024; Suez Canal reopens']:
        assert story_key(reading(title)) == ('event', 'gdelt:1')


def test_named_storm_uses_reported_occurrence_year_and_no_country_split():
    first = reading('Hurricane Oscar approaches coastline', country='us')
    later = reading('Flooding after Hurricane Oscar makes landfall', country='cu', key='gdelt:2')
    assert story_key(first) == story_key(later)
    assert story_key(first) != story_key({**later, 'occurred_on': '2027-11-25'})
    for title in ['Hurricane Oscar and Hurricane Ethan approach coastline',
                  'Hurricane Oscar landfall in 2024 remembered', 'Hurricane Oscar research', 'Hurricane Season Approaches']:
        assert story_key(reading(title)) == ('event', 'gdelt:1')
    assert story_key({**first, 'event_key': 'editorial-1'}) == ('event', 'editorial-1')
