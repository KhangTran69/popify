import pathlib

ROOT = pathlib.Path(__file__).resolve().parents[1]


def test_readme_relative_links_point_at_existing_files():
    text = (ROOT / "README.md").read_text(encoding="utf-8")
    missing = []
    for part in text.split("](")[1:]:
        target = part.split(")")[0].split(" ")[0]
        if target.startswith(("http://", "https://", "mailto:", "#")):
            continue
        path = target.split("#", 1)[0]
        if path and not (ROOT / path).exists():
            missing.append(target)
    assert missing == []
