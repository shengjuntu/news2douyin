from jinja2 import Environment, FileSystemLoader
from news2douyin.server import navigation as nav
from pathlib import Path
import re


def test_fixed_channels():
    assert [x[0] for x in nav.AREAS] == ["radar", "topics", "wiki", "studio"]
    template = Environment(
        loader=FileSystemLoader(Path(nav.__file__).parent / "templates")
    ).get_template("radar_view_tabs.html")
    for name in [
        "world",
        "gdelt",
        "attention",
        "articles",
        "candidates",
        "georisk",
        "local",
        "daily",
        "map",
    ]:
        html = template.render(radar_tab=name)
        assert re.findall(r"<a [^>]*>([^<]+)", html.split("<details")[0]) == [
            "世界态势",
            "每日精选",
            "每日财经",
            "中文关注",
        ]
        assert html.count('aria-current="page"') == 1
        for label in (
            "事件库",
            "全球事件线索",
            "已整理事件",
            "原始新闻",
            "分析工具",
            "国家关系",
            "语义地图",
            "查找前因",
        ):
            assert label in html


def test_legacy_routes_owned():
    for name, group in [
        ("articles", "radar"),
        ("export_discovery", "topics"),
        ("script_editor", "studio"),
        ("flow_sources", "admin"),
    ]:
        assert nav.navigation(name + ".html")["group"] == group
