from fastapi.testclient import TestClient
from tools import wiki_inbox_preview as preview
from news2douyin.server import navigation


def test_library(tmp_path):
    app = preview.build(tmp_path)
    with TestClient(app) as c:
        sections = navigation.SECTIONS["wiki"]
        assert [r[0] for r in sections] == [
            "我的知识",
            "知识体系",
            "知识发现",
            "待我处理",
        ]
        assert "导入资料" in c.get("/wiki").text
        assert (
            c.post(
                "/wiki/save",
                data={"title": "越南工贸部", "body": "# 越南工贸部\n\n职责文本"},
            ).status_code
            == 200
        )
        home = c.get("/wiki", params={"q": "职责文本"})
        assert "越南工贸部.md" in home.text and "&amp;q=" in home.text
        read = c.get("/wiki/page", params={"path": "越南工贸部.md", "q": "职责文本"})
        assert (
            "返回搜索结果" in read.text
            and "反向链接" in read.text
            and "版本记录" in read.text
        )
        assert "最近更新" in c.get("/wiki").text


def test_country_coverage(tmp_path):
    from news2douyin.server import wiki_planning

    app = preview.build(tmp_path)
    with TestClient(app) as c:
        assert "打开越南档案" in c.get("/wiki/countries").text
        assert "没有找到这个对象" in c.get("/wiki/countries?subject=unknown-xx").text
        wiki_planning.save(
            app.state.wiki_core,
            dict(
                subject="越南",
                domain="政府机构",
                title="主管经济的机构？",
                keywords="越南 工贸部",
            ),
        )
        text = c.get("/wiki/countries?subject=越南").text
        for label in [
            "政府机构",
            "政要关系",
            "工业体系",
            "贸易政策",
            "媒体关系",
            "主管经济的机构？",
            "缺少有效的核对记录",
        ]:
            assert label in text
        assert 'open>' in text.split("政府机构</b>")[0].rsplit("<details",1)[-1]
        assert "常用对象" in c.get("/wiki").text


def test_discovery_and_todo(tmp_path):
    app = preview.feedback_demo(tmp_path)
    with TestClient(app) as c:
        assert "全部研究成果" in c.get("/wiki/todo").text
        assert "今日研究" in c.get("/wiki/discovery").text
        assert "历史与撤回" in c.get("/wiki/todo").text


def test_daily_inputs_are_combined(tmp_path):
    from news2douyin.server.wiki_desk import discover

    app = preview.daily_demo(tmp_path)
    with TestClient(app) as c:
        rows = discover(app.state.wiki_dispatch)["rows"]
        assert len(rows) == len({r["id"] for r in rows})
        assert any(r["hits"] and r["need"] for r in rows)
        assert "查看线索与出处" in c.get("/wiki/discovery").text
