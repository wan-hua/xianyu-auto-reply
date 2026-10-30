"""内存工具测试。"""

from __future__ import annotations

from app.memory import cap_mapping, cap_set, rss_mb


def test_cap_mapping_keeps_recent_items():
    data = {str(i): i for i in range(10)}
    cap_mapping(data, 5)
    assert len(data) <= 5
    assert "9" in data


def test_cap_set_clears_when_too_large():
    values = {str(i) for i in range(10)}
    cap_set(values, 5)
    assert values == set()


def test_rss_mb_is_non_negative():
    assert rss_mb() >= 0
