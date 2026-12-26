import pytest

from services.resume_service import ResumeService


def skills(text):
    # _parse_resume_data needs no instance state, so skip building the Azure client
    return ResumeService.__new__(ResumeService)._parse_resume_data(text)["skills"]


@pytest.mark.parametrize("text", [
    "Worked at Google on email campaigns",
    "Trusted partner for scenarios using axios",
    "Contact: jane@company.net or www.example.net",
    "Digital strategist",
])
def test_no_matches_inside_other_words(text):
    assert skills(text) == []


@pytest.mark.parametrize("text, expected", [
    ("C++, C#, .NET and Node.js.", ["Node.Js", "C++", "C#", ".Net"]),
    ("(C++17) ASP.NET; NodeJS", ["Node.Js", "C++", ".Net"]),
    ("ReactJS, Vue.js, Golang", ["React", "Vue", "Go"]),
    ("Python3 HTML5 REST APIs", ["Python", "Html", "Rest Api"]),
    ("JavaScript, GitHub, PostgreSQL", ["Javascript", "Postgresql", "Github"]),
    ("AI/ML with Go", ["Ai", "Go"]),
])
def test_matches(text, expected):
    assert skills(text) == expected


def test_order_follows_keyword_list_not_text():
    assert skills("docker, aws, python") == ["Python", "Aws", "Docker"]
