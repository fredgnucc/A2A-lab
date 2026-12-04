"""Offline: the shared tools of the framework comparison, i.e. the right answer every version must reach."""

from agents.gcp.compare.common import cidr_overlap, free_range, usable_ips


def test_task_answer():
    assert cidr_overlap("10.40.0.0/16", "10.40.128.0/20")["b_inside_a"] is True
    assert free_range("10.40.0.0/13", 20, ["10.40.0.0/16", "10.41.0.0/16"]) == {"free": "10.42.0.0/20"}
    assert usable_ips("10.42.0.0/20", "gcp")["usable"] == 4092
    assert usable_ips("10.42.0.0/20", "Azure")["usable"] == 4091


def test_bad_input_returns_an_error_instead_of_raising():
    assert "error" in usable_ips("10.42.0.0/20", "aws")
    assert "error" in cidr_overlap("10.40.0.0/33", "10.0.0.0/8")
    assert "error" in free_range("not-a-cidr", 20, [])
    assert free_range("10.40.0.0/16", 20, ["10.40.0.0/16"])["free"] is None
